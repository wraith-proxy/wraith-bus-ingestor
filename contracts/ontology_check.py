"""Prove the Ossie ontology is bound to the data contracts, link by link.

The binding chain is: ontology concept, mapping, Ossie dataset field, contract column.
`check` walks it over four files (ontology, mapping, semantic model, optional sidecar)
and the parsed contracts. It reads YAML only: no database is needed, none is touched.

Pinned to apache/ossie e53fda3c61ebe1bfb169e2c341529426fb348ee7 (ontology 0.3.0.dev0).
Ossie's own validator checks neither completeness nor the expression text, so this
module does both.
"""

import ast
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

VERSION = "0.3.0.dev0"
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

# The SQL types a mapping may CAST to, and the built-ins each one's family fits.
_CAST_FITS = {
    **dict.fromkeys(("DOUBLE", "DOUBLE PRECISION", "FLOAT", "DECIMAL"), {"Float"}),
    **dict.fromkeys(("INTEGER", "BIGINT"), {"Integer"}),
    **dict.fromkeys(("VARCHAR", "TEXT"), {"String"}),
    "BOOLEAN": {"Boolean"},
    **dict.fromkeys(("DATE", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE"), {"Date", "DateTime"}),
}

# The only two `requires` forms accepted on a value type (Ossie does not parse the text).
_IN_RE = re.compile(r"(\w+) IN \(\s*('[^']*'(?:\s*,\s*'[^']*')*)\s*\)")
_REGEXP_LIKE_RE = re.compile(r"REGEXP_LIKE\((\w+), '([^']*)'\)")

# The only two mapping expressions accepted: Dataset.field, or CAST(Dataset.field AS TYPE).
# TYPE is one or more words, each optionally sized: DECIMAL(10, 2), TIMESTAMP(3) WITH TIME ZONE.
_TYPE = r"[A-Za-z]\w*(?:\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\)|\s+[A-Za-z]\w*)*"
_EXPRESSION_RE = re.compile(
    r"\s*(?P<cast>CAST\s*\(\s*)?(?P<dataset>[A-Za-z_]\w*)\.(?P<field>[A-Za-z_]\w*)"
    rf"(?(cast)\s+AS\s+(?P<to>{_TYPE})\s*\))\s*",
    re.IGNORECASE,
)
_DOTTED_PATH_RE = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_METRIC_REF_RE = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b(?!\s*\()")
# A sidecar function pointer.
_POINTER_RE = re.compile(r"(?P<file>[^:]+)::(?P<symbol>[A-Za-z_]\w*)")


# One value type bound to one dataset field by the mapping;
# ref is "Concept.relationship[.identifierPart...]"; cast is the CAST target type or None.
_Leaf = namedtuple("_Leaf", "ref value_type dataset field cast")
# What a dataset field resolves to: spot (alias, object, column) and prop (the contract
# property), or broken (why it resolves to neither).
_Column = namedtuple("_Column", "spot prop broken")


# File shapes. A spec is: str (a non-empty string), None (anything), or one of these.
_OneOf = namedtuple("_OneOf", "values")
_List = namedtuple("_List", "item filled", defaults=(False,))
_Map = namedtuple("_Map", "item")
# closed: no other keys allowed. named: the key that labels a list item (unique in the list);
# nested: that label is prefixed with the parent's.
_Obj = namedtuple(
    "_Obj", "kind required optional closed named nested", defaults=({}, True, None, False)
)

_STRINGS = _List(str, filled=True)
_ROLE = _Obj("role", {"concept": str}, {"name": str})
_RELATIONSHIP = _Obj(
    "relationship",
    {"name": str, "verbalizes": _STRINGS},
    {
        "description": None,
        "roles": _List(_ROLE),
        "multiplicity": str,
        "derived_by": _STRINGS,
        "requires": _STRINGS,
        "iri": None,
    },
    named="name",
    nested=True,
)
_CONCEPT = _Obj(
    "concept",
    {"concept": str, "type": _OneOf(("EntityType", "ValueType"))},
    {
        "description": None,
        "extends": _STRINGS,
        "derived_by": _STRINGS,
        "identify_by": _STRINGS,
        "requires": _STRINGS,
        "relationships": _List(_RELATIONSHIP),
        "iri": None,
    },
    named="concept",
)
_ONTOLOGY = _Obj(
    "ontology",
    {"version": _OneOf((VERSION,)), "name": str, "ontology": _List(_CONCEPT, filled=True)},
    {
        "description": None,
        "ai_context": None,
        "requires": _STRINGS,
        "prefixes": None,
        "ontology_mappings": None,
    },
)

_REFERENT = _Obj("referent_mapping", {"relationship": str}, {"expression": str})
_REFERENTS = _List(_REFERENT, filled=True)
_REFERENT.optional["referent_mappings"] = _REFERENTS
_OBJECT = _Obj(
    "object_mapping", {}, {"concept": str, "expression": str, "referent_mappings": _REFERENTS}
)
_LINK = _Obj("link_mapping", {"object_mapping": _OBJECT}, {"relationship": str})
_LINK.optional["children"] = _List(_LINK)
_REFERENCE = _Obj("reference", {"name": str}, {"iri": str})
_MAPPING = _Obj(
    "mapping",
    {
        "version": _OneOf((VERSION,)),
        "name": str,
        "ontology_ref": _REFERENCE,
        "semantic_model_ref": _REFERENCE,
        "concept_mappings": _List(
            _Obj(
                "concept_mapping",
                {"concept": str},
                {"object_mappings": _List(_OBJECT), "link_mappings": _List(_LINK)},
                named="concept",
            )
        ),
    },
    {"description": None, "nonportable_extensions": None},
)

# The semantic model is open: only what this module reads is shaped.
_EXPRESSION = _Obj("expression", {"sql": str}, closed=False)
_FIELD = _Obj(
    "field", {"name": str, "expression": _EXPRESSION}, closed=False, named="name", nested=True
)
_DATASET = _Obj(
    "dataset",
    {"name": str, "source": str},
    {"primary_key": _List(str), "fields": _List(_FIELD)},
    closed=False,
    named="name",
)
_JOIN = _Obj(
    "relationship",
    {"name": str, "from": str, "to": str, "from_columns": _STRINGS, "to_columns": _STRINGS},
    closed=False,
    named="name",
)
_METRIC = _Obj("metric", {"name": str, "expression": _EXPRESSION}, closed=False, named="name")
_MODEL = _Obj(
    "semantic model",
    {"name": str, "datasets": _List(_DATASET)},
    {"relationships": _List(_JOIN), "metrics": _List(_METRIC)},
    closed=False,
)

# The sidecar is closed: it holds no bindings and no nullability.
_FUNCTION = _Obj(
    "function",
    {"implementation": str},
    {"computes": _List(str), "description": None, "displayName": str},
)
# Display entry keys whose value names a relationship of the entry's concept.
_DISPLAY_POINTERS = ("titleProperty", "orderBy")
_DISPLAY = _Obj(
    "display entry",
    {},
    dict.fromkeys(("displayName", "pluralDisplayName", "icon", "status", *_DISPLAY_POINTERS), str)
    | {"renderHints": None},
)
_SIDECAR = _Obj(
    "sidecar",
    {},
    {
        "functions": _Map(_FUNCTION),
        "enums": _Map(_STRINGS),
        "row_grain": _List(str),
        "display_unread": _Map(_DISPLAY),
    },
)


def check(ontology, mapping, model, sidecar, contracts, res, repo=ROOT):
    """Check the ontology, its mapping and the semantic model against the contracts.

    Args:
        ontology: Path to the Ossie ontology file.
        mapping: Path to the Ossie mapping file.
        model: Path to the Ossie semantic model (datasets, fields, metrics).
        sidecar: Path to the local sidecar, or None while there is none.
        contracts: {dataset source alias: parsed contract}.
        res: Result that receives every pass, warning and failure.
        repo: Repository root the sidecar's function pointers resolve against.
    """
    failed_before = len(res.failures)
    onto, mapped, semantic, local = (
        _load(path, shape, res) if path else {}
        for path, shape in (
            (ontology, _ONTOLOGY),
            (mapping, _MAPPING),
            (model, _MODEL),
            (sidecar, _SIDECAR),
        )
    )
    if len(res.failures) != failed_before:
        return  # nothing below has to doubt the shape of what it walks
    print(f"\n\033[1m{onto['name']} ontology (Ossie {onto['version']})\033[0m")
    computed = {
        name for fn in local.get("functions", {}).values() for name in fn.get("computes", [])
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
    _check_unused(binder, res)
    _check_derivations(binder, res)
    _check_columns(binder, res)
    _check_primary_keys(binder, local.get("row_grain", []), res)
    if sidecar:
        _check_functions(binder, local.get("functions", {}), Path(repo), res)
        _check_enums(binder, local.get("enums", {}), res)
        _check_display(binder, local.get("display_unread", {}), res)
    optional = _check_nullability(binder, res)
    if len(res.failures) == failed_before:
        bound = {tuple(leaf.ref.split(".")[:2]) for leaf in binder.leaves}
        res.ok(
            f"{len(binder.concepts)} concepts, {len(bound)} bound properties "
            f"({optional} optional per the contract) bind to contract columns"
        )


class _UniqueKeyLoader(yaml.SafeLoader):
    # SafeLoader keeps the last of two equal keys, silently dropping what the first said.
    def construct_mapping(self, node, deep=False):
        seen = []
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                line = key_node.start_mark.line + 1
                raise yaml.YAMLError(f"duplicate key {key!r} at line {line}")
            seen.append(key)
        return super().construct_mapping(node, deep)


def _load(path, shape, res):
    """Read one YAML file and check its shape, recording every problem as a failure."""
    name = Path(path).name
    try:
        doc = yaml.load(Path(path).read_text(), Loader=_UniqueKeyLoader)
        _walk(shape, doc, name, name, res)
    # ValueError: bad encoding or scalar (2020-13-45). RecursionError: absurd or cyclic nesting.
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        res.fail(name, f"load: {' '.join(str(exc).split())}")
        return None
    return doc


def _walk(spec, node, where, key, res):
    """Check node (the value of `key`, reported against `where`) against a shape spec."""
    if spec is str:
        if not isinstance(node, str) or not node:
            res.fail(where, f"shape: {key} must be a non-empty string, got {node!r}")
    elif isinstance(spec, _OneOf):
        if node not in spec.values:
            res.fail(where, f"shape: {key} {node!r} is not {' or '.join(spec.values)}")
    elif isinstance(spec, _List):
        if not isinstance(node, list) or (spec.filled and not node):
            kind = "a non-empty list" if spec.filled else "a list"
            res.fail(where, f"shape: {key} must be {kind}, got {node!r}")
            return
        seen = set()
        for item in node:
            label = where
            named = getattr(spec.item, "named", None)
            if named and isinstance(item, dict) and isinstance(item.get(named), str):
                name = item[named]
                label = f"{where}.{name}" if spec.item.nested else name
                if name in seen:
                    res.fail(label, "shape: declared twice")
                seen.add(name)
            _walk(spec.item, item, label, key, res)
    elif isinstance(spec, (_Map, _Obj)):
        if not isinstance(node, dict):
            res.fail(where, f"shape: {key} must be a mapping, got {node!r}")
        elif isinstance(spec, _Map):
            for name, value in node.items():
                _walk(str, name, where, f"a key of {key}", res)
                _walk(spec.item, value, f"{where}.{name}", name, res)
        else:
            _walk_object(spec, node, where, res)


def _walk_object(spec, node, where, res):
    for key in spec.required:
        if key not in node:
            res.fail(where, f"shape: {spec.kind} lacks the required key {key!r}")
    known = {**spec.required, **spec.optional}
    for key, value in node.items():
        if key in known:
            _walk(known[key], value, where, key, res)
        elif spec.closed:
            res.fail(where, f"shape: key {key!r} is not allowed on a {spec.kind}")


def _check_concepts(binder, res):
    """Value types, multiplicities, and that every name the ontology uses is declared."""
    known = binder.concepts.keys() | BUILT_INS
    for name, concept in binder.concepts.items():
        if concept["type"] == "ValueType":
            reached = binder.built_ins(name)
            if not reached:
                res.fail(
                    name,
                    "value type: `extends` does not resolve to a built-in "
                    f"({', '.join(sorted(BUILT_INS))})",
                )
            elif len(reached) > 1:
                res.fail(
                    name,
                    f"value type: `extends` reaches more than one built-in: {', '.join(reached)}",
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
    if binder.dangling:
        return
    for name in binder.concepts:
        if binder.identifies_itself(name):
            res.fail(name, "identify_by leads in a cycle")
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
    """Every dotted path in a derived_by text must be `Concept.relationship[...]` and resolve."""
    for name, concept in binder.concepts.items():
        owners = [(name, concept)] + [
            (f"{name}.{r['name']}", r) for r in concept.get("relationships", [])
        ]
        for ref, owner in owners:
            for text in owner.get("derived_by", []):
                for path in _DOTTED_PATH_RE.findall(re.sub(r"'[^']*'", "''", text)):
                    head, *steps = path.split(".")
                    if head not in binder.concepts:
                        res.fail(
                            ref,
                            f"derived_by path {path!r} does not resolve: "
                            f"there is no concept {head!r}",
                        )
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
            _check_described(concept, name, res)
            if not concept.get("identify_by"):
                res.fail(name, "completeness: entity has no identify_by")
            if name not in with_objects:
                res.fail(name, "completeness: entity has no object_mappings")
        for relation in concept.get("relationships", []):
            ref = f"{name}.{relation['name']}"
            _check_described(relation, ref, res)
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


def _check_unused(binder, res):
    """Nothing the semantic model declares may sit outside the mapping."""
    for dataset, fields in binder.columns.items():
        unread = [field for field in fields if (dataset, field) not in binder.read]
        if len(unread) == len(fields):
            res.fail(dataset, "completeness: no mapping uses this dataset")
            continue
        for field in unread:
            res.fail(f"{dataset}.{field}", "completeness: no mapping uses this field")


def _check_described(node, ref, res):
    """The map is read by agents: a name alone does not say what a thing means."""
    if not str(node.get("description") or "").strip():
        res.fail(ref, "completeness: no description")


def _optional(prop):
    return not (prop.get("required") or prop.get("primaryKey"))


def _check_columns(binder, res):
    """Type fit, declared casts and constraints of every bound value type against its column."""
    for leaf in dict.fromkeys(binder.leaves):
        prop = binder.column(leaf).prop
        built_in = binder.built_in(leaf.value_type)
        holds, logical = _BUILT_IN_HOLDS.get(built_in), prop.get("logicalType")
        if leaf.cast:
            # sizes do not change the family: DECIMAL(10, 2) is DECIMAL
            target = " ".join(re.sub(r"\([^)]*\)", " ", leaf.cast).upper().split())
            fits = _CAST_FITS.get(target)
            if fits is None:
                res.fail(leaf.ref, f"cast: {leaf.cast!r} is not a known SQL type")
            elif holds and built_in not in fits:
                res.fail(
                    leaf.ref,
                    f"cast: {leaf.cast!r} does not fit {leaf.value_type} ({built_in})",
                )
        elif holds and logical and logical not in holds:
            res.fail(
                leaf.ref,
                f"type fit: {leaf.value_type} ({built_in}) over contract logicalType "
                f"{logical!r}; map CAST({leaf.dataset}.{leaf.field} AS ...) if intended",
            )
        patterns, allowed = binder.constraints(leaf.value_type)
        for owner, pattern in patterns:
            for example in prop.get("examples") or []:
                if not re.search(pattern, str(example)):
                    res.fail(
                        leaf.ref,
                        f"contract example {example!r} does not match {owner} pattern {pattern}",
                    )
        enum = {e["value"] for e in prop.get("enum") or []}
        if allowed is not None and enum:
            if extra := allowed - enum:
                res.fail(
                    leaf.ref,
                    f"{leaf.value_type} allows {sorted(extra)} which the contract does not",
                )
            if missing := enum - allowed:
                res.fail(
                    leaf.ref,
                    f"contract allows {sorted(missing)} which {leaf.value_type} does not",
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
            spots = [binder.column(x) for x in leaves]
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
        if _optional(binder.column(leaf).prop):
            res.warn(
                leaf.ref,
                f"identifier part reads optional column {leaf.dataset}."
                f"{leaf.field}: a row with a null there forms no object",
            )
    return len(
        {
            tuple(leaf.ref.split(".")[:2])
            for leaf in binder.leaves
            if _optional(binder.column(leaf).prop)
        }
    )


def _check_functions(binder, functions, repo, res):
    """Pointers name real Python symbols; `computes` only what nothing else supplies."""
    for name, function in functions.items():
        if problem := _pointer_problem(function["implementation"], repo):
            res.fail(name, f"implementation {problem}")
        for computed in function.get("computes", []):
            concept, _, relation = computed.partition(".")
            if binder.relationship(concept, relation) is None:
                res.fail(name, f"computes names no relationship: {computed!r}")
            elif relation in binder.concepts[concept].get("identify_by", []):
                res.fail(name, f"computes {computed!r}, which identifies {concept}")
            elif (concept, relation) in binder.mapped:
                res.fail(name, f"computes {computed!r}, which is already mapped")


def _pointer_problem(pointer, repo):
    """Why `path::symbol` names no top-level def or class of a Python file under `repo`."""
    match = _POINTER_RE.fullmatch(pointer)
    if not match:
        return f"{pointer!r} is not path::symbol"
    file, symbol = match["file"], match["symbol"]
    if not file.endswith(".py"):
        return f"file {file!r} is not a Python file"
    try:
        source = (repo / file).resolve()
        if not (source.is_relative_to(repo.resolve()) and source.is_file()):
            return f"file {file!r} does not exist in the repository"
        body = ast.parse(source.read_bytes()).body
    except (OSError, ValueError, SyntaxError, RecursionError) as exc:
        return f"file {file!r} cannot be read as Python: {exc}"
    defines = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    if not any(isinstance(node, defines) and node.name == symbol for node in body):
        return f"symbol {symbol!r} not defined in {file}"
    return None


def _check_enums(binder, enums, res):
    """The one deliberate duplicate: each IN value type has an equal list, and vice versa."""
    allowed = {
        name: values
        for name, concept in binder.concepts.items()
        if concept["type"] == "ValueType" and (values := binder.constraints(name)[1]) is not None
    }
    for name in enums.keys() - allowed.keys():
        res.fail(name, "enums: there is no value type with an IN constraint of this name")
    for name, values in allowed.items():
        if name not in enums:
            res.fail(name, "enums: IN value type has no list in the sidecar")
            continue
        listed = set(enums[name])
        if repeated := sorted(v for v in listed if enums[name].count(v) > 1):
            res.fail(name, f"enums: list has {repeated} more than once")
        if extra := listed - values:
            res.fail(name, f"enums: list has {sorted(extra)} which the constraint forbids")
        if missing := values - listed:
            res.fail(name, f"enums: list lacks {sorted(missing)} which the constraint allows")


def _check_display(binder, entries, res):
    """Nothing reads this metadata yet, so only its names can be held to account."""
    for name, entry in entries.items():
        concept, dot, relation = name.partition(".")
        if concept not in binder.concepts or (
            dot and binder.relationship(concept, relation) is None
        ):
            res.fail(name, "display_unread: names no concept or relationship")
            continue
        for key in _DISPLAY_POINTERS:
            if key in entry and binder.relationship(concept, entry[key]) is None:
                res.fail(
                    name,
                    f"display_unread: {key} {entry[key]!r} is no relationship of {concept}",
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

    Returns {dataset: {field: _Column}} and {(alias, object): primaryKey column names}.
    """
    columns = {}
    for ds in model["datasets"]:
        name = ds["name"]
        fields = columns[name] = {}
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
            column = field["expression"]["sql"]
            if props is None:
                fields[field["name"]] = _Column(None, None, broken)
            elif column not in props:
                why = f"reads column {column!r}, not in {ds['source']}"
                res.fail(f"{name}.{field['name']}", f"contract column step: {why}")
                fields[field["name"]] = _Column(None, None, why)
            else:
                fields[field["name"]] = _Column((alias, obj, column), props[column], None)
        for key in ds.get("primary_key", []):
            if key not in fields:
                res.fail(name, f"field step: primary_key names undeclared field {key!r}")
    for relation in model.get("relationships", []):
        for side, keys in (("from", "from_columns"), ("to", "to_columns")):
            ds = relation[side]
            if ds not in columns:
                res.fail(relation["name"], f"dataset step: {side} names unknown dataset {ds!r}")
                continue
            for field in relation[keys]:
                if field not in columns[ds]:
                    res.fail(
                        relation["name"],
                        f"field step: {keys} names undeclared field {field!r} of {ds}",
                    )
    for metric in model.get("metrics", []):
        for ds, field in _METRIC_REF_RE.findall(metric["expression"]["sql"]):
            if field not in columns.get(ds, ()):
                res.fail(metric["name"], f"field step: expression names undeclared {ds}.{field}")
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
        self.read = set()  # (dataset, field) some mapping expression names
        self.dangling = False  # the ontology names something undeclared

    def relationship(self, concept, name):
        for relation in self.concepts.get(concept, {}).get("relationships", []):
            if relation["name"] == name:
                return relation
        return None

    def lineage(self, name, seen=()):
        # name and all it extends; None if that hits a cycle, an entity or an unknown name
        if name in BUILT_INS:
            return [name]
        concept = self.concepts.get(name)
        if name in seen or concept is None or concept["type"] != "ValueType":
            return None
        found = [name]
        for parent in concept.get("extends", []):
            above = self.lineage(parent, (*seen, name))
            if above is None:
                return None
            found += above
        return list(dict.fromkeys(found))

    def built_ins(self, name):
        return sorted(BUILT_INS.intersection(self.lineage(name) or []))

    def built_in(self, name):
        found = self.built_ins(name)
        return found[0] if len(found) == 1 else None

    def constraints(self, name):
        # (patterns with their declaring type, intersection of the IN lists or None)
        patterns, allowed = [], None
        for owner in self.lineage(name) or []:
            for text in self.concepts.get(owner, {}).get("requires", []):
                kind, value = _constraint(owner, text) or (None, None)
                if kind == "pattern":
                    patterns.append((owner, value))
                elif kind == "in":
                    allowed = value if allowed is None else allowed & value
        return patterns, allowed

    def identifies_itself(self, name, via=()):
        # an identifier that leads back to its own entity can never be bound
        for part in self.concepts.get(name, {}).get("identify_by", []):
            target = self.relationship(name, part)["roles"][0]["concept"]
            if target in (*via, name) or self.identifies_itself(target, (*via, name)):
                return True
        return False

    def column(self, leaf):
        return self.columns[leaf.dataset][leaf.field]

    def spots(self, leaves):
        # {(identifier part, contract column)}: what an object is made of, whatever the dataset
        return {(leaf.ref, self.column(leaf).spot) for leaf in leaves}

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
            self.one_dataset(concept, "an object mapping", start)
        for link in entry.get("link_mappings", []):
            self.link_mapping(concept, link)

    def link_mapping(self, concept, link):
        start, failed_before = len(self.leaves), len(self.res.failures)
        if "relationship" in link:  # only a unary one is populated by the objects alone
            relation = self.relationship(concept, link["relationship"])
            if relation and relation.get("roles"):
                self.res.fail(
                    f"{concept}.{link['relationship']}",
                    "mapping step: only a unary relationship (no roles) maps at level 1",
                )
            else:
                self.declared(concept, link["relationship"])
        self.bind(concept, link["object_mapping"], concept)
        subject = {leaf.field for leaf in self.leaves[start:]}
        if len(self.res.failures) == failed_before:
            self.same_object(concept, self.leaves[start:])
        for child in link.get("children", []):
            relation, target = self.link(concept, child, [])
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
        self.one_dataset(concept, "a link mapping", start)

    def same_object(self, concept, leaves):
        # a link's subject must be made of the columns that form the concept's objects
        found = self.spots(leaves)
        if all(self.spots(mapping) != found for mapping in self.identifiers.get(concept, [])):
            read = sorted(f"{ref} from {'.'.join(spot)}" for ref, spot in found)
            self.res.fail(
                concept,
                "mapping step: link subject reads other contract columns than any object "
                f"mapping of {concept}: {read}",
            )

    def one_dataset(self, concept, what, start):
        datasets = sorted({leaf.dataset for leaf in self.leaves[start:]})
        if len(datasets) > 1:
            self.res.fail(
                concept, f"mapping step: {what} must read one dataset, not {', '.join(datasets)}"
            )

    def declared(self, concept, name):
        # Mark a relationship mapped; fail and return None if the concept lacks it.
        relation = self.relationship(concept, name)
        if relation is None:
            self.res.fail(f"{concept}.{name}", "mapping step: unknown relationship")
        else:
            self.mapped.add((concept, name))
        return relation

    def link(self, concept, node, parents):
        # bind one child node; return (relationship, the leaves of its own object)
        name = node.get("relationship")
        relation = self.declared(concept, name)
        if relation is None:
            return None, []
        roles = [role["concept"] for role in relation.get("roles", [])]
        # a node at depth n binds the nth role; the ones before it are its ancestors'
        if len(roles) != len(parents) + 1 or roles[:-1] != parents:
            self.res.fail(
                f"{concept}.{name}",
                f"mapping step: roles {roles} do not extend the parent's roles {parents} by one "
                f"(mapped at depth {len(parents) + 1})",
            )
            return None, []
        start = len(self.leaves)
        self.bind(roles[-1], node["object_mapping"], f"{concept}.{name}")
        target = self.leaves[start:]
        for child in node.get("children", []):
            self.link(concept, child, roles)
        return relation, target

    def bind(self, concept, node, ref):
        # Bind an object of `concept` described by an object or referent mapping node.
        entity = self.concepts.get(concept, {})
        is_entity = entity.get("type") == "EntityType"
        identify_by = entity.get("identify_by", [])
        named = node.get("concept", concept)
        if named != concept:
            known = named in self.concepts or named in BUILT_INS
            self.res.fail(
                ref,
                f"mapping step: {'wrong' if known else 'unknown'} concept {named!r}, "
                f"this object is a {concept}",
            )
        if "expression" in node and "referent_mappings" in node:
            self.res.fail(ref, "mapping step: both expression and referent_mappings given")
        if "referent_mappings" in node and not is_entity:
            self.res.fail(ref, f"mapping step: referent_mappings on {concept}, not an entity")
        elif "referent_mappings" in node:
            given = [r["relationship"] for r in node["referent_mappings"]]
            if sorted(given) != sorted(identify_by):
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
            # `concept` labels this entity, not its identifier: already judged above
            part = {key: value for key, value in node.items() if key != "concept"}
            self.bind(target, part, f"{ref}.{name}")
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
        if dataset not in self.columns:
            self.res.fail(ref, f"dataset step: unknown dataset {dataset!r}")
            return
        self.read.add((dataset, field))
        column = self.columns[dataset].get(field)
        if column is None:
            self.res.fail(ref, f"field step: dataset {dataset} has no field {field!r}")
        elif column.broken:
            self.res.fail(ref, f"contract column step: {dataset}.{field}: {column.broken}")
        else:
            self.leaves.append(_Leaf(ref, value_type, dataset, field, match["to"]))
