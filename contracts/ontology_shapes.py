"""The shapes of the files the ontology check reads, and the loader that holds them to it.

The ontology, mapping and sidecar are closed (an unknown key fails), as the pinned Ossie
schema is. The semantic model and the contracts are open: only what is walked is shaped.
`load` turns every malformed file into a failure, so nothing downstream has to doubt the
shape of what it reads.
"""

from collections import namedtuple
from pathlib import Path

import yaml

# The Apache Ossie ontology spec version these shapes follow.
VERSION = "0.3.0.dev0"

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
ONTOLOGY = _Obj(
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
MAPPING = _Obj(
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
MODEL = _Obj(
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
DISPLAY_POINTERS = ("titleProperty", "orderBy")
_DISPLAY = _Obj(
    "display entry",
    {},
    dict.fromkeys(("displayName", "pluralDisplayName", "icon", "status", *DISPLAY_POINTERS), str)
    | {"renderHints": None},
)
SIDECAR = _Obj(
    "sidecar",
    {},
    {
        "functions": _Map(_FUNCTION),
        "enums": _Map(_STRINGS),
        "row_grain": _List(str),
        "display_unread": _Map(_DISPLAY),
    },
)


# An ODCS contract is open too: only what the validator walks is shaped.
_SCALAR = object()  # anything hashable by the validator: not a list, not a mapping
_PROPERTY = _Obj(
    "property",
    {"name": str},
    {
        "logicalType": str,
        "enum": _List(_Obj("enum entry", {"value": _SCALAR}, closed=False)),
        "examples": _List(None),
    },
    closed=False,
    named="name",
    nested=True,
)
_SCHEMA_OBJECT = _Obj(
    "schema object",
    {"name": str},
    {"properties": _List(_PROPERTY)},
    closed=False,
    named="name",
    nested=True,
)
CONTRACT = _Obj(
    "contract",
    {"schema": _List(_SCHEMA_OBJECT)},
    {"servers": _List(_Obj("server", {}, {"server": str, "type": str}, closed=False))},
    closed=False,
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


def load(path, shape, res):
    """Read one YAML file and check its shape.

    Args:
        path: The file to read.
        shape: The spec it must satisfy: ONTOLOGY, MAPPING, MODEL, SIDECAR or CONTRACT.
        res: Result that receives every problem as a failure.

    Returns:
        The parsed document, or None when it could not be read or has the wrong shape.
    """
    name = Path(path).name
    failed_before = len(res.failures)
    try:
        doc = yaml.load(Path(path).read_text(), Loader=_UniqueKeyLoader)
        _walk(shape, doc, name, name, res)
    # ValueError: bad encoding or scalar (2020-13-45). RecursionError: absurd or cyclic nesting.
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        res.fail(name, f"load: {' '.join(str(exc).split())}")
        return None
    return doc if len(res.failures) == failed_before else None


def _walk(spec, node, where, key, res):
    """Check node (the value of `key`, reported against `where`) against a shape spec."""
    if spec is str:
        if not isinstance(node, str) or not node:
            res.fail(where, f"shape: {key} must be a non-empty string, got {node!r}")
    elif spec is _SCALAR:
        if isinstance(node, (list, dict)):
            res.fail(where, f"shape: {key} must be a single value, got {node!r}")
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
