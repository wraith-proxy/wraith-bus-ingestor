"""Prove the Ossie ontology is bound to the data contracts, link by link.

The binding chain is: ontology concept, mapping, Ossie dataset field, contract column.
`check` walks it over four files (ontology, mapping, semantic model, optional sidecar)
and the parsed contracts. It reads YAML only: no database is needed, none is touched.

Pinned to apache/ossie e53fda3c61ebe1bfb169e2c341529426fb348ee7 (ontology 0.3.0.dev0).
Ossie's own validator checks neither completeness nor the expression text, so this
module does both.
"""

import re
from collections import namedtuple
from pathlib import Path

import yaml

# Dataset source aliases ("<alias>.<object>") and the contract file each one names.
CONTRACT_FILES = {
    "positions": "bus-positions.odcs.yaml",
    "marts": "bus-marts.odcs.yaml",
    "gtfs": "gtfs-timetable.odcs.yaml",
}

ROOT = Path(__file__).resolve().parent.parent

BUILT_INS = {"Any", "Boolean", "Date", "DateTime", "Decimal", "Float", "Integer", "String"}
MULTIPLICITIES = {None, "ManyToOne", "OneToOne"}

# Contract logicalTypes each built-in can faithfully hold (an integer fits a Float, a number
# does not fit an Integer). Built-ins not listed are not judged.
_BUILT_IN_HOLDS = {
    "Float": {"number", "integer"},
    "Integer": {"integer"},
    "String": {"string"},
    "Boolean": {"boolean"},
    "DateTime": {"date", "timestamp"},
    "Date": {"date", "timestamp"},
}

# The pinned schemas are closed: kind -> (required keys, optional keys).
_SHAPES = {
    "ontology": (
        {"version", "name", "ontology"},
        {"description", "ai_context", "requires", "prefixes", "ontology_mappings"},
    ),
    "concept": (
        {"concept", "type"},
        {
            "description",
            "extends",
            "derived_by",
            "identify_by",
            "requires",
            "relationships",
            "iri",
        },
    ),
    "relationship": (
        {"name", "verbalizes"},
        {"description", "roles", "multiplicity", "derived_by", "requires", "iri"},
    ),
    "role": ({"concept"}, {"name"}),
    "mapping": (
        {"version", "name", "ontology_ref", "semantic_model_ref", "concept_mappings"},
        {"description", "nonportable_extensions"},
    ),
    "reference": ({"name"}, {"iri"}),
    "concept_mapping": ({"concept"}, {"object_mappings", "link_mappings"}),
    "object_mapping": (set(), {"concept", "expression", "referent_mappings"}),
    "referent_mapping": ({"relationship"}, {"expression", "referent_mappings"}),
    "link_mapping": ({"object_mapping"}, {"relationship", "children"}),
}

# The only two `requires` forms accepted on a value type (Ossie does not parse the text).
_IN_RE = re.compile(r"(\w+) IN \(\s*('[^']*'(?:\s*,\s*'[^']*')*)\s*\)")
_REGEXP_LIKE_RE = re.compile(r"REGEXP_LIKE\((\w+), '([^']*)'\)")

# The only two mapping expressions accepted: Dataset.field, or CAST(Dataset.field AS TYPE).
_EXPRESSION_RE = re.compile(
    r"\s*(?:(?P<cast>CAST\s*\(\s*)(?=.*\)\s*$))?(?P<dataset>[A-Za-z_]\w*)\.(?P<field>[A-Za-z_]\w*)"
    r"(?(cast)\s+AS\s+[A-Za-z]\w*(?:\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\))?\s*\))\s*",
    re.IGNORECASE,
)
_DOTTED_PATH_RE = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_METRIC_REF_RE = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b(?!\s*\()")


# One value type bound to one dataset field by the mapping;
# ref is "Concept.relationship[.identifierPart...]".
_Leaf = namedtuple("_Leaf", "ref value_type dataset field cast")
# What a dataset field resolves to: spot (alias, object, column) and prop (the contract
# property), or broken (why it resolves to neither).
_Column = namedtuple("_Column", "spot prop broken")


def check(ontology, mapping, model, sidecar, contracts, res, repo=ROOT, row_grain=()):
    """Check the ontology, its mapping and the semantic model against the contracts.

    Args:
        ontology: Path to the Ossie ontology file.
        mapping: Path to the Ossie mapping file.
        model: Path to the Ossie semantic model (datasets, fields, metrics).
        sidecar: Path to the local sidecar, or None while there is none.
        contracts: {dataset source alias: parsed contract}.
        res: Result that receives every pass, warning and failure.
        repo: Repository root the sidecar's function pointers resolve against.
        row_grain: Entity concepts whose identifier must equal the contract object's
            primaryKey (derived views are left out).
    """
    onto, mapped, semantic = (
        yaml.safe_load(Path(p).read_text()) for p in (ontology, mapping, model)
    )
    print(f"\n\033[1m{onto.get('name')} ontology (Ossie {onto.get('version')})\033[0m")
    failed_before = len(res.failures)
    _check_shape(onto, mapped, res)
    if len(res.failures) != failed_before:
        return  # a malformed file cannot be walked
    local = yaml.safe_load(Path(sidecar).read_text()) if sidecar else {}
    computed = {
        name for fn in (local.get("functions") or {}).values() for name in fn.get("computes", [])
    }
    for key, target, path in (
        ("ontology_ref", onto, ontology),
        ("semantic_model_ref", semantic, model),
    ):
        _check_ref(key, mapped[key], target, path, Path(mapping).parent, res)
    binder = _Binder(onto, *_check_model(semantic, contracts, res), res)
    _check_concepts(binder, res)
    if binder.dangling:
        return  # the mapping cannot be resolved against undeclared names
    for entry in mapped["concept_mappings"]:
        binder.concept_mapping(entry)
    _check_complete(binder, mapped, computed, res)
    _check_derivations(binder, res)
    _check_columns(binder, res)
    _check_primary_keys(binder, row_grain, res)
    optional = _check_nullability(binder, res)
    if len(res.failures) == failed_before:
        bound = {tuple(leaf.ref.split(".")[:2]) for leaf in binder.leaves}
        res.ok(
            f"{len(binder.concepts)} concepts, {len(bound)} bound properties "
            f"({optional} optional per the contract) bind to contract columns"
        )


def _shape(kind, node, where, res):
    """Fail on a missing required key or a key the pinned schema does not allow."""
    required, optional = _SHAPES[kind]
    if not isinstance(node, dict):
        res.fail(where, f"shape: {kind} must be an object, got {node!r}")
        return False
    for key in sorted(required - node.keys()):
        res.fail(where, f"shape: {kind} lacks the required key {key!r}")
    for key in sorted(node.keys() - required - optional):
        res.fail(where, f"shape: key {key!r} is not allowed on a {kind}")
    return required <= node.keys()


def _unique(names, where, res):
    seen = set()
    for name in names:
        if name in seen:
            res.fail(f"{where}{name}", "shape: declared twice")
        seen.add(name)


def _check_shape(onto, mapped, res):
    _shape("ontology", onto, str(onto.get("name")), res)
    concepts = onto.get("ontology", [])
    for concept in concepts:
        name = str(concept.get("concept"))
        _shape("concept", concept, name, res)
        if concept.get("type") not in ("EntityType", "ValueType"):
            res.fail(name, f"shape: type {concept.get('type')!r} is not EntityType or ValueType")
        for relation in concept.get("relationships", []):
            ref = f"{name}.{relation.get('name')}"
            _shape("relationship", relation, ref, res)
            for role in relation.get("roles", []):
                _shape("role", role, ref, res)
        _unique((r.get("name") for r in concept.get("relationships", [])), f"{name}.", res)
    _unique((c.get("concept") for c in concepts), "", res)

    def mapping_node(kind, node, where):
        if not _shape(kind, node, where, res):
            return
        for referent in node.get("referent_mappings", []):
            mapping_node("referent_mapping", referent, where)

    def link(node, where):
        if _shape("link_mapping", node, where, res):
            mapping_node("object_mapping", node["object_mapping"], where)
        for child in node.get("children", []):
            link(child, where)

    _shape("mapping", mapped, str(mapped.get("name")), res)
    for key in ("ontology_ref", "semantic_model_ref"):
        if key in mapped:
            _shape("reference", mapped[key], key, res)
    entries = mapped.get("concept_mappings", [])
    for entry in entries:
        where = str(entry.get("concept"))
        _shape("concept_mapping", entry, where, res)
        for node in entry.get("object_mappings", []):
            mapping_node("object_mapping", node, where)
        for node in entry.get("link_mappings", []):
            link(node, where)
    _unique((e.get("concept") for e in entries), "", res)


def _check_concepts(binder, res):
    """Value types, multiplicities, and that every name the ontology uses is declared."""
    known = binder.concepts.keys() | BUILT_INS
    for name, concept in binder.concepts.items():
        if concept["type"] == "ValueType":
            if binder.built_in(name) is None:
                res.fail(
                    name,
                    "value type: `extends` does not resolve to a built-in "
                    f"({', '.join(sorted(BUILT_INS))})",
                )
            for text in concept.get("requires", []):
                if _constraint(name, text) is None:
                    res.fail(
                        name,
                        f"value type: requires {text!r} is neither "
                        f"\"{name} IN ('a', 'b')\" nor "
                        f"\"REGEXP_LIKE({name}, '<pattern>')\"",
                    )
        for relation in concept.get("relationships", []):
            ref = f"{name}.{relation['name']}"
            if relation.get("multiplicity") not in MULTIPLICITIES:
                res.fail(
                    ref,
                    f"multiplicity {relation['multiplicity']!r} is not ManyToOne, "
                    "OneToOne or absent",
                )
            for role in relation.get("roles", []):
                if role["concept"] not in known:
                    res.fail(ref, f"role concept {role['concept']!r} is not declared")
                    binder.dangling = True
        for part in concept.get("identify_by", []):
            relation = binder.relationship(name, part)
            if relation is None or not relation.get("roles"):
                res.fail(
                    name, f"identify_by names {part!r}, which is no relationship to a concept"
                )
                binder.dangling = True


def _constraint(value_type, text):
    """Parse a `requires` text to ("in", values) or ("pattern", regex); None if neither."""
    match = _IN_RE.fullmatch(text)
    if match and match[1] == value_type:
        return "in", set(re.findall(r"'([^']*)'", match[2]))
    match = _REGEXP_LIKE_RE.fullmatch(text)
    if match and match[1] == value_type:
        try:
            return "pattern", re.compile(match[2]).pattern
        except re.error:
            return None
    return None


def _check_derivations(binder, res):
    """Every dotted path `Concept.relationship[...]` in a derived_by text must resolve."""
    for name, concept in binder.concepts.items():
        owners = [(name, concept)] + [
            (f"{name}.{r['name']}", r) for r in concept.get("relationships", [])
        ]
        for ref, owner in owners:
            for text in owner.get("derived_by", []):
                for path in _DOTTED_PATH_RE.findall(re.sub(r"'[^']*'", "''", text)):
                    head, *steps = path.split(".")
                    if head not in binder.concepts:
                        continue
                    for step in steps:
                        relation = binder.relationship(head, step)
                        if relation is None:
                            res.fail(
                                ref,
                                f"derived_by path {path!r} does not resolve: {head} "
                                f"has no relationship to follow named {step!r}",
                            )
                            break
                        head = (relation.get("roles") or [{"concept": None}])[-1]["concept"]


def _check_complete(binder, mapped, computed, res):
    """Ossie does not check completeness: a deleted mapping must fail here."""
    with_objects = {e["concept"] for e in mapped["concept_mappings"] if e.get("object_mappings")}
    for name, concept in binder.concepts.items():
        if concept["type"] == "EntityType":
            if not concept.get("identify_by"):
                res.fail(name, "completeness: entity has no identify_by")
            if name not in with_objects:
                res.fail(name, "completeness: entity has no object_mappings")
        for relation in concept.get("relationships", []):
            ref = f"{name}.{relation['name']}"
            if not (
                (name, relation["name"]) in binder.mapped
                or relation.get("derived_by")
                or ref in computed
            ):
                res.fail(
                    ref,
                    "completeness: relationship is not mapped, has no derived_by and "
                    "no sidecar function computes it",
                )


def _optional(prop):
    return not (prop.get("required") or prop.get("primaryKey"))


def _check_columns(binder, res):
    """Type fit, declared casts and constraints of every bound value type against its column."""
    for leaf in dict.fromkeys(binder.leaves):
        prop = binder.columns[(leaf.dataset, leaf.field)].prop
        built_in = binder.built_in(leaf.value_type)
        holds, logical = _BUILT_IN_HOLDS.get(built_in), prop.get("logicalType")
        if holds and logical and logical not in holds and not leaf.cast:
            res.fail(
                leaf.ref,
                f"type fit: {leaf.value_type} ({built_in}) over contract "
                f"logicalType {logical!r}; map CAST({leaf.dataset}.{leaf.field} "
                "AS ...) if intended",
            )
        enum = {e["value"] for e in prop.get("enum") or []}
        for value_type, kind, constraint in binder.constraints(leaf.value_type):
            if kind == "pattern":
                for example in prop.get("examples") or []:
                    if not re.search(constraint, str(example)):
                        res.fail(
                            leaf.ref,
                            f"contract example {example!r} does not match "
                            f"{value_type} pattern {constraint}",
                        )
            elif enum:
                if constraint - enum:
                    res.fail(
                        leaf.ref,
                        f"{value_type} allows {sorted(constraint - enum)} which "
                        "the contract does not",
                    )
                if enum - constraint:
                    res.fail(
                        leaf.ref,
                        f"contract allows {sorted(enum - constraint)} which {value_type} does not",
                    )


def _check_primary_keys(binder, row_grain, res):
    """A row-grain concept's identifier columns must be the contract object's primaryKey.

    Skips what it cannot judge: broken bindings (already failed), identifiers spread over
    several contract objects, or a contract object that declares no primaryKey.
    """
    for name in row_grain:
        if name not in binder.identifiers:
            res.fail(name, "row_grain names no entity concept with object_mappings")
    for name in row_grain:
        for leaves in binder.identifiers.get(name, []):
            spots = [binder.columns[(x.dataset, x.field)] for x in leaves]
            tables = {c.spot[:2] for c in spots}
            if len(tables) != 1:
                continue
            alias, table = next(iter(tables))
            contract_pk = binder.primary_keys[(alias, table)]
            mapped_pk = {c.spot[2] for c in spots}
            if contract_pk and mapped_pk != contract_pk:
                res.fail(
                    name,
                    f"primaryKey: identify_by maps to columns {sorted(mapped_pk)} "
                    f"but the contract's {table} primaryKey is {sorted(contract_pk)}",
                )


def _check_nullability(binder, res):
    """Read optional columns from the contract; return how many bound properties have one.

    Ossie forms no object for a null identifier part, so an optional one is a warning.
    """
    mappings = [leaves for group in binder.identifiers.values() for leaves in group]
    for leaf in dict.fromkeys(leaf for leaves in mappings for leaf in leaves):
        if _optional(binder.columns[(leaf.dataset, leaf.field)].prop):
            res.warn(
                leaf.ref,
                f"identifier part reads optional column {leaf.dataset}."
                f"{leaf.field}: a row with a null there forms no object",
            )
    return len(
        {
            tuple(leaf.ref.split(".")[:2])
            for leaf in binder.leaves
            if _optional(binder.columns[(leaf.dataset, leaf.field)].prop)
        }
    )


def _check_ref(key, ref, target, path, base, res):
    if ref.get("name") != target.get("name"):
        res.fail(
            key,
            f"mapping step: names {ref.get('name')!r}, but the file given is "
            f"{target.get('name')!r}",
        )
    iri = ref.get("iri")
    if not iri or (base / iri).resolve() != Path(path).resolve():
        res.fail(key, f"mapping step: iri {iri!r} does not resolve to {Path(path).name}")


def _check_model(model, contracts, res):
    """Check the semantic model.

    Returns {(dataset, field): _Column} (with (dataset, None) marking each declared dataset)
    and {(alias, object): primaryKey column names}.
    """
    columns, declared = {}, {}
    for ds in model.get("datasets", []):
        name = ds["name"]
        if name in declared:
            res.fail(name, "dataset step: dataset declared twice")
        declared[name] = set()
        alias, _, obj = ds["source"].partition(".")
        props, broken = None, None
        if alias not in contracts:
            broken = f"source {ds['source']!r} names unknown contract alias {alias!r}"
        else:
            objects = {o["name"]: o for o in contracts[alias].get("schema", [])}
            if obj not in objects:
                broken = f"source object {obj!r} is not in contract {alias!r}"
            else:
                props = {p["name"]: p for p in objects[obj].get("properties", [])}
        if broken:
            res.fail(name, f"contract column step: {broken}")
        for field in ds.get("fields", []):
            ref = (name, field["name"])
            if field["name"] in declared[name]:
                res.fail(".".join(ref), "field step: field declared twice")
            declared[name].add(field["name"])
            column = field["expression"].get("sql")
            if props is None:
                columns[ref] = _Column(None, None, broken)
            elif column not in props:
                why = f"reads column {column!r}, not in {ds['source']}"
                res.fail(".".join(ref), f"contract column step: {why}")
                columns[ref] = _Column(None, None, why)
            else:
                columns[ref] = _Column((alias, obj, column), props[column], None)
        for key in ds.get("primary_key", []):
            if key not in declared[name]:
                res.fail(name, f"field step: primary_key names undeclared field {key!r}")
    for relation in model.get("relationships", []):
        for side, keys in (("from", "from_columns"), ("to", "to_columns")):
            ds = relation[side]
            if ds not in declared:
                res.fail(relation["name"], f"dataset step: {side} names unknown dataset {ds!r}")
                continue
            for field in relation.get(keys, []):
                if field not in declared[ds]:
                    res.fail(
                        relation["name"],
                        f"field step: {keys} names undeclared field {field!r} of {ds}",
                    )
    for metric in model.get("metrics", []):
        for ds, field in _METRIC_REF_RE.findall(metric["expression"].get("sql", "")):
            if field not in declared.get(ds, ()):
                res.fail(metric["name"], f"field step: expression names undeclared {ds}.{field}")
    columns.update({(ds, None): None for ds in declared})
    primary_keys = {
        (alias, obj["name"]): {p["name"] for p in obj.get("properties", []) if p.get("primaryKey")}
        for alias, contract in contracts.items()
        for obj in contract.get("schema", [])
    }
    return columns, primary_keys


class _Binder:
    def __init__(self, onto, columns, primary_keys, res):
        # Walks the mapping, resolving every expression to a leaf of the binding chain.
        self.concepts = {c["concept"]: c for c in onto["ontology"]}
        self.columns, self.primary_keys, self.res = columns, primary_keys, res
        self.leaves = []  # every expression that resolved to a contract column
        self.identifiers = {}  # entity -> one leaf list per object mapping
        self.mapped = set()  # (concept, relationship) the mapping populates
        self.dangling = False  # the ontology names something undeclared

    def built_in(self, name, seen=()):
        # The built-in a value type extends, directly or through others; else None.
        if name in BUILT_INS:
            return name
        for parent in self.concepts.get(name, {}).get("extends", []):
            if parent not in seen and (found := self.built_in(parent, (*seen, name))):
                return found
        return None

    def relationship(self, concept, name):
        for relation in self.concepts.get(concept, {}).get("relationships", []):
            if relation["name"] == name:
                return relation
        return None

    def constraints(self, name, seen=()):
        # Every parsed constraint of a value type and those it extends.
        for text in self.concepts.get(name, {}).get("requires", []):
            if parsed := _constraint(name, text):
                yield name, *parsed
        for parent in self.concepts.get(name, {}).get("extends", []):
            if parent not in seen:
                yield from self.constraints(parent, (*seen, name))

    def concept_mapping(self, entry):
        concept = entry["concept"]
        if concept not in self.concepts:
            self.res.fail(concept, "mapping step: unknown concept")
            return
        for node in entry.get("object_mappings", []):
            names = [r["relationship"] for r in node.get("referent_mappings", [])]
            if "expression" in node:
                names = self.concepts[concept].get("identify_by", [])[:1]
            self.mapped.update((concept, name) for name in names)
            start = len(self.leaves)
            self.bind(concept, node, concept)
            self.identifiers.setdefault(concept, []).append(self.leaves[start:])
        for link in entry.get("link_mappings", []):
            self.link_mapping(concept, link)

    def link_mapping(self, concept, link):
        start = len(self.leaves)
        if "relationship" in link:  # a unary relationship: the concept's objects themselves
            self.declared(concept, link["relationship"])
        self.bind(concept, link["object_mapping"], concept)
        subject = {leaf.field for leaf in self.leaves[start:]}
        for child in link.get("children", []):
            relation, target = self.link(concept, child, 1)
            if (
                relation
                and relation.get("multiplicity")
                and self.concepts.get(relation["roles"][0]["concept"], {}).get("type")
                == "EntityType"
                and {leaf.field for leaf in target} > subject
            ):
                self.res.fail(
                    f"{concept}.{relation['name']}",
                    f"wrong side: the target's identifier fields contain all of {concept}'s "
                    f"{sorted(subject)} and more, so this is one-to-many; declare it on "
                    f"{relation['roles'][0]['concept']}",
                )
        datasets = sorted({leaf.dataset for leaf in self.leaves[start:]})
        if len(datasets) > 1:
            self.res.fail(
                concept,
                f"mapping step: a link mapping must read one dataset, not {', '.join(datasets)}",
            )

    def declared(self, concept, name):
        # Mark a relationship mapped; fail and return None if the concept lacks it.
        relation = self.relationship(concept, name)
        if relation is None:
            self.res.fail(f"{concept}.{name}", "mapping step: unknown relationship")
        else:
            self.mapped.add((concept, name))
        return relation

    def link(self, concept, node, depth):
        # Bind one child node; return (relationship, the leaves of its own object).
        name = node.get("relationship")
        relation = self.declared(concept, name)
        if relation is None:
            return None, []
        roles = relation.get("roles", [])
        if len(roles) != depth:
            self.res.fail(
                f"{concept}.{name}",
                f"mapping step: {len(roles)} role(s), but mapped at depth {depth}",
            )
            return None, []
        start = len(self.leaves)
        self.bind(roles[-1]["concept"], node["object_mapping"], f"{concept}.{name}")
        target = self.leaves[start:]
        for child in node.get("children", []):
            self.link(concept, child, depth + 1)
        return relation, target

    def bind(self, concept, node, ref):
        # Bind an object of `concept` described by an object or referent mapping node.
        entity = self.concepts.get(concept, {})
        is_entity = entity.get("type") == "EntityType"
        identify_by = entity.get("identify_by", [])
        if "concept" in node and node["concept"] not in self.concepts:
            self.res.fail(ref, f"mapping step: unknown concept {node['concept']!r}")
        if "expression" in node and "referent_mappings" in node:
            self.res.fail(ref, "mapping step: both expression and referent_mappings given")
        if "referent_mappings" in node:
            given = [r["relationship"] for r in node["referent_mappings"]]
            if is_entity and sorted(given) != sorted(identify_by):
                self.res.fail(
                    ref,
                    f"mapping step: referents {sorted(given)} do not cover "
                    f"{concept} identify_by {sorted(identify_by)}",
                )
            for referent in node["referent_mappings"]:
                name = referent["relationship"]
                relation = self.relationship(concept, name)
                if relation is None or not relation.get("roles"):
                    self.res.fail(
                        f"{ref}.{name}", f"mapping step: unknown relationship of {concept}"
                    )
                    continue
                self.bind(relation["roles"][0]["concept"], referent, f"{ref}.{name}")
        elif is_entity and len(identify_by) != 1:
            self.res.fail(
                ref,
                f"mapping step: one expression cannot cover {concept} "
                f"identify_by {sorted(identify_by)}",
            )
        elif is_entity:
            name = identify_by[0]
            target = self.relationship(concept, name)["roles"][0]["concept"]
            self.bind(target, node, f"{ref}.{name}")
        else:
            self.expression(concept, node.get("expression"), ref)

    def expression(self, value_type, text, ref):
        match = _EXPRESSION_RE.fullmatch(str(text))
        if not match:
            self.res.fail(
                ref,
                f"mapping step: expression {text!r} is not Dataset.field or "
                "CAST(Dataset.field AS TYPE)",
            )
            return
        dataset, field = match["dataset"], match["field"]
        if (dataset, None) not in self.columns:
            self.res.fail(ref, f"dataset step: unknown dataset {dataset!r}")
            return
        column = self.columns.get((dataset, field))
        if column is None:
            self.res.fail(ref, f"field step: dataset {dataset} has no field {field!r}")
        elif column.broken:
            self.res.fail(ref, f"contract column step: {dataset}.{field}: {column.broken}")
        else:
            self.leaves.append(_Leaf(ref, value_type, dataset, field, bool(match["cast"])))
