"""ontology_check.check: the Ossie ontology must stay bound, link by link, to the contracts
(concept -> mapping -> dataset field -> contract column). No database is touched.

Fixtures: entity Thing, identified by (ownedBy -> Owner, code), with one plain property n,
all read from contract alias `c`, object `tbl`."""

import importlib.util
import re
import sys
from pathlib import Path

import pytest
import yaml

CONTRACTS_DIR = Path(__file__).resolve().parent.parent / "contracts"
sys.path.insert(0, str(CONTRACTS_DIR))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, CONTRACTS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validate = _load("validate")
ontology_check = _load("ontology_check")
SIDECAR = CONTRACTS_DIR / "ontology.sidecar.yaml"


def col(name, logical="string", pk=False, required=True, **extra):
    """One contract property."""
    flags = {**({"primaryKey": True} if pk else {}), **({"required": True} if required else {})}
    return {"name": name, "logicalType": logical, **flags, **extra}


def rel(name, concept, multiplicity="ManyToOne"):
    """One binary relationship (a property or a link)."""
    return {
        "name": name,
        "description": f"The {name}.",
        "roles": [{"concept": concept}],
        **({"multiplicity": multiplicity} if multiplicity else {}),
        "verbalizes": [f"{name} is {{{concept}}}"],
    }


def dataset(name, **fields):
    """One Ossie dataset over c.tbl; fields: {field name: contract column}."""
    return {
        "name": name,
        "source": "c.tbl",
        "primary_key": [next(iter(fields))],
        "fields": [{"name": f, "expression": {"sql": c}} for f, c in fields.items()],
    }


def refs(**exprs):
    """Referent mappings {relationship: expression, or a nested referent list}."""
    return [
        {"relationship": r, ("referent_mappings" if isinstance(e, list) else "expression"): e}
        for r, e in exprs.items()
    ]


class Case:
    """A clean in-memory ontology, mapping, model and contract; mutate, then run()."""

    def __init__(self):
        self.columns = [col("owner"), col("code"), col("n")]
        self.onto = {
            "version": "0.3.0.dev0",
            "name": "o",
            "ontology": [
                {"concept": "OwnerRef", "type": "ValueType", "extends": ["String"]},
                {"concept": "Code", "type": "ValueType", "extends": ["String"]},
                {
                    "concept": "Owner",
                    "type": "EntityType",
                    "description": "A owner.",
                    "identify_by": ["ownerRef"],
                    "relationships": [rel("ownerRef", "OwnerRef", "OneToOne")],
                },
                {
                    "concept": "Thing",
                    "type": "EntityType",
                    "description": "A thing.",
                    "identify_by": ["ownedBy", "code"],
                    "relationships": [
                        rel("ownedBy", "Owner"),
                        rel("code", "Code"),
                        rel("n", "String"),
                    ],
                },
            ],
        }
        identity = refs(ownedBy=refs(ownerRef="Thing.ownerRef"), code="Thing.code")
        self.mapping = {
            "version": "0.3.0.dev0",
            "name": "map",
            "ontology_ref": {"name": "o", "iri": "./o.yaml"},
            "semantic_model_ref": {"name": "m", "iri": "./model.yaml"},
            "concept_mappings": [
                {
                    "concept": "Owner",
                    "object_mappings": [{"referent_mappings": refs(ownerRef="Owner.ownerRef")}],
                },
                {
                    "concept": "Thing",
                    "object_mappings": [{"referent_mappings": identity}],
                    "link_mappings": [
                        {
                            "object_mapping": {"referent_mappings": identity},
                            "children": [
                                {
                                    "relationship": "ownedBy",
                                    "object_mapping": {
                                        "referent_mappings": refs(ownerRef="Thing.ownerRef")
                                    },
                                },
                                {
                                    "relationship": "code",
                                    "object_mapping": {"expression": "Thing.code"},
                                },
                                {"relationship": "n", "object_mapping": {"expression": "Thing.n"}},
                            ],
                        }
                    ],
                },
            ],
        }
        self.model = {
            "version": "0.3.0.dev0",
            "name": "m",
            "datasets": [
                dataset("Owner", ownerRef="owner"),
                dataset("Thing", ownerRef="owner", code="code", n="n"),
            ],
            "relationships": [],
            "metrics": [{"name": "things", "expression": {"sql": "COUNT(Thing.code)"}}],
        }
        self.sidecar = {}

    # --- reaching into the fixture ---
    def concept(self, name):
        return next(c for c in self.onto["ontology"] if c["concept"] == name)

    def relationship(self, concept, name):
        return next(r for r in self.concept(concept)["relationships"] if r["name"] == name)

    def column(self, name):
        return next(c for c in self.columns if c["name"] == name)

    @property
    def thing(self):
        return self.mapping["concept_mappings"][1]

    def child(self, name):
        children = self.thing["link_mappings"][0]["children"]
        return next(c for c in children if c["relationship"] == name)

    def add(self, name, concept, expression=None, column=None, multiplicity="ManyToOne"):
        """Add relationship `name` to Thing, optionally mapped to `expression`."""
        self.concept("Thing")["relationships"].append(rel(name, concept, multiplicity))
        if column:
            self.columns.append(column)
            self.model["datasets"][1]["fields"].append(
                {"name": name, "expression": {"sql": column["name"]}}
            )
        if expression:
            self.thing["link_mappings"][0]["children"].append(
                {"relationship": name, "object_mapping": {"expression": expression}}
            )

    def value_type(self, name, base="String", requires=None):
        self.onto["ontology"].append(
            {
                "concept": name,
                "type": "ValueType",
                "extends": [base],
                **({"requires": [requires]} if requires else {}),
            }
        )

    def run(self, tmp_path, raw=None, contracts=None, **kwargs):
        """Write the files and check them; raw {file stem: text} overrides a file."""
        paths = []
        for name, doc in (("o", self.onto), ("mapping", self.mapping), ("model", self.model)):
            paths.append(tmp_path / f"{name}.yaml")
            paths[-1].write_text((raw or {}).get(name, yaml.safe_dump(doc, sort_keys=False)))
        sidecar = tmp_path / "sidecar.yaml"
        sidecar.write_text((raw or {}).get("sidecar", yaml.safe_dump(self.sidecar)))
        contracts = contracts or {"c": {"schema": [{"name": "tbl", "properties": self.columns}]}}
        res = validate.Result()
        ontology_check.check(*paths, sidecar, contracts, res, **kwargs)
        return res


def function(implementation="backend/app.py::predict", **extra):
    """One sidecar function entry; by default it points at a symbol this repo really has."""
    return {"implementation": implementation, **extra}


def assert_fails(res, *needles):
    """Some one failure message contains every needle."""
    assert any(all(n in f for n in needles) for f in res.failures), res.failures


REAL_FILES = {
    "ontology": "ontology.ossie.yaml",
    "mapping": "mapping.ossie.yaml",
    "model": "metrics.ossie.yaml",
    "sidecar": "ontology.sidecar.yaml",
}


def real(name):
    return yaml.safe_load((CONTRACTS_DIR / name).read_text())


def check_real(tmp_path=None, selected=None, **mutate):
    """Check the real files against the real contracts (`selected` file names, or all).

    mutate: {a REAL_FILES key: function editing that document}, applied to copies in
    tmp_path (all four move together: the mapping's iri references resolve beside it).
    """
    files = {key: CONTRACTS_DIR / name for key, name in REAL_FILES.items()}
    if mutate:
        for key, name in REAL_FILES.items():
            doc = real(name)
            mutate.get(key, lambda _: None)(doc)
            files[key] = tmp_path / name
            files[key].write_text(yaml.safe_dump(doc, sort_keys=False))
    res = validate.Result()
    contracts = ontology_check.load_contracts(CONTRACTS_DIR, selected, res)
    ontology_check.check(*files.values(), contracts, res)
    return res


def test_clean_case_passes_with_no_warnings(tmp_path):
    res = Case().run(tmp_path)
    assert res.failures == [] and res.warnings == [] and res.passes == 1


# --- the binding chain: concept -> mapping -> dataset field -> contract column --------------


def test_mapping_naming_an_unknown_concept_fails(tmp_path):
    case = Case()
    case.thing["concept"] = "Ghost"
    assert_fails(case.run(tmp_path), "Ghost", "unknown concept")


def test_mapping_naming_an_unknown_relationship_fails(tmp_path):
    case = Case()
    case.child("n")["relationship"] = "ghost"
    assert_fails(case.run(tmp_path), "Thing.ghost", "unknown relationship")


def test_mapping_naming_an_unknown_dataset_fails(tmp_path):
    case = Case()
    case.child("n")["object_mapping"]["expression"] = "Ghost.n"
    assert_fails(case.run(tmp_path), "Thing.n", "unknown dataset 'Ghost'")


def test_mapping_naming_an_unknown_field_fails(tmp_path):
    case = Case()
    case.child("n")["object_mapping"]["expression"] = "Thing.ghost"
    assert_fails(case.run(tmp_path), "Thing.n", "no field 'ghost'")


def test_expression_that_is_not_a_field_or_cast_fails(tmp_path):
    case = Case()
    case.child("n")["object_mapping"]["expression"] = "UPPER(Thing.n)"
    assert_fails(case.run(tmp_path), "Thing.n", "UPPER(Thing.n)")


def test_field_reading_a_column_the_contract_lacks_fails(tmp_path):
    case = Case()
    case.model["datasets"][1]["fields"][2]["expression"]["sql"] = "ghost"
    assert_fails(case.run(tmp_path), "Thing.n", "'ghost'")


def test_dataset_source_naming_a_missing_object_fails(tmp_path):
    case = Case()
    case.model["datasets"][1]["source"] = "c.nope"
    assert_fails(case.run(tmp_path), "Thing", "'nope'")


def test_dataset_source_naming_an_unknown_contract_alias_fails(tmp_path):
    case = Case()
    case.model["datasets"][1]["source"] = "zzz.tbl"
    assert_fails(case.run(tmp_path), "Thing", "'zzz'")


def test_mapping_reference_to_another_ontology_name_fails(tmp_path):
    case = Case()
    case.mapping["ontology_ref"]["name"] = "other"
    assert_fails(case.run(tmp_path), "ontology_ref", "'other'")


def test_primary_key_naming_an_undeclared_field_fails(tmp_path):
    case = Case()
    case.model["datasets"][1]["primary_key"] = ["zzz"]
    assert_fails(case.run(tmp_path), "Thing", "'zzz'")


def test_model_relationship_naming_an_undeclared_field_fails(tmp_path):
    case = Case()
    case.model["relationships"] = [
        {
            "name": "r",
            "from": "Thing",
            "to": "Owner",
            "from_columns": ["zzz"],
            "to_columns": ["ownerRef"],
        }
    ]
    assert_fails(case.run(tmp_path), "r", "'zzz'")


def join(name, source, from_columns, target, to_columns):
    """One semantic-model relationship (an equi-join)."""
    return {
        "name": name,
        "from": source,
        "from_columns": from_columns,
        "to": target,
        "to_columns": to_columns,
    }


def test_relationship_onto_the_full_target_primary_key_passes(tmp_path):
    case = Case()
    case.model["relationships"] = [join("r", "Thing", ["ownerRef"], "Owner", ["ownerRef"])]
    assert case.run(tmp_path).failures == []


def test_relationship_onto_half_the_target_primary_key_fails(tmp_path):
    """A join on half a key fans out: one row can match several objects."""
    case = Case()
    case.model["datasets"][1]["primary_key"] = ["ownerRef", "code"]
    case.model["relationships"] = [join("r", "Owner", ["ownerRef"], "Thing", ["ownerRef"])]
    assert_fails(case.run(tmp_path), "r", "primary key", "code")


def test_relationship_onto_a_non_key_column_fails(tmp_path):
    case = Case()
    case.model["relationships"] = [join("r", "Owner", ["ownerRef"], "Thing", ["code"])]
    assert_fails(case.run(tmp_path), "r", "primary key")


def test_metric_naming_an_undeclared_field_fails(tmp_path):
    case = Case()
    case.model["metrics"][0]["expression"]["sql"] = "SUM(Thing.missing)"
    assert_fails(case.run(tmp_path), "things", "Thing.missing")


# --- shape: the pinned schema is closed, names are unique ----------------------------------


def test_keys_the_pinned_schema_does_not_allow_fail(tmp_path):
    for where, key, target in (
        ("o", "titleProperty", lambda c: c.onto),
        ("Thing", "ai_context", lambda c: c.concept("Thing")),
        ("Thing.n", "nullable", lambda c: c.relationship("Thing", "n")),
        ("Thing.n", "label", lambda c: c.relationship("Thing", "n")["roles"][0]),
        ("map", "grain", lambda c: c.mapping),
        ("Thing", "grain", lambda c: c.thing),
        ("Thing", "nullable", lambda c: c.child("n")["object_mapping"]),
        ("Thing", "through", lambda c: c.child("n")),
    ):
        case = Case()
        target(case)[key] = True
        assert_fails(case.run(tmp_path), where, repr(key))


def test_missing_required_key_fails_without_crashing(tmp_path):
    case = Case()
    del case.relationship("Thing", "n")["verbalizes"]
    assert_fails(case.run(tmp_path), "Thing.n", "'verbalizes'")


def test_duplicate_concept_and_relationship_names_fail(tmp_path):
    case = Case()
    case.value_type("Code")
    assert_fails(case.run(tmp_path), "Code", "twice")
    case = Case()
    case.concept("Thing")["relationships"].append(rel("n", "String"))
    assert_fails(case.run(tmp_path), "Thing.n", "twice")


# --- value types and relationships ----------------------------------------------------------


def test_value_type_that_reaches_no_built_in_fails(tmp_path):
    case = Case()
    case.concept("Code")["extends"] = ["Double"]
    assert_fails(case.run(tmp_path), "Code", "built-in")
    case = Case()
    del case.concept("Code")["extends"]
    assert_fails(case.run(tmp_path), "Code", "built-in")


def test_requires_in_any_other_form_fails(tmp_path):
    for text in ("Code == 'a' OR Code == 'b'", "Other IN ('a')", "REGEXP_LIKE(Code, '(')"):
        case = Case()
        case.concept("Code")["requires"] = [text]
        assert_fails(case.run(tmp_path), "Code", "requires")


def test_multiplicity_the_spec_does_not_have_fails(tmp_path):
    case = Case()
    case.relationship("Thing", "n")["multiplicity"] = "OneToMany"
    assert_fails(case.run(tmp_path), "Thing.n", "OneToMany")


def test_role_concept_that_is_not_declared_fails(tmp_path):
    case = Case()
    case.add("m", "Ghost")
    assert_fails(case.run(tmp_path), "Thing.m", "'Ghost'")


def test_identify_by_naming_an_undeclared_relationship_fails(tmp_path):
    case = Case()
    case.concept("Thing")["identify_by"] = ["ghost"]
    assert_fails(case.run(tmp_path), "Thing", "identify_by", "'ghost'")


# --- completeness: a deleted mapping must not pass ------------------------------------------


def test_entity_without_object_mappings_fails(tmp_path):
    case = Case()
    del case.mapping["concept_mappings"][0]
    assert_fails(case.run(tmp_path), "Owner", "object_mappings")


def test_partly_mapped_composite_identifier_fails(tmp_path):
    case = Case()
    case.thing["object_mappings"][0] = {"referent_mappings": refs(code="Thing.code")}
    assert_fails(case.run(tmp_path), "Thing", "identify_by", "ownedBy")


def test_partly_mapped_nested_identifier_fails(tmp_path):
    case = Case()
    case.child("ownedBy")["object_mapping"] = {"referent_mappings": refs(code="Thing.code")}
    assert_fails(case.run(tmp_path), "Thing.ownedBy", "identify_by", "ownerRef")


def test_unmapped_relationship_fails(tmp_path):
    case = Case()
    case.add("m", "String")
    assert_fails(case.run(tmp_path), "Thing.m", "not mapped")


def test_derived_relationship_needs_no_mapping(tmp_path):
    case = Case()
    case.add("m", "String")
    case.relationship("Thing", "m")["derived_by"] = ["Thing.n"]
    assert case.run(tmp_path).failures == []


def test_relationship_a_sidecar_function_computes_needs_no_mapping(tmp_path):
    case = Case()
    case.add("m", "String")
    case.sidecar = {"functions": {"f": function(computes=["Thing.m"])}}
    assert case.run(tmp_path).failures == []


def test_dataset_no_mapping_uses_fails(tmp_path):
    case = Case()
    case.model["datasets"].append(dataset("Spare", n="n"))
    res = case.run(tmp_path)
    assert res.failures == ["Spare: completeness: no mapping uses this dataset"]


def test_dataset_field_no_mapping_uses_fails(tmp_path):
    case = Case()
    case.model["datasets"][1]["fields"].append({"name": "x", "expression": {"sql": "n"}})
    res = case.run(tmp_path)
    assert res.failures == ["Thing.x: completeness: no mapping uses this field"]


# --- type fit and declared casts ------------------------------------------------------------


def typed(base, logical, expression="Thing.n"):
    """Thing.n typed as a value type over `base`, reading a contract column of type `logical`."""
    case = Case()
    case.value_type("T", base)
    case.relationship("Thing", "n")["roles"] = [{"concept": "T"}]
    case.relationship("Thing", "n")["verbalizes"] = ["n is {T}"]
    case.column("n")["logicalType"] = logical
    case.child("n")["object_mapping"]["expression"] = expression
    return case


def test_base_type_the_contract_column_cannot_hold_fails(tmp_path):
    for base, logical in (
        ("Float", "string"),
        ("Integer", "number"),  # a number column can hold 2.5; Integer promises it cannot
        ("String", "integer"),
        ("Boolean", "string"),
        ("DateTime", "integer"),
        ("Date", "string"),
    ):
        res = typed(base, logical).run(tmp_path)
        assert_fails(res, "Thing.n", base, logical)


def test_base_types_the_contract_column_can_hold_pass(tmp_path):
    for base, logical in (
        ("Float", "integer"),
        ("Float", "number"),
        ("Integer", "integer"),
        ("Boolean", "boolean"),
        ("DateTime", "timestamp"),
        ("Date", "date"),
    ):
        assert typed(base, logical).run(tmp_path).failures == [], (base, logical)


def test_declared_cast_excuses_a_type_difference(tmp_path):
    case = typed("Float", "string", "CAST(Thing.n AS DOUBLE)")
    assert case.run(tmp_path).failures == []


def test_link_referent_is_judged_against_the_target_identifiers_value_type(tmp_path):
    case = Case()
    case.concept("OwnerRef")["extends"] = ["Integer"]
    res = case.run(tmp_path)
    assert_fails(res, "Thing.ownedBy.ownerRef", "Integer", "string")


# --- constraints against the contract: pattern vs examples, IN vs enum ----------------------


def constrained(requires, **column):
    """Thing.code's value type states `requires`; its contract column carries `column`."""
    case = Case()
    case.concept("Code")["requires"] = [requires]
    if " IN (" in requires:
        case.sidecar = {"enums": {"Code": re.findall(r"'([^']*)'", requires)}}
    case.column("code").update(column)
    return case


def test_contract_example_the_pattern_rejects_fails(tmp_path):
    case = constrained(
        "REGEXP_LIKE(Code, '^[0-9]{4}[A-Za-z0-9]+$')", examples=["1800STIN0P1", "k28"]
    )
    assert_fails(case.run(tmp_path), "Thing.code", "'k28'")


def test_examples_matching_the_pattern_pass(tmp_path):
    case = constrained("REGEXP_LIKE(Code, '^[0-9]{4}[A-Za-z0-9]+$')", examples=["1800STIN0P1"])
    assert case.run(tmp_path).failures == []


def test_inherited_constraint_applies(tmp_path):
    case = constrained("REGEXP_LIKE(Code, '^a')", examples=["b"])
    case.value_type("Sub", "Code")
    case.relationship("Thing", "code")["roles"] = [{"concept": "Sub"}]
    assert_fails(case.run(tmp_path), "Thing.code", "'b'")


def enum(*values):
    return [{"value": v} for v in values]


def test_contract_enum_value_the_ontology_forbids_fails(tmp_path):
    case = constrained("Code IN ('a', 'b')", enum=enum("a", "b", "*"))
    assert_fails(case.run(tmp_path), "Thing.code", "'*'")


def test_ontology_enum_value_the_contract_forbids_fails(tmp_path):
    case = constrained("Code IN ('a', 'b')", enum=enum("a"))
    assert_fails(case.run(tmp_path), "Thing.code", "'b'")


def test_matching_enums_pass(tmp_path):
    case = constrained("Code IN ('a', 'b')", enum=enum("a", "b"))
    assert case.run(tmp_path).failures == []


# --- nullability is read from the contract, never declared ----------------------------------


def test_optional_property_needs_no_declaration_and_is_counted(tmp_path, capsys):
    """Replaces the old `nullable: true` parity failures: the contract alone says so."""
    case = Case()
    case.column("n").pop("required")
    res = case.run(tmp_path)
    assert res.failures == [] and res.warnings == []
    assert "(1 optional per the contract)" in capsys.readouterr().out


def test_declaring_nullability_in_the_ontology_fails(tmp_path):
    """Replaces `nullable over a required column fails`: there is nothing to declare."""
    case = Case()
    case.relationship("Thing", "n")["nullable"] = True
    assert_fails(case.run(tmp_path), "Thing.n", "'nullable'")


def test_optional_identifier_part_warns(tmp_path):
    case = Case()
    case.column("code").pop("required")
    res = case.run(tmp_path)
    assert res.failures == []
    assert len(res.warnings) == 1 and "Thing.code" in res.warnings[0], res.warnings


def test_primary_key_column_is_never_optional(tmp_path, capsys):
    case = Case()
    case.column("code").pop("required")
    case.column("code")["primaryKey"] = True
    assert case.run(tmp_path).warnings == []
    assert "(0 optional per the contract)" in capsys.readouterr().out


# --- primary-key parity, only for row-grain concepts ----------------------------------------


def keyed(*pk):
    case = Case()
    for name in pk:
        case.column(name)["primaryKey"] = True
    return case


def row_grain(case, *names):
    case.sidecar = {"row_grain": list(names)}
    return case


def test_row_grain_identifier_must_match_the_contracts_primary_key(tmp_path):
    res = row_grain(keyed("code"), "Thing").run(tmp_path)
    assert_fails(res, "Thing", "primaryKey", "'owner'")


def test_row_grain_identifier_matching_the_primary_key_passes(tmp_path):
    assert row_grain(keyed("code", "owner"), "Thing").run(tmp_path).failures == []


def test_derived_view_is_not_held_to_the_contracts_primary_key(tmp_path):
    """Not listed as row grain (distinct values, aggregate): another key is fine."""
    assert keyed("code").run(tmp_path).failures == []


def test_row_grain_naming_no_entity_fails(tmp_path):
    assert_fails(row_grain(Case(), "Ghost").run(tmp_path), "Ghost", "row_grain")


# --- wrong side: one-to-many written from the one side --------------------------------------


def one_to_many(multiplicity="ManyToOne", child_expression="Thing.ownerRef"):
    """Owner declares a link to Thing, whose identifier is a strict superset of Owner's."""
    case = Case()
    case.concept("Owner")["relationships"].append(rel("owns", "Thing", multiplicity))
    case.mapping["concept_mappings"][0]["link_mappings"] = [
        {
            "object_mapping": {"referent_mappings": refs(ownerRef="Thing.ownerRef")},
            "children": [
                {
                    "relationship": "owns",
                    "object_mapping": {
                        "referent_mappings": refs(
                            ownedBy=refs(ownerRef=child_expression), code="Thing.code"
                        )
                    },
                }
            ],
        }
    ]
    return case


def test_one_to_many_written_from_the_one_side_fails(tmp_path):
    for multiplicity in ("ManyToOne", "OneToOne"):
        assert_fails(one_to_many(multiplicity).run(tmp_path), "Owner.owns", "one-to-many")


def test_unconstrained_link_from_the_one_side_passes(tmp_path):
    assert one_to_many(None).run(tmp_path).failures == []


def test_link_mapping_mixing_datasets_fails(tmp_path):
    case = one_to_many(None, child_expression="Owner.ownerRef")
    assert_fails(case.run(tmp_path), "Owner", "one dataset", "Thing")


# --- derived_by paths -----------------------------------------------------------------------


def derived(text):
    case = Case()
    case.add("m", "String")
    case.relationship("Thing", "m")["derived_by"] = [text]
    return case


def test_derived_by_path_that_resolves_passes(tmp_path):
    case = derived("Thing.ownedBy.ownerRef == Thing.code AND Thing.n != 'Owner.x' AND 0.5 > 0")
    assert case.run(tmp_path).failures == []


def test_derived_by_path_that_does_not_resolve_fails(tmp_path):
    for text, step in (
        ("Thing.ghost", "'ghost'"),
        ("AVG[Thing.n WHERE Thing.ownedBy.ghost > 1]", "'ghost'"),
        ("Thing.n.ghost", "'ghost'"),
    ):
        assert_fails(derived(text).run(tmp_path), "Thing.m", "derived_by", step)


def test_concept_level_derived_by_is_checked(tmp_path):
    case = Case()
    case.concept("Thing")["derived_by"] = ["Owner.ghost"]
    assert_fails(case.run(tmp_path), "Thing", "derived_by", "'ghost'")


# --- the join table behind a many-to-many (ternary carries its property) --------------------


def ternary(count_expression="Thing.n"):
    case = Case()
    case.concept("Thing")["relationships"] += [
        rel("serves", "Owner", None),
        {**rel("countsAt", "Owner"), "roles": [{"concept": "Owner"}, {"concept": "String"}]},
    ]
    case.thing["link_mappings"][0]["children"].append(
        {
            "relationship": "serves",
            "object_mapping": {"referent_mappings": refs(ownerRef="Thing.ownerRef")},
            "children": [
                {"relationship": "countsAt", "object_mapping": {"expression": count_expression}}
            ],
        }
    )
    return case


def test_ternary_link_mapping_passes(tmp_path):
    assert ternary().run(tmp_path).failures == []


def test_ternary_carried_property_naming_a_missing_field_fails(tmp_path):
    assert_fails(ternary("Thing.missing").run(tmp_path), "Thing.countsAt", "'missing'")


def test_link_mapped_at_the_wrong_depth_fails(tmp_path):
    case = ternary()
    node = case.thing["link_mappings"][0]["children"][-1]["children"].pop()
    case.thing["link_mappings"][0]["children"].append(node)
    assert_fails(case.run(tmp_path), "Thing.countsAt", "depth")


def test_mapping_node_with_both_expression_and_referents_fails(tmp_path):
    case = Case()
    case.child("ownedBy")["object_mapping"]["expression"] = "Thing.ghost"
    assert_fails(case.run(tmp_path), "Thing.ownedBy", "both")


def test_object_mapping_naming_an_unknown_concept_fails(tmp_path):
    case = Case()
    case.child("n")["object_mapping"]["concept"] = "Ghost"
    assert_fails(case.run(tmp_path), "Thing.n", "unknown concept 'Ghost'")


# --- the real files -------------------------------------------------------------------------


def test_real_ontology_binds_cleanly_to_real_contracts_and_is_pinned(capsys):
    res = check_real()
    assert res.failures == []
    # these columns are optional in the positions contract and part of an identifier
    assert sorted(w.split(":")[0] for w in res.warnings) == [
        "Journey.journeyRef",
        "Journey.journeyStartsAt.atcoCode",
        "Journey.operatorRef",
        "Journey.originAimedDeparture",
        "Operator.operatorRef",
        "Vehicle.vehicleOperatedBy.operatorRef",
    ]
    assert "optional per the contract" in capsys.readouterr().out
    for name in REAL_FILES.values():
        path = CONTRACTS_DIR / name
        head = "\n".join(path.read_text().splitlines()[:10])
        assert "e53fda3c61ebe1bfb169e2c341529426fb348ee7" in head
        assert "c6ecd781c3ec43326432b00a938e5bfe24584877" in head


def test_real_ontology_holds_the_positions_batch():
    ontology = real("ontology.ossie.yaml")
    relationships = {
        c["concept"]: {r["name"] for r in c.get("relationships", [])} for c in ontology["ontology"]
    }
    assert {"AtcoCode", "Direction", "Operator", "Vehicle", "Journey"} <= relationships.keys()
    assert relationships["Operator"] == {"operatorRef"}
    assert relationships["Vehicle"] == {
        "vehicleOperatedBy", "vehicleWorking", "busId", "latitude", "longitude", "bearing",
        "recordedAt", "lineId", "journeyRef", "delaySeconds", "delaySource", "ragStatus",
        "predictedArrival", "remainingKm",
    }
    # the foreign keys are links now: no originRef or destinationRef. lineId stays as
    # the live spelling of the Line number, beside the journeyOnLine link.
    assert relationships["Journey"] == {
        "operatorRef", "journeyRef", "journeyStartsAt", "originAimedDeparture", "direction",
        "destinationAimedArrival", "lineId", "journeyOnLine", "journeyEndsAt", "isCircular",
    }


def test_real_ontology_holds_the_gtfs_batch():
    ontology = real("ontology.ossie.yaml")
    concepts = {c["concept"]: c for c in ontology["ontology"]}
    targets = {
        name: {r["name"]: r["roles"][0]["concept"] for r in concepts[name]["relationships"]}
        for name in ("Journey", "Line", "Stop", "LineStop")
    }
    assert targets["Line"]["lineId"] == "ServiceNumber"
    assert targets["Stop"] == {
        "atcoCode": "AtcoCode", "stopName": "String", "localityName": "String",
        "latitude": "Float", "longitude": "Float",
    }
    assert targets["LineStop"] == {
        "operatorRef": "OperatorRef", "lineStopOnLine": "Line", "direction": "Direction",
        "patternId": "Integer", "sequence": "Integer", "lineStopIsStop": "Stop",
        "scheduledSecondsFromOrigin": "Float",
    }
    assert concepts["LineStop"]["identify_by"] == [
        "operatorRef", "lineStopOnLine", "direction", "patternId", "sequence",
    ]
    links = ("journeyOnLine", "journeyStartsAt", "journeyEndsAt")
    assert [targets["Journey"][link] for link in links] == ["Line", "Stop", "Stop"]
    sidecar = real("ontology.sidecar.yaml")
    assert sidecar["functions"]["routeGeometry"]["implementation"] == "backend/app.py::route"
    assert sidecar["display_unread"]["LineStop.lineStopOnLine"]["orderBy"] == "sequence"


def test_real_ontology_holds_the_marts_batch():
    ontology = real("ontology.ossie.yaml")
    concepts = {c["concept"]: c for c in ontology["ontology"]}
    relationships = {
        name: {r["name"]: r for r in concepts[name]["relationships"]}
        for name in ("Line", "Locality", "TravelTimeModel", "PunctualityProfile")
    }
    targets = {
        name: {r: [role["concept"] for role in rels[r]["roles"]] for r in rels}
        for name, rels in relationships.items()
    }
    assert targets["Locality"] == {
        "localityNorm": ["LocalityNorm"], "localityName": ["String"], "latitude": ["Float"],
        "longitude": ["Float"], "stopCount": ["Integer"],
    }
    assert targets["TravelTimeModel"] == {
        "operatorRef": ["OperatorRef"], "lineId": ["ServiceNumber"],
        "travelTimeModelForLine": ["Line"], "direction": ["DirectionOrAll"],
        "dayType": ["DayTypeOrAll"], "hourBand": ["HourBandOrAll"], "slopeSecondsPerKm": ["Float"],
        "interceptSeconds": ["Float"], "rSquared": ["Float"], "observations": ["Integer"],
        "meanSpeedKmh": ["Float"],
    }
    assert targets["PunctualityProfile"] == {
        "operatorRef": ["OperatorRef"], "lineId": ["ServiceNumber"],
        "punctualityProfileForLine": ["Line"], "direction": ["Direction"], "dayType": ["DayType"],
        "hourBand": ["HourBand"],
        "medianDelaySeconds": ["DelaySecondsStat"], "p90DelaySeconds": ["DelaySecondsStat"],
        "journeyCount": ["Integer"],
    }
    # Keyed by the live pair, Operator too (#136): a '*' row is a model, but names no Line
    for name in ("TravelTimeModel", "PunctualityProfile"):
        assert concepts[name]["identify_by"] == [
            "operatorRef", "lineId", "direction", "dayType", "hourBand",
        ]
    datasets = {d["name"]: d for d in real("metrics.ossie.yaml")["datasets"]}
    assert datasets["PunctualityProfile"]["primary_key"] == [
        "operatorRef", "lineId", "direction", "dayType", "hourBand",
    ]
    # many-to-many, with the stop count carried by a ternary instead of a link entity
    serves = relationships["Line"]["lineServesLocality"]
    assert "multiplicity" not in serves
    assert targets["Line"]["lineServesLocality"] == ["Locality"]
    assert targets["Line"]["stopsInLocality"] == ["Locality", "StopCount"]
    assert relationships["Line"]["stopsInLocality"]["multiplicity"] == "ManyToOne"
    sidecar = real("ontology.sidecar.yaml")
    assert sidecar["row_grain"] == ["TravelTimeModel"]
    assert sidecar["functions"]["searchLocalities"]["implementation"] == "backend/app.py::search"
    assert sidecar["display_unread"]["PunctualityProfile"]["status"] == "proposed"
    assert sidecar["enums"]["HourBandOrAll"] == [
        "night", "am_peak", "inter", "pm_peak", "evening", "*",
    ]


def test_real_line_is_identified_by_operator_and_line_number():
    """A Line number alone names no Line: two operators' "2" are two Lines (#143)."""
    line = real_concepts()["Line"]
    assert line["identify_by"] == ["operatorRef", "lineId"]
    roles = {r["name"]: r["roles"][0]["concept"] for r in line["relationships"]}
    assert roles["operatorRef"] == "OperatorRef" and roles["lineId"] == "ServiceNumber"
    datasets = {d["name"]: d for d in real("metrics.ossie.yaml")["datasets"]}
    # one row per Line, so the key is unique in its table
    assert datasets["Line"]["source"] == "gtfs.gtfs_lines"
    assert datasets["Line"]["primary_key"] == ["operatorRef", "lineId"]
    assert datasets["LineLocality"]["primary_key"] == ["operatorRef", "lineId", "localityNorm"]


def test_real_links_to_a_line_resolve_live_spellings_through_line_spelling():
    """Live spelling crosses to timetable spelling through LineSpelling; the rest join directly."""
    joins = {
        r["name"]: (r["from"], r["from_columns"], r["to"], r["to_columns"])
        for r in real("metrics.ossie.yaml")["relationships"]
    }
    live = ["operatorRef", "lineId"]
    spelling = ["liveOperator", "liveLine"]
    assert {name: joins[name] for name in LINKS_TO_A_LINE} == {
        "journeyOnLine": ("Journey", live, "LineSpelling", spelling),
        "lineHasTravelTimeModel": ("TravelTimeModel", live, "LineSpelling", spelling),
        "lineHasPunctualityProfile": ("PunctualityProfile", live, "LineSpelling", spelling),
        "lineSpellingIsLine": ("LineSpelling", live, "Line", live),
        "lineCallsAt": ("LineStop", live, "Line", live),
        "lineLocalityIsLine": ("LineLocality", live, "Line", live),
    }
    datasets = {d["name"]: d for d in real("metrics.ossie.yaml")["datasets"]}
    lookup = datasets["LineSpelling"]
    assert lookup["source"] == "gtfs.gtfs_line_resolved"
    assert lookup["primary_key"] == spelling
    assert sorted(f["name"] for f in lookup["fields"]) == sorted(spelling + live)


def test_real_line_spelling_says_why_it_exists():
    """Without the resolver Nottingham drops out, so its descriptions say so before anyone
    "simplifies" it away."""
    lookup = next(d for d in real("metrics.ossie.yaml")["datasets"] if d["name"] == "LineSpelling")
    text = " ".join(lookup["description"].split())
    assert "many-to-one lookup" in text and "not a join table" in text
    joins = {r["name"]: r for r in real("metrics.ossie.yaml")["relationships"]}
    links = {
        f"{name}.{r['name']}": r
        for name, concept in real_concepts().items()
        for r in concept.get("relationships", [])
    }
    crossing = (
        "Journey.journeyOnLine",
        "TravelTimeModel.travelTimeModelForLine",
        "PunctualityProfile.punctualityProfileForLine",
    )
    for node in [lookup, *(joins[n] for n in CROSSING_LINKS), *(links[n] for n in crossing)]:
        text = " ".join(node["description"].split())
        assert "ADR-0016" in text and "NCTR" in text, text


def test_real_line_and_service_number_read_as_the_glossary_does():
    concepts = real_concepts()
    for name in ("Line", "ServiceNumber"):
        text = " ".join(concepts[name]["description"].split())
        assert "Operator plus Line number" in text, text


def test_real_crossing_links_derive_their_line_through_line_spelling():
    """The live pair is a value; Line identity is derived through LineSpelling (ADR-0016)."""
    concepts = real_concepts()
    spelling = concepts["LineSpelling"]
    assert spelling["identify_by"] == ["liveOperator", "liveLine"]
    roles = {r["name"]: r["roles"][0]["concept"] for r in spelling["relationships"]}
    assert roles == {
        "liveOperator": "OperatorRef", "liveLine": "ServiceNumber", "spellingOfLine": "Line",
    }
    hop = (
        "LineSpelling.spellingOfLine.operatorRef == Line.operatorRef AND "
        "LineSpelling.spellingOfLine.lineId == Line.lineId"
    )
    for name, link in (
        ("Journey", "journeyOnLine"),
        ("TravelTimeModel", "travelTimeModelForLine"),
        ("PunctualityProfile", "punctualityProfileForLine"),
    ):
        relation = next(r for r in concepts[name]["relationships"] if r["name"] == link)
        assert relation["derived_by"] == [
            f"{name}.operatorRef == LineSpelling.liveOperator AND "
            f"{name}.lineId == LineSpelling.liveLine AND {hop}"
        ]


def _objects(concepts, concept, node):
    """(concept, node) for the object a mapping node forms and each object it refers to."""
    yield concept, node
    for referent in node.get("referent_mappings", []):
        relation = next(
            r for r in concepts[concept]["relationships"] if r["name"] == referent["relationship"]
        )
        yield from _objects(concepts, relation["roles"][0]["concept"], referent)


def test_real_line_objects_come_from_the_timetable_alone():
    """A live pair forms no Line, so a '*' travel-time model row yields no Line link."""
    concepts = real_concepts()
    sources = {d["name"]: d["source"] for d in real("metrics.ossie.yaml")["datasets"]}
    found = set()

    def child(owner, node, depth):
        roles = next(
            r for r in concepts[owner]["relationships"] if r["name"] == node["relationship"]
        )["roles"]
        visit(roles[depth]["concept"], node["object_mapping"])
        for grandchild in node.get("children", []):
            child(owner, grandchild, depth + 1)

    def visit(concept, node):
        for name, part in _objects(concepts, concept, node):
            if name == "Line":
                found.update(e.split(".")[0] for e in _expressions(part))

    for entry in real("mapping.ossie.yaml")["concept_mappings"]:
        concept = entry["concept"]
        for node in entry["object_mappings"]:
            visit(concept, node)
        for link in entry.get("link_mappings", []):
            visit(concept, link["object_mapping"])
            for node in link.get("children", []):
                child(concept, node, 0)
    assert found == {"Line", "LineLocality", "LineStop", "LineSpelling"}
    assert {sources[name].split(".")[0] for name in found} == {"gtfs"}


CROSSING_LINKS = ("journeyOnLine", "lineHasTravelTimeModel", "lineHasPunctualityProfile")
LINKS_TO_A_LINE = (*CROSSING_LINKS, "lineSpellingIsLine", "lineCallsAt", "lineLocalityIsLine")


def test_real_line_calls_at_declared_from_the_one_side_fails(tmp_path):
    """lineCallsAt on the one side (Line to LineStop) is one-to-many, never ManyToOne."""
    line_stop = refs(
        operatorRef="LineStop.operatorRef",
        lineStopOnLine=refs(operatorRef="LineStop.operatorRef", lineId="LineStop.lineId"),
        direction="LineStop.direction",
        patternId="LineStop.patternId",
        sequence="LineStop.sequence",
    )

    def declare(onto):
        line = next(c for c in onto["ontology"] if c["concept"] == "Line")
        line["relationships"].append(rel("lineCallsAt", "LineStop"))

    def map_it(mapping):
        line = next(c for c in mapping["concept_mappings"] if c["concept"] == "Line")
        child = {
            "relationship": "lineCallsAt",
            "object_mapping": {"referent_mappings": line_stop},
        }
        subject = {
            "referent_mappings": refs(operatorRef="LineStop.operatorRef", lineId="LineStop.lineId")
        }
        line["link_mappings"].append({"object_mapping": subject, "children": [child]})

    res = check_real(tmp_path, ontology=declare, mapping=map_it)
    assert len(res.failures) == 2, res.failures
    assert_fails(res, "Line", "link subject", "gtfs_route_stops")
    assert_fails(res, "Line.lineCallsAt", "wrong side", "LineStop")


def test_unknown_concept_type_fails(tmp_path):
    """A typo here would otherwise switch the completeness check off for the concept."""
    case = Case()
    case.concept("Owner")["type"] = "Entity"
    assert_fails(case.run(tmp_path), "Owner", "'Entity'")


# --- level-1 relationships, empty bindings and roles ----------------------------------------


def test_binary_relationship_named_at_level_one_binds_nothing_and_fails(tmp_path):
    case = Case()
    link = case.thing["link_mappings"][0]
    case.thing["link_mappings"] = [
        {"relationship": name, "object_mapping": link["object_mapping"]}
        for name in ("ownedBy", "code", "n")
    ]
    res = case.run(tmp_path)
    assert_fails(res, "Thing.n", "unary")
    assert_fails(res, "Thing.n", "not mapped")


def test_unary_relationship_mapped_at_level_one_passes(tmp_path):
    case = Case()
    unary = {"name": "isOld", "description": "Old.", "verbalizes": ["old"]}
    case.concept("Thing")["relationships"].append(unary)
    case.thing["link_mappings"].append(
        {
            "relationship": "isOld",
            "object_mapping": case.thing["link_mappings"][0]["object_mapping"],
        }
    )
    assert case.run(tmp_path).failures == []


def test_empty_referent_mappings_fail(tmp_path):
    case = Case()
    case.child("n")["object_mapping"] = {"referent_mappings": []}
    assert_fails(case.run(tmp_path), "Thing", "referent_mappings", "non-empty")


def test_referent_mappings_on_a_non_entity_fail(tmp_path):
    case = Case()
    case.child("n")["object_mapping"] = {"referent_mappings": refs(x="Thing.n")}
    assert_fails(case.run(tmp_path), "Thing.n", "not an entity")


def test_ternary_under_a_parent_of_another_role_fails(tmp_path):
    case = ternary()
    children = case.thing["link_mappings"][0]["children"]
    nested = children[-1].pop("children")
    case.child("n")["children"] = nested
    assert_fails(case.run(tmp_path), "Thing.countsAt", "parent")


def test_object_mapping_spanning_two_datasets_fails(tmp_path):
    case = Case()
    case.thing["object_mappings"][0] = {
        "referent_mappings": refs(ownedBy=refs(ownerRef="Owner.ownerRef"), code="Thing.code")
    }
    assert_fails(case.run(tmp_path), "Thing", "one dataset", "Owner")


# --- shape: lists, versions and malformed input never crash ---------------------------------


@pytest.mark.parametrize("key", ["derived_by", "requires", "extends", "identify_by", "verbalizes"])
@pytest.mark.parametrize("value", ["Thing.n", [], [5], None])
def test_string_lists_must_be_non_empty_lists_of_strings(tmp_path, key, value):
    case = Case()
    where = {
        "derived_by": lambda: case.relationship("Thing", "n"),
        "verbalizes": lambda: case.relationship("Thing", "n"),
        "requires": lambda: case.concept("Code"),
        "extends": lambda: case.concept("Code"),
        "identify_by": lambda: case.concept("Thing"),
    }[key]()
    where[key] = value
    assert_fails(case.run(tmp_path), "shape", key)


def test_empty_ontology_and_other_versions_fail(tmp_path):
    case = Case()
    case.onto["ontology"] = []
    case.mapping["concept_mappings"] = []
    assert_fails(case.run(tmp_path), "ontology", "non-empty")
    for doc in ("onto", "mapping"):
        case = Case()
        getattr(case, doc)["version"] = "9.9"
        assert_fails(case.run(tmp_path), "'9.9'", "0.3.0.dev0")


@pytest.mark.parametrize("stem", ["o", "mapping", "model", "sidecar"])
@pytest.mark.parametrize("text", ["", "- a\n", "a: [b", "just text"])
def test_unreadable_or_non_mapping_files_fail(tmp_path, stem, text):
    assert Case().run(tmp_path, raw={stem: text}).failures


def test_missing_file_fails(tmp_path):
    res = validate.Result()
    gone = tmp_path / "gone.yaml"
    ontology_check.check(gone, gone, gone, gone, {}, res)
    assert_fails(res, "gone.yaml", "load")


def _set(node, key, value):
    node[key] = value


MALFORMED = {
    "null ontology": lambda c: _set(c.onto, "ontology", None),
    "concept is a string": lambda c: c.onto["ontology"].append("x"),
    "null relationships": lambda c: _set(c.concept("Thing"), "relationships", None),
    "role is a string": lambda c: _set(c.relationship("Thing", "n"), "roles", ["String"]),
    "role without concept": lambda c: _set(c.relationship("Thing", "n"), "roles", [{}]),
    "list multiplicity": lambda c: _set(c.relationship("Thing", "n"), "multiplicity", ["x"]),
    "list concept name": lambda c: _set(c.concept("Code"), "concept", ["x"]),
    "null concept_mappings": lambda c: _set(c.mapping, "concept_mappings", None),
    "no concept_mappings": lambda c: c.mapping.pop("concept_mappings"),
    "reference is a string": lambda c: _set(c.mapping, "ontology_ref", "x"),
    "numeric iri": lambda c: _set(c.mapping["ontology_ref"], "iri", 5),
    "null object_mappings": lambda c: _set(c.thing, "object_mappings", None),
    "null object_mapping": lambda c: _set(c.child("n"), "object_mapping", None),
    "referent without relationship": lambda c: c.thing["object_mappings"][0]["referent_mappings"][
        1
    ].pop("relationship"),
    "no datasets": lambda c: c.model.pop("datasets"),
    "dataset without source": lambda c: c.model["datasets"][1].pop("source"),
    "field without expression": lambda c: c.model["datasets"][1]["fields"][0].pop("expression"),
    "expression without sql": lambda c: _set(
        c.model["datasets"][1]["fields"][0], "expression", {}
    ),
    "metric without expression": lambda c: c.model["metrics"][0].pop("expression"),
    "model relationship without from": lambda c: _set(
        c.model, "relationships", [{"name": "r", "to": "Thing"}]
    ),
    "identify_by self-cycle": lambda c: _set(
        c.relationship("Owner", "ownerRef"), "roles", [{"concept": "Owner"}]
    ),
    "identify_by two-step cycle": lambda c: _set(
        c.relationship("Owner", "ownerRef"), "roles", [{"concept": "Thing"}]
    ),
    "null sidecar functions": lambda c: setattr(c, "sidecar", {"functions": None}),
    "null sidecar function": lambda c: setattr(c, "sidecar", {"functions": {"f": None}}),
    "null computes": lambda c: setattr(
        c, "sidecar", {"functions": {"f": function(computes=None)}}
    ),
    "scalar computes": lambda c: setattr(
        c, "sidecar", {"functions": {"f": function(computes="a.b")}}
    ),
    "function without implementation": lambda c: setattr(c, "sidecar", {"functions": {"f": {}}}),
    "sidecar binding": lambda c: setattr(c, "sidecar", {"bindings": {}}),
    "sidecar nullability": lambda c: setattr(
        c, "sidecar", {"display_unread": {"Thing.n": {"nullable": True}}}
    ),
    "function inputs": lambda c: setattr(c, "sidecar", {"functions": {"f": function(inputs=[])}}),
    "scalar enum": lambda c: setattr(c, "sidecar", {"enums": {"Code": "a"}}),
    "non-string display key": lambda c: setattr(c, "sidecar", {"display_unread": {5: {}}}),
    "non-string row_grain": lambda c: setattr(c, "sidecar", {"row_grain": [["Thing"]]}),
    "extends cycle beside a built-in": lambda c: (
        _set(c.concept("Code"), "extends", ["OwnerRef", "String"]),
        _set(c.concept("OwnerRef"), "extends", ["Code"]),
    ),
    "extends unknown beside a built-in": lambda c: _set(
        c.concept("Code"), "extends", ["Nope", "String"]
    ),
}


@pytest.mark.parametrize("name", MALFORMED)
def test_malformed_input_fails_without_a_traceback(tmp_path, name):
    case = Case()
    MALFORMED[name](case)
    assert case.run(tmp_path).failures


# --- sidecar: function pointers -------------------------------------------------------------


def pointing(tmp_path, implementation, source="async def serve():\n    pass\n"):
    """Check a sidecar function against a repo root holding only pkg/mod.py."""
    (tmp_path / "pkg").mkdir(exist_ok=True)
    (tmp_path / "pkg" / "mod.py").write_text(source)
    case = Case()
    case.sidecar = {"functions": {"f": function(implementation)}}
    return case.run(tmp_path, repo=tmp_path)


@pytest.mark.parametrize(
    "source",
    ["def serve():\n    pass\n", "async def serve():\n    pass\n", "class serve:\n    x = 1\n"],
)
def test_function_pointer_to_a_top_level_symbol_under_the_repo_root_passes(tmp_path, source):
    assert pointing(tmp_path, "pkg/mod.py::serve", source).failures == []


@pytest.mark.parametrize(
    "implementation, needle",
    [
        ("pkg/nope.py::serve", "'pkg/nope.py'"),
        ("backend/app.py::predict", "'backend/app.py'"),  # real, but not under this root
        ("pkg/mod.py::nope", "'nope'"),
        ("pkg/mod.py::serv", "'serv'"),
        ("pkg/mod.py::inner", "'inner'"),  # not top level
        ("pkg/mod.py", "path::symbol"),
        ("pkg/mod.py::", "path::symbol"),
        ("../outside.py::serve", "'../outside.py'"),
    ],
)
def test_function_pointer_that_does_not_resolve_fails(tmp_path, implementation, needle):
    (tmp_path.parent / "outside.py").write_text("def serve():\n    pass\n")
    source = "def serve():\n    def inner():\n        pass\n"
    assert_fails(pointing(tmp_path, implementation, source), "f", "implementation", needle)


@pytest.mark.parametrize("computed", ["Thing.ghost", "Ghost.n", "Thing", "Thing.n.x"])
def test_computes_naming_no_relationship_fails(tmp_path, computed):
    case = Case()
    case.sidecar = {"functions": {"f": function(computes=[computed])}}
    assert_fails(case.run(tmp_path), "f", "computes", repr(computed))


# --- sidecar: enum lists agree with the IN constraints, both directions ----------------------


def listed(enums, requires="Code IN ('a', 'b')"):
    case = Case()
    if requires:
        case.concept("Code")["requires"] = [requires]
    case.sidecar = {"enums": enums}
    return case


def test_enum_list_agreeing_with_the_constraint_passes(tmp_path):
    assert listed({"Code": ["b", "a"]}).run(tmp_path).failures == []


def test_enum_list_with_a_value_the_constraint_forbids_fails(tmp_path):
    assert_fails(listed({"Code": ["a", "b", "z"]}).run(tmp_path), "Code", "enums", "'z'")


def test_constraint_with_a_value_the_enum_list_lacks_fails(tmp_path):
    assert_fails(listed({"Code": ["a"]}).run(tmp_path), "Code", "enums", "'b'")


def test_in_value_type_without_an_enum_list_fails(tmp_path):
    assert_fails(listed({}).run(tmp_path), "Code", "enums", "no list")


@pytest.mark.parametrize("name", ["Code", "Ghost", "Thing"])
def test_enum_list_without_an_in_constraint_fails(tmp_path, name):
    case = listed({name: ["a"]}, requires=None)
    assert_fails(case.run(tmp_path), name, "enums", "no value type with an IN")


# --- sidecar: parked display metadata names only real things --------------------------------


def displayed(entries):
    case = Case()
    case.sidecar = {"display_unread": entries}
    return case


def test_display_entries_naming_real_things_pass(tmp_path):
    entries = {
        "Thing": {"displayName": "Thing", "titleProperty": "code", "icon": "bus"},
        "Thing.ownedBy": {"displayName": "owned by", "orderBy": "n"},
        "Code": {"renderHints": {"colorMap": {"a": "red"}}},
    }
    assert displayed(entries).run(tmp_path).failures == []


@pytest.mark.parametrize("name", ["Ghost", "Thing.ghost", "Ghost.n", "Thing.n.x"])
def test_display_entry_naming_a_missing_thing_fails(tmp_path, name):
    res = displayed({name: {"displayName": "x"}}).run(tmp_path)
    assert_fails(res, name, "display_unread")


@pytest.mark.parametrize("key", ["titleProperty", "orderBy"])
@pytest.mark.parametrize("on", ["Thing", "Thing.ownedBy", "Code"])
def test_display_property_pointer_must_name_a_relationship_of_the_concept(tmp_path, key, on):
    res = displayed({on: {key: "ownerRef"}}).run(tmp_path)  # Owner's, not Thing's or Code's
    assert_fails(res, on, key, "'ownerRef'")


# --- residual false passes ------------------------------------------------------------------


@pytest.mark.parametrize(
    "node, wrong",
    [
        (lambda c: c.thing["object_mappings"][0], "Owner"),
        (lambda c: c.thing["link_mappings"][0]["object_mapping"], "Owner"),
        (lambda c: c.child("ownedBy")["object_mapping"], "Thing"),
        (lambda c: c.child("n")["object_mapping"], "Code"),
    ],
)
def test_object_mapping_naming_a_declared_but_wrong_concept_fails(tmp_path, node, wrong):
    case = Case()
    node(case)["concept"] = wrong
    assert_fails(case.run(tmp_path), "mapping step", f"concept {wrong!r}")


def test_object_mapping_naming_the_right_concept_passes(tmp_path):
    case = Case()
    case.thing["object_mappings"][0]["concept"] = "Thing"
    case.child("ownedBy")["object_mapping"] = {"concept": "Owner", "expression": "Thing.ownerRef"}
    case.child("n")["object_mapping"]["concept"] = "String"
    assert case.run(tmp_path).failures == []


@pytest.mark.parametrize("extends", [["String", "Integer"], ["OwnerRef", "Integer"]])
def test_value_type_extending_two_different_built_ins_fails(tmp_path, extends):
    case = Case()
    case.concept("Code")["extends"] = extends
    assert_fails(case.run(tmp_path), "Code", "built-in", "Integer", "String")


def test_value_type_reaching_one_built_in_twice_passes(tmp_path):
    case = Case()
    case.concept("Code")["extends"] = ["OwnerRef", "String"]
    assert case.run(tmp_path).failures == []


# --- the real sidecar -----------------------------------------------------------------------


def test_real_sidecar_points_both_estimators_at_the_shared_predict_function():
    sidecar = real("ontology.sidecar.yaml")
    for name in ("rateVehicle", "predictArrival"):
        assert sidecar["functions"][name]["implementation"] == "backend/app.py::predict"
    assert "Vehicle" not in sidecar.get("row_grain", [])  # a derived view, many pings each
    assert "no reader yet" in SIDECAR.read_text()
    assert "TravelTimeModel" in sidecar["functions"]["predictArrival"]["description"]
    assert [f["displayName"] for f in sidecar["functions"].values()] == [
        "Rate a vehicle's punctuality",
        "Predict arrival time",
        "Route geometry",
        "Search places",
    ]


def test_real_computed_relationships_say_when_they_are_null():
    onto = real("ontology.ossie.yaml")
    vehicle = next(c for c in onto["ontology"] if c["concept"] == "Vehicle")
    said = {r["name"]: r["description"] for r in vehicle["relationships"]}
    for name in ("delaySeconds", "delaySource", "predictedArrival", "remainingKm"):
        assert "Null when" in said[name], name
    assert "Never null" in said["ragStatus"] and "'unknown'" in said["ragStatus"]


# --- duplicates are never silently merged ---------------------------------------------------


@pytest.mark.parametrize("stem", ["o", "mapping", "model", "sidecar"])
def test_duplicate_yaml_key_fails_in_every_file(tmp_path, stem):
    case = Case()
    docs = {"o": case.onto, "mapping": case.mapping, "model": case.model, "sidecar": {}}
    text = yaml.safe_dump(docs[stem]) if docs[stem] else ""
    raw = {stem: text + "description: a\ndescription: b\n"}
    assert_fails(case.run(tmp_path, raw=raw), f"{stem}.yaml", "duplicate key 'description'")


def test_duplicate_enum_list_item_fails(tmp_path):
    res = listed({"Code": ["a", "b", "a"]}).run(tmp_path)
    assert_fails(res, "Code", "enums", "more than once", "'a'")


# --- computes is only for what nothing else supplies ----------------------------------------


@pytest.mark.parametrize(
    "computed, why",
    [("Thing.n", "mapped"), ("Thing.code", "identif"), ("Owner.ownerRef", "identif")],
)
def test_computes_naming_a_mapped_or_identifier_relationship_fails(tmp_path, computed, why):
    case = Case()
    case.sidecar = {"functions": {"f": function(computes=[computed])}}
    assert_fails(case.run(tmp_path), "f", "computes", repr(computed), why)


# --- hostile input fails, never tracebacks --------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "display_unread: {Thing: {renderHints: 2020-13-45}}\n",
        "display_unread: {Thing: {renderHints: " + "[" * 3000 + "]" * 3000 + "}}\n",
        "? [a]\n: b\n",
    ],
    ids=["bad date", "deep nesting", "unhashable key"],
)
def test_unloadable_sidecar_fails(tmp_path, text):
    assert_fails(Case().run(tmp_path, raw={"sidecar": text}), "sidecar.yaml", "load")


@pytest.mark.parametrize(
    "implementation", ["a\x00b.py::serve", "x" * 5000 + ".py::serve"], ids=["NUL", "too long"]
)
def test_pointer_the_filesystem_rejects_fails(tmp_path, implementation):
    assert_fails(pointing(tmp_path, implementation), "f", "implementation")


# --- a symbol is what Python would define, not text that looks like it -----------------------


@pytest.mark.parametrize(
    "source", ['X = """\ndef serve():\n"""\n', "def serve(:\n", "\x00", "if X:\n    pass\n"]
)
def test_symbol_python_would_not_define_fails(tmp_path, source):
    assert_fails(pointing(tmp_path, "pkg/mod.py::serve", source), "f", "implementation")


def test_pointer_to_a_non_python_file_fails(tmp_path):
    (tmp_path / "notes.md").write_text("def serve():\n    pass\n")
    assert_fails(pointing(tmp_path, "notes.md::serve"), "f", "implementation", "Python")


# --- function display names are parked too --------------------------------------------------


def test_function_may_carry_a_display_name(tmp_path):
    case = Case()
    case.sidecar = {"functions": {"f": function(displayName="Do the thing")}}
    assert case.run(tmp_path).failures == []


# --- guards ---------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["ontology_ref", "semantic_model_ref"])
def test_reference_iri_and_name_must_match_the_file_given(tmp_path, key):
    for part, value in (("iri", "./elsewhere.yaml"), ("name", "other")):
        case = Case()
        case.mapping[key][part] = value
        assert_fails(case.run(tmp_path), key, repr(value))
    case = Case()
    del case.mapping[key]["iri"]
    assert_fails(case.run(tmp_path), key, "iri")


def test_entity_without_identify_by_fails(tmp_path):
    case = Case()
    del case.concept("Owner")["identify_by"]
    assert_fails(case.run(tmp_path), "Owner", "no identify_by")


def test_model_relationship_naming_an_unknown_dataset_fails(tmp_path):
    case = Case()
    case.model["relationships"] = [
        {"name": "r", "from": "Ghost", "to": "Owner", "from_columns": ["a"], "to_columns": ["a"]}
    ]
    assert_fails(case.run(tmp_path), "r", "unknown dataset 'Ghost'")


def test_unknown_referent_relationship_fails(tmp_path):
    case = Case()
    case.child("ownedBy")["object_mapping"] = {"referent_mappings": refs(ghost="Thing.n")}
    assert_fails(case.run(tmp_path), "Thing.ownedBy.ghost", "unknown relationship")


def test_one_expression_cannot_cover_a_composite_identifier(tmp_path):
    case = Case()
    case.thing["object_mappings"][0] = {"expression": "Thing.code"}
    assert_fails(case.run(tmp_path), "Thing", "one expression")


def test_duplicate_dataset_and_field_fail(tmp_path):
    case = Case()
    case.model["datasets"].append(dataset("Thing", code="code"))
    assert_fails(case.run(tmp_path), "Thing", "twice")
    case = Case()
    fields = case.model["datasets"][1]["fields"]
    fields.append(dict(fields[0]))
    assert_fails(case.run(tmp_path), "Thing.ownerRef", "twice")


def test_unmapped_field_with_a_bad_column_or_source_still_fails(tmp_path):
    case = Case()
    case.model["datasets"][1]["fields"].append({"name": "x", "expression": {"sql": "ghost"}})
    assert_fails(case.run(tmp_path), "Thing.x", "'ghost'")
    case = Case()
    case.model["datasets"].append({**dataset("Spare", x="n"), "source": "c.nope"})
    assert_fails(case.run(tmp_path), "Spare", "'nope'")


# --- casts to multi-word types, narrowed enums ----------------------------------------------


@pytest.mark.parametrize(
    "base, to",
    [
        ("Float", "DOUBLE PRECISION"),
        ("DateTime", "TIMESTAMP WITH TIME ZONE"),
        ("DateTime", "TIMESTAMP(3) WITH TIME ZONE"),
        ("Float", "DECIMAL(10, 2)"),
    ],
)
def test_cast_to_multi_word_types_is_accepted(tmp_path, base, to):
    assert typed(base, "string", f"CAST(Thing.n AS {to})").run(tmp_path).failures == []


def test_narrowed_enum_is_compared_as_the_intersection_along_the_chain(tmp_path):
    case = constrained("Code IN ('a', 'b')", enum=enum("a"))
    case.value_type("Narrow", "Code", "Narrow IN ('a')")
    case.sidecar["enums"]["Narrow"] = ["a"]
    case.relationship("Thing", "code")["roles"] = [{"concept": "Narrow"}]
    assert case.run(tmp_path).failures == []


# --- link subjects, casts, unknown heads, descriptions ---------------------------------------


def test_link_subject_reading_other_columns_than_the_object_mapping_fails(tmp_path):
    case = Case()
    case.thing["link_mappings"][0]["object_mapping"] = {
        "referent_mappings": refs(ownedBy=refs(ownerRef="Thing.ownerRef"), code="Thing.n")
    }
    assert_fails(case.run(tmp_path), "Thing", "link subject", "c.tbl.n")


def test_link_subject_with_swapped_identifier_columns_fails(tmp_path):
    case = Case()
    case.thing["link_mappings"][0]["object_mapping"] = {
        "referent_mappings": refs(ownedBy=refs(ownerRef="Thing.code"), code="Thing.ownerRef")
    }
    assert_fails(case.run(tmp_path), "Thing", "link subject")


def test_link_subject_reading_the_same_columns_through_another_dataset_passes(tmp_path):
    """A join table counts as used through its link mapping alone."""
    case = Case()
    case.model["datasets"].append(dataset("Join", ownerRef="owner", code="code", n="n"))
    link = case.thing["link_mappings"][0]
    joined = yaml.safe_load(yaml.safe_dump(link).replace("Thing.", "Join."))
    case.thing["link_mappings"].append(joined)
    assert case.run(tmp_path).failures == []


@pytest.mark.parametrize(
    "base, to",
    [
        ("Float", "BANANA"),
        ("Float", "VARCHAR"),
        ("Float", "DOUBLE BANANA"),
        ("Integer", "DOUBLE"),
        ("String", "BIGINT"),
        ("Boolean", "TEXT"),
        ("Date", "BOOLEAN"),
        ("Any", "BANANA"),
    ],
)
def test_cast_to_an_unknown_or_ill_fitting_type_fails(tmp_path, base, to):
    res = typed(base, "string", f"CAST(Thing.n AS {to})").run(tmp_path)
    assert_fails(res, "Thing.n", "cast", to)


@pytest.mark.parametrize(
    "base, to",
    [
        ("Float", "double"),
        ("Float", "FLOAT"),
        ("Integer", "INTEGER"),
        ("Integer", "BIGINT"),
        ("String", "VARCHAR(10)"),
        ("String", "TEXT"),
        ("Boolean", "BOOLEAN"),
        ("Date", "DATE"),
        ("DateTime", "TIMESTAMP WITH TIME ZONE"),
    ],
)
def test_cast_to_a_fitting_type_passes(tmp_path, base, to):
    assert typed(base, "string", f"CAST(Thing.n AS {to})").run(tmp_path).failures == []


def test_derived_by_path_with_an_unknown_head_fails(tmp_path):
    for text in ("Thign.code == 1", "Thing.code == Ownr.ownerRef"):
        assert_fails(derived(text).run(tmp_path), "Thing.m", "derived_by", "no concept")


@pytest.mark.parametrize("blank", [None, "", "  "])
def test_entity_and_relationship_need_a_description(tmp_path, blank):
    case = Case()
    for node in (case.concept("Thing"), case.relationship("Thing", "n")):
        node["description"] = blank
        if blank is None:
            del node["description"]
    res = case.run(tmp_path)
    assert_fails(res, "Thing:", "description")
    assert_fails(res, "Thing.n", "description")


# --- the real files, pinned -----------------------------------------------------------------


def real_concepts():
    return {c["concept"]: c for c in real("ontology.ossie.yaml")["ontology"]}


def test_real_vehicle_is_a_derived_view_not_row_grain():
    """bus_positions rows are pings, many per vehicle: Vehicle must not claim them as its key."""
    assert "Vehicle" not in real("ontology.sidecar.yaml")["row_grain"]


def test_real_vehicle_working_matches_operator_and_line_and_says_it_is_ambiguous():
    concepts = real_concepts()
    working = next(
        r for r in concepts["Vehicle"]["relationships"] if r["name"] == "vehicleWorking"
    )
    assert working["derived_by"] == [
        "Vehicle.journeyRef == Journey.journeyRef AND "
        "Vehicle.vehicleOperatedBy.operatorRef == Journey.operatorRef AND "
        "Vehicle.lineId == Journey.lineId"
    ]
    for text in (
        working["description"],
        concepts["Journey"]["description"],
        real("ontology.ossie.yaml")["ai_context"]["instructions"],
    ):
        text = " ".join(text.split())
        for needle in ("not unique even with the operator", "line", "origin", "aimed departure"):
            assert needle in text, (needle, text)


def test_real_descriptions_use_only_names_that_exist():
    vehicle = " ".join(real_concepts()["Vehicle"]["description"].split())
    assert "(vehicleOperatedBy, busId)" in vehicle
    assert "no operator (data before 2026-09-12) forms no Vehicle object" in vehicle
    assert "operatorRef" not in vehicle and "own stream" not in vehicle
    geometry = real("ontology.sidecar.yaml")["functions"]["routeGeometry"]["description"]
    assert "LineStop.lineStopOnLine" in geometry and "lineCallsAt" not in geometry


def test_real_reversed_links_read_from_their_declaring_side():
    display = real("ontology.sidecar.yaml")["display_unread"]
    assert display["TravelTimeModel.travelTimeModelForLine"]["displayName"] == "models"
    assert display["PunctualityProfile.punctualityProfileForLine"]["displayName"] == "profiles"


def _expressions(node):
    """Every expression of an object or referent mapping node, however deeply nested."""
    if "expression" in node:
        yield node["expression"]
    for referent in node.get("referent_mappings", []):
        yield from _expressions(referent)


def test_real_mapping_binds_each_relationship_to_exactly_these_expressions():
    found = {}

    def bind(concept, name, node):
        found.setdefault(f"{concept}.{name}", set()).update(_expressions(node))

    def walk(concept, node):
        bind(concept, node["relationship"], node["object_mapping"])
        for child in node.get("children", []):
            walk(concept, child)

    for entry in real("mapping.ossie.yaml")["concept_mappings"]:
        concept, links = entry["concept"], entry.get("link_mappings", [])
        for subject in entry["object_mappings"] + [link["object_mapping"] for link in links]:
            for referent in subject["referent_mappings"]:
                bind(concept, referent["relationship"], referent)
        for link in links:
            for child in link.get("children", []):
                walk(concept, child)
    assert {ref: " | ".join(sorted(e)) for ref, e in found.items()} == {
        f"{concept}.{name}": expression
        for concept, table in EXPRESSIONS.items()
        for name, expression in table.items()
    }


def test_real_multiplicities():
    assert {
        f"{name}.{r['name']}": r.get("multiplicity")
        for name, concept in real_concepts().items()
        for r in concept.get("relationships", [])
    } == {
        f"{concept}.{name}": multiplicity
        for multiplicity, concepts in MULTIPLICITIES.items()
        for concept, names in concepts.items()
        for name in names.split()
    }


# {concept: {relationship: the expressions the mapping binds it to}}
EXPRESSIONS = {
    "Operator": {
        "operatorRef": "Operator.operatorRef",
    },
    "Vehicle": {
        "busId": "Vehicle.busId",
        "latitude": "Vehicle.latitude",
        "longitude": "Vehicle.longitude",
        "bearing": "Vehicle.bearing",
        "recordedAt": "Vehicle.recordedAt",
        "lineId": "Vehicle.lineId",
        "journeyRef": "Vehicle.journeyRef",
        "vehicleOperatedBy": "Vehicle.operatorRef",
    },
    "Journey": {
        "operatorRef": "Journey.operatorRef",
        "journeyRef": "Journey.journeyRef",
        "originAimedDeparture": "Journey.originAimedDeparture",
        "direction": "Journey.direction",
        "destinationAimedArrival": "Journey.destinationAimedArrival",
        "journeyStartsAt": "Journey.originRef",
        "lineId": "Journey.lineId",
        "journeyEndsAt": "Journey.destinationRef",
    },
    "Line": {
        "operatorRef": "Line.operatorRef | LineLocality.operatorRef",
        "lineId": "Line.lineId | LineLocality.lineId",
        "lineServesLocality": "LineLocality.localityNorm",
        "stopsInLocality": "LineLocality.stopCount",
    },
    "Stop": {
        "atcoCode": "Stop.atcoCode",
        "stopName": "Stop.stopName",
        "localityName": "Stop.localityName",
        "latitude": "CAST(Stop.latitude AS DOUBLE)",
        "longitude": "CAST(Stop.longitude AS DOUBLE)",
    },
    "LineStop": {
        "operatorRef": "LineStop.operatorRef",
        "direction": "LineStop.direction",
        "patternId": "LineStop.patternId",
        "sequence": "LineStop.sequence",
        "scheduledSecondsFromOrigin": "LineStop.scheduledSecondsFromOrigin",
        "lineStopOnLine": "LineStop.lineId | LineStop.operatorRef",
        "lineStopIsStop": "LineStop.atcoCode",
    },
    "Locality": {
        "localityNorm": "Locality.localityNorm",
        "localityName": "Locality.localityName",
        "latitude": "Locality.latitude",
        "longitude": "Locality.longitude",
        "stopCount": "Locality.stopCount",
    },
    "TravelTimeModel": {
        "operatorRef": "TravelTimeModel.operatorRef",
        "direction": "TravelTimeModel.direction",
        "dayType": "TravelTimeModel.dayType",
        "hourBand": "TravelTimeModel.hourBand",
        "slopeSecondsPerKm": "TravelTimeModel.slopeSecondsPerKm",
        "interceptSeconds": "TravelTimeModel.interceptSeconds",
        "rSquared": "TravelTimeModel.rSquared",
        "observations": "TravelTimeModel.observations",
        "meanSpeedKmh": "TravelTimeModel.meanSpeedKmh",
        "lineId": "TravelTimeModel.lineId",
    },
    "PunctualityProfile": {
        "operatorRef": "PunctualityProfile.operatorRef",
        "direction": "PunctualityProfile.direction",
        "dayType": "PunctualityProfile.dayType",
        "hourBand": "PunctualityProfile.hourBand",
        "medianDelaySeconds": "PunctualityProfile.medianDelaySeconds",
        "p90DelaySeconds": "PunctualityProfile.p90DelaySeconds",
        "journeyCount": "PunctualityProfile.journeyCount",
        "lineId": "PunctualityProfile.lineId",
    },
    "LineSpelling": {
        "liveOperator": "LineSpelling.liveOperator",
        "liveLine": "LineSpelling.liveLine",
        "spellingOfLine": "LineSpelling.lineId | LineSpelling.operatorRef",
    },
}

# {multiplicity: {concept: relationships}}; None is many-to-many, unary or never single-valued.
MULTIPLICITIES = {
    "OneToOne": {
        "Operator": "operatorRef",
        "Stop": "atcoCode",
        "Locality": "localityNorm",
    },
    "ManyToOne": {
        "Vehicle": (
            "vehicleOperatedBy busId latitude longitude bearing recordedAt lineId "
            "journeyRef delaySeconds delaySource ragStatus predictedArrival "
            "remainingKm"
        ),
        "Journey": (
            "operatorRef journeyRef journeyStartsAt originAimedDeparture direction "
            "destinationAimedArrival lineId journeyOnLine journeyEndsAt isCircular"
        ),
        "Line": "operatorRef lineId stopsInLocality",
        "Stop": "stopName localityName latitude longitude",
        "LineStop": (
            "operatorRef lineStopOnLine direction patternId sequence lineStopIsStop "
            "scheduledSecondsFromOrigin"
        ),
        "Locality": "localityName latitude longitude stopCount",
        "TravelTimeModel": (
            "operatorRef lineId travelTimeModelForLine direction dayType hourBand "
            "slopeSecondsPerKm interceptSeconds rSquared observations meanSpeedKmh"
        ),
        "PunctualityProfile": (
            "operatorRef lineId punctualityProfileForLine direction dayType hourBand "
            "medianDelaySeconds p90DelaySeconds journeyCount"
        ),
        "LineSpelling": "liveOperator liveLine spellingOfLine",
    },
    None: {
        "Vehicle": "vehicleWorking",
        "Line": "lineServesLocality",
    },
}


# --- a contract the caller did not select is not read, and nothing is judged against it -------

MARTS_GATE = ["bus-positions.odcs.yaml", "bus-marts.odcs.yaml"]


def test_bindings_into_an_unselected_contract_are_skipped(capsys):
    res = check_real(selected=MARTS_GATE)
    assert res.failures == [] and res.skips > 0
    assert "'gtfs' is not selected" in capsys.readouterr().out


def test_unselected_contract_skips_type_enum_and_primary_key_checks(tmp_path):
    case = typed("Float", "string")
    case.sidecar = {"row_grain": ["Thing"]}
    res = case.run(tmp_path, contracts={"c": None})
    assert res.failures == [] and res.warnings == []
    assert res.skips == 3  # two datasets and one row_grain identifier


def test_unselected_contract_does_not_excuse_the_steps_above_it(tmp_path):
    case = Case()
    case.child("n")["object_mapping"]["expression"] = "Thing.ghost"
    assert_fails(case.run(tmp_path, contracts={"c": None}), "Thing.n", "'ghost'")


def test_load_contracts_reads_only_the_selected_files(tmp_path):
    (tmp_path / "bus-marts.odcs.yaml").write_text("schema: []\n")
    res = validate.Result()
    found = ontology_check.load_contracts(tmp_path, ["bus-marts.odcs.yaml"], res)
    assert found == {"positions": None, "marts": {"schema": []}, "gtfs": None}
    assert res.failures == []


def test_load_contracts_without_a_selection_needs_every_file(tmp_path):
    res = validate.Result()
    assert ontology_check.load_contracts(tmp_path, None, res) is None
    for name in ontology_check.CONTRACT_FILES.values():
        assert_fails(res, name, "load")


# --- what the text claims must be something the check reads ----------------------------------


def test_entity_extending_an_unknown_concept_fails(tmp_path):
    case = Case()
    case.concept("Thing")["extends"] = ["Ghost"]
    assert_fails(case.run(tmp_path), "Thing", "extends", "'Ghost'")


@pytest.mark.parametrize("where", ["o", "Thing", "Thing.n"])
def test_requires_outside_a_value_type_is_unsupported(tmp_path, where):
    case = Case()
    node = {
        "o": case.onto,
        "Thing": case.concept("Thing"),
        "Thing.n": case.relationship("Thing", "n"),
    }[where]
    node["requires"] = ["Thing.n > 0"]
    assert_fails(case.run(tmp_path), f"{where}:", "requires", "not supported")


@pytest.mark.parametrize("text", ["trust me", "Nope == Nada", "'Thing.code' > 0"])
def test_derived_by_naming_no_concept_path_fails(tmp_path, text):
    assert_fails(derived(text).run(tmp_path), "Thing.m", "derived_by", "no concept path")


# --- the real sidecar is pinned: nothing drops out of it silently ----------------------------


def test_real_sidecar_keeps_its_row_grain_functions_and_display_entries():
    sidecar = real("ontology.sidecar.yaml")
    assert sidecar["row_grain"] == ["TravelTimeModel"]
    assert sorted(sidecar["functions"]) == [
        "predictArrival", "rateVehicle", "routeGeometry", "searchLocalities",
    ]
    assert sorted(sidecar["display_unread"]) == [
        "Journey", "Journey.journeyEndsAt", "Journey.journeyOnLine", "Journey.journeyStartsAt",
        "Journey.operatorRef", "Line", "Line.lineServesLocality", "Line.stopsInLocality",
        "LineStop", "LineStop.lineStopIsStop", "LineStop.lineStopOnLine", "Locality",
        "Operator", "PunctualityProfile", "PunctualityProfile.punctualityProfileForLine",
        "RagStatus", "Stop", "TravelTimeModel", "TravelTimeModel.travelTimeModelForLine",
        "Vehicle", "Vehicle.busId", "Vehicle.delaySeconds", "Vehicle.delaySource",
        "Vehicle.journeyRef", "Vehicle.lineId", "Vehicle.ragStatus", "Vehicle.recordedAt",
        "Vehicle.vehicleOperatedBy", "Vehicle.vehicleWorking",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "schema: []\nservers: [{server: [a]}]\n",
        "schema: []\nservers: [{type: [a]}]\n",
        "schema: [{name: t, properties: [{name: p, enum: [{value: [a]}]}]}]\n",
    ],
)
def test_contract_with_a_list_where_a_scalar_belongs_fails(tmp_path, body):
    (tmp_path / "bus-marts.odcs.yaml").write_text(body)
    res = validate.Result()
    assert ontology_check.load_contracts(tmp_path, ["bus-marts.odcs.yaml"], res) is None
    assert res.failures
