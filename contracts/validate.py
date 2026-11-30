#!/usr/bin/env python
"""Check live data against its ODCS contracts, and the ontology against both.

A data contract nobody executes is a document. This runs the obligations:
every declared object and property must exist with a compatible type, every
required property must be non-null, every declared key must be unique, and
every quality rule must hold. The Ossie ontology (see ontology_check) is checked
against the contract files on every run, database or not.

    contracts/validate.py                      # both contracts + the ontology
    contracts/validate.py --contract contracts/bus-marts.odcs.yaml
    contracts/validate.py --marts /tmp/candidate.duckdb   # gate a rebuild
    contracts/validate.py --gtfs /tmp/candidate_gtfs.duckdb   # gate a GTFS refresh

Exit code 0 if every obligation holds, 1 otherwise, so it can gate a build.
Passing --marts selects gate mode: the marts file must open and at least one
obligation must actually be checked, or the run fails ("nothing checked"). A bare
run still degrades to a skip when an engine is unreachable (CI has none).
Rules whose severity is 'info', and `text` rules, are reported but never fail.

This module is a read-only checker. It must never write to a warehouse or to
QuestDB (DuckDB files are opened read-only, QuestDB is only queried), and it
never edits a contract; `--generated` regenerates into a temporary directory.
"""
import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import ontology_check  # noqa: E402

import hostenv  # noqa: E402

DEFAULT_MARTS = os.path.join(ROOT, "dbt", "wraith_bus_ingestor.duckdb")
DEFAULT_GTFS = hostenv.get("GTFS_DB_PATH", required=False)
DEFAULT_QUESTDB = os.environ.get("QUESTDB_HTTP", "http://localhost:9001")

# Physical types that mean the same thing to the engines we target.
TYPE_ALIASES = {
    "VARCHAR": {"VARCHAR", "STRING", "TEXT", "SYMBOL", "CHAR"},
    "SYMBOL": {"SYMBOL", "VARCHAR", "STRING"},
    "DOUBLE": {"DOUBLE", "FLOAT8", "DECIMAL", "REAL"},
    "BIGINT": {"BIGINT", "INT8", "LONG", "HUGEINT"},
    "LONG": {"LONG", "BIGINT", "INT8"},
    "INTEGER": {"INTEGER", "INT", "INT4", "BIGINT", "INT8"},
    "TIMESTAMP": {"TIMESTAMP", "TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ", "DATETIME"},
    "TIMESTAMP WITH TIME ZONE": {"TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ", "TIMESTAMP"},
}

OPERATORS = {
    "mustBe": lambda v, x: v == x,
    "mustNotBe": lambda v, x: v != x,
    "mustBeGreaterThan": lambda v, x: v > x,
    "mustBeGreaterOrEqualTo": lambda v, x: v >= x,
    "mustBeLessThan": lambda v, x: v < x,
    "mustBeLessOrEqualTo": lambda v, x: v <= x,
    "mustBeBetween": lambda v, x: x[0] <= v <= x[1],
    "mustNotBeBetween": lambda v, x: not (x[0] <= v <= x[1]),
}


class Result:
    """Running tally of passes, failures, warnings and skips, printed as they happen.

    Attributes:
        failures: "what: detail" lines for unmet error-severity obligations.
        warnings: "what: detail" lines for failed info-severity rules.
        passes: Count of obligations that held.
        skips: Count of obligations that could not be judged.
    """

    def __init__(self):
        """Start with nothing recorded."""
        self.failures, self.warnings, self.passes, self.skips = [], [], 0, 0

    def ok(self, what):
        """Record and print a passing obligation.

        Args:
            what: Description of the obligation that held.
        """
        self.passes += 1
        print(f"  \033[32mPASS\033[0m {what}")

    def fail(self, what, detail, severity="error"):
        """Record and print an unmet obligation.

        Args:
            what: Description of the obligation.
            detail: Why it was not met.
            severity: "info" records a warning that never fails the run; any
                other value records a failure.
        """
        if severity == "info":
            self.warn(what, detail)
        else:
            line = f"{what}: {detail}"
            self.failures.append(line)
            print(f"  \033[31mFAIL\033[0m {line}")

    def warn(self, what, detail):
        """Record and print a warning, which never fails the run.

        Args:
            what: Description of the obligation.
            detail: What deserves attention.
        """
        line = f"{what}: {detail}"
        self.warnings.append(line)
        print(f"  \033[33mWARN\033[0m {line}")

    def skip(self, what, why):
        """Record and print an obligation that could not be judged.

        Args:
            what: Description of the obligation.
            why: Reason it was skipped.
        """
        self.skips += 1
        print(f"  \033[90mSKIP\033[0m {what} ({why})")


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------
class DuckDBEngine:
    """Read-only DuckDB file engine used to check the marts and served GTFS contracts."""

    name = "duckdb"

    def __init__(self, path):
        """Open a DuckDB file read-only.

        Args:
            path: Path to the DuckDB database file.

        Raises:
            RuntimeError: If path does not exist or is a directory.
        """
        import duckdb
        self.path = path
        if not os.path.exists(path):
            raise RuntimeError(f"no such database: {path}")
        if os.path.isdir(path):
            raise RuntimeError(f"{path} is a directory (docker made it for a missing bind mount?)")
        self.con = duckdb.connect(path, read_only=True)

    def columns(self, table):
        """Look up a table's columns.

        Args:
            table: Table name.

        Returns:
            {column name: upper-cased data type}; empty if the table is absent.
        """
        rows = self.con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = ?", [table]).fetchall()
        return {name: dtype.upper() for name, dtype in rows}

    def scalar(self, sql):
        """Run a query and return its first value.

        Args:
            sql: A query returning at least one row and column.

        Returns:
            The first column of the first row.
        """
        return self.con.execute(sql).fetchone()[0]

    def quote(self, ident):
        """Quote an identifier for this engine.

        Args:
            ident: Column or table name.

        Returns:
            The name double-quoted, with embedded quotes doubled.
        """
        return '"{}"'.format(ident.replace('"', '""'))

    def scope(self, table):
        """Return the SQL fragment that stands for the table in a check.

        Args:
            table: Table name.

        Returns:
            The quoted table name; DuckDB checks cover the whole table.
        """
        return self.quote(table)

    def close(self):
        """Close the connection."""
        self.con.close()


class QuestDBEngine:
    """Engine that checks QuestDB over a recent window only.

    QuestDB holds ~1e9 rows of append-only history, so validating the whole
    table is neither affordable nor meaningful -- the contract describes what the
    ingestor is landing NOW, and historical rows predate several of its clauses.
    Every check is therefore scoped to a recent window by substituting a bounded
    subquery wherever a rule names the object.

    Only ever queries QuestDB over HTTP (/exec); it never writes.
    """

    name = "questdb"

    def __init__(self, url, window_minutes=5):
        """Point the engine at a QuestDB HTTP endpoint.

        Args:
            url: QuestDB HTTP base URL.
            window_minutes: Recent window, in minutes, every check is scoped to.
        """
        self.url = url.rstrip("/")
        self.window_minutes = window_minutes

    def _exec(self, sql):
        q = urllib.parse.quote(sql)
        with urllib.request.urlopen(f"{self.url}/exec?query={q}", timeout=30) as r:
            payload = json.load(r)
        if "error" in payload:
            raise RuntimeError(payload["error"])
        return payload

    def columns(self, table):
        """Look up a table's columns.

        Args:
            table: Table name.

        Returns:
            {column name: upper-cased QuestDB type}.

        Raises:
            RuntimeError: If QuestDB reports an error, for example a missing table.
        """
        payload = self._exec(f"SELECT * FROM {table} LIMIT 0")
        return {c["name"]: c["type"].upper() for c in payload["columns"]}

    def scalar(self, sql):
        """Run a query and return its first value.

        Args:
            sql: A query returning at least one row and column.

        Returns:
            The first column of the first row.

        Raises:
            RuntimeError: If QuestDB reports an error.
        """
        return self._exec(sql)["dataset"][0][0]

    def quote(self, ident):
        """Return an identifier for this engine.

        Args:
            ident: Column or table name.

        Returns:
            The name unchanged; QuestDB identifiers are not quoted here.
        """
        return ident

    def scope(self, table):
        """Return the SQL fragment that stands for the table in a check.

        Args:
            table: Table name.

        Returns:
            A subquery restricting the table to the recent window.
        """
        return (f"(SELECT * FROM {table} "
                f"WHERE timestamp > dateadd('m', -{self.window_minutes}, now()))")

    def close(self):
        """Nothing to release; QuestDB is queried statelessly over HTTP."""


# ---------------------------------------------------------------------------
# Contract validation
# ---------------------------------------------------------------------------
def types_compatible(declared, actual):
    """Judge whether a declared physical type matches the engine's actual type.

    Args:
        declared: Physical type declared in the contract, for example "VARCHAR(18)".
        actual: Type reported by the engine.

    Returns:
        True if they are equal, equal after dropping a length suffix, or listed
        as aliases in TYPE_ALIASES.
    """
    declared, actual = declared.upper(), actual.upper()
    if declared == actual:
        return True
    # VARCHAR(18) and the like: compare the bare type name.
    base = declared.split("(")[0].strip()
    if base == actual:
        return True
    return actual in TYPE_ALIASES.get(base, {base})


def check_quality(engine, res, rule, table, prop=None):
    """Run one ODCS quality rule. Returns nothing; records into res.

    Args:
        engine: The engine to evaluate against.
        res: Result that receives the pass, failure or skip.
        rule: The ODCS quality rule dict.
        table: Table (object) the rule belongs to.
        prop: Property (column) the rule belongs to, or None for an object rule.
    """
    rid = rule.get("id") or rule.get("name") or rule.get("metric") or "unnamed"
    where = f"{table}.{prop}" if prop else table
    label = f"{where} [{rid}]"
    severity = rule.get("severity", "error")
    rtype = rule.get("type", "library" if rule.get("metric") else None)

    if rtype == "text":
        res.skip(label, "text rule, not executable")
        return
    if rtype == "custom":
        res.skip(label, f"custom rule for engine {rule.get('engine')}")
        return

    ops = [(k, v) for k, v in rule.items() if k in OPERATORS]
    if not ops:
        res.skip(label, "no comparison operator")
        return

    t = engine.scope(table)
    try:
        if rtype == "sql":
            query = rule["query"].replace("{object}", t)
            if prop:
                query = query.replace("{property}", engine.quote(prop))
            value = engine.scalar(query)
        else:
            metric = rule.get("metric")
            args = rule.get("arguments") or {}
            if metric == "rowCount":
                value = engine.scalar(f"SELECT count(*) FROM {t}")
            elif metric == "nullValues":
                col = engine.quote(prop)
                value = engine.scalar(f"SELECT count(*) FROM {t} WHERE {col} IS NULL")
                if rule.get("unit") == "percent":
                    total = engine.scalar(f"SELECT count(*) FROM {t}") or 1
                    value = 100.0 * value / total
            elif metric == "duplicateValues":
                cols = args.get("properties") or ([prop] if prop else [])
                if not cols:
                    res.skip(label, "duplicateValues with no properties")
                    return
                keys = ", ".join(engine.quote(c) for c in cols)
                value = engine.scalar(
                    f"SELECT coalesce(sum(n - 1), 0) FROM "
                    f"(SELECT count(*) AS n FROM {t} GROUP BY {keys}) WHERE n > 1")
            elif metric == "invalidValues":
                col = engine.quote(prop)
                valid = args.get("validValues")
                if valid is None:
                    res.skip(label, "invalidValues without validValues")
                    return
                lst = ", ".join("'{}'".format(str(v).replace("'", "''")) for v in valid)
                value = engine.scalar(f"SELECT count(*) FROM {t} WHERE {col} NOT IN ({lst})")
            else:
                res.skip(label, f"metric '{metric}' not implemented")
                return
    except Exception as exc:
        res.fail(label, f"could not evaluate: {str(exc).splitlines()[0][:160]}", severity)
        return

    for op, expected in ops:
        if OPERATORS[op](value, expected):
            res.ok(f"{label} {op} {expected} (got {value})")
        else:
            res.fail(label, f"{op} {expected}, got {value}", severity)


def validate_contract(path, engines, res):
    """Check one contract's objects, properties and quality rules against live data.

    Args:
        path: Path to an ODCS contract file.
        engines: Available engines by server name or type ("duckdb", "gtfs-served",
            "custom"); the contract's server picks one, falling back to "duckdb".
        res: Result that receives every pass, failure and skip.

    Returns:
        The parsed contract.
    """
    contract = yaml.safe_load(open(path))
    name = contract.get("name", os.path.basename(path))
    server = (contract.get("servers") or [{}])[0]
    # A contract served from its own file is named by `server`; the GTFS one
    # must never fall back to the marts engine and fail for the wrong reason.
    engine = (engines.get(server.get("server")) or engines.get(server.get("type"))
              or engines.get("duckdb"))

    print(f"\n\033[1m{name} v{contract.get('version')} "
          f"({contract.get('status')}) -> {engine.name}\033[0m")

    if contract.get("apiVersion") != "v3.2.0":
        res.fail(name, f"apiVersion {contract.get('apiVersion')!r}, expected v3.2.0")
    if contract.get("kind") != "DataContract":
        res.fail(name, f"kind {contract.get('kind')!r}, expected DataContract")

    for obj in contract.get("schema", []):
        table = obj.get("physicalName") or obj["name"]
        try:
            actual = engine.columns(table)
        except Exception as exc:
            res.fail(table, f"object missing or unreadable: {str(exc).splitlines()[0][:140]}")
            continue
        if not actual:
            res.fail(table, "object exists but has no columns")
            continue
        res.ok(f"{table} exists ({len(actual)} columns)")

        for prop in obj.get("properties", []):
            col = prop.get("physicalName") or prop["name"]
            if col not in actual:
                res.fail(f"{table}.{col}",
                         "property declared in contract but absent from the data")
                continue
            declared = prop.get("physicalType")
            if declared and not types_compatible(declared, actual[col]):
                res.fail(f"{table}.{col}",
                         f"type is {actual[col]}, contract declares {declared}")
            # `required` and `primaryKey` are obligations, so enforce them.
            if prop.get("required") or prop.get("primaryKey"):
                check_quality(engine, res,
                              {"id": "required", "metric": "nullValues", "mustBe": 0},
                              table, col)
            if prop.get("unique"):
                check_quality(engine, res,
                              {"id": "unique", "metric": "duplicateValues", "mustBe": 0},
                              table, col)
            for rule in prop.get("quality", []) or []:
                check_quality(engine, res, rule, table, col)

        # A declared composite primary key must actually be unique.
        key = [p.get("physicalName") or p["name"]
               for p in sorted((p for p in obj.get("properties", []) if p.get("primaryKey")),
                               key=lambda p: p.get("primaryKeyPosition", 0))]
        if len(key) > 1 and all(k in actual for k in key):
            check_quality(engine, res,
                          {"id": "primaryKey", "metric": "duplicateValues", "mustBe": 0,
                           "arguments": {"properties": key}}, table)

        for rule in obj.get("quality", []) or []:
            check_quality(engine, res, rule, table)

    return contract


# Contract logicalTypes each ontology base type can faithfully hold (integer fits a Double,
# a number does not fit an Integer). Base types not listed are not judged.
_BASE_TYPE_HOLDS = {
    "String": {"string"},
    "Double": {"number", "integer"},
    "Long": {"integer"},
    "Integer": {"integer"},
    "Boolean": {"boolean"},
    "Timestamp": {"date"},
    "GeoPoint": {"object"},
}


def _check_through(link, by_alias, unvalidated, res):
    """Check that a link's `through` join table resolves.

    A link's `through` join table must resolve: known contract alias, an object
    that exists in it, and every named column present.
    A contract not validated this run cannot be judged, which is not drift.
    """
    through = link.get("through")
    if not through or through["contract"] in unvalidated:
        return
    name = link["apiName"]
    schemas = by_alias.get(through["contract"])
    if schemas is None:
        res.fail(name, f"through references unknown contract alias {through['contract']!r}")
        return
    cols = schemas.get(through["object"])
    if cols is None:
        res.fail(name, f"through: contract has no object {through['object']!r}")
        return
    wanted = [through.get("fromProperty"), through.get("toProperty"),
              *through.get("properties", [])]
    missing = [c for c in wanted if c and c not in cols]
    for col in missing:
        res.fail(name, f"through: {through['object']} has no property {col!r}")


def _check_pk_parity(obj, by_alias, unvalidated, res):
    """Check primaryKey parity between an ontology object and its contract object.

    The columns behind an object's primaryKey must be exactly the contract
    object's primaryKey columns, for objects whose backingDatasets declare
    `grain: row`. Skips what it cannot judge:
    unbound keys, keys spread over several contract objects, or a contract
    object that declares no primaryKey at all.
    """
    if not any(b.get("grain") == "row" for b in obj.get("backingDatasets", [])):
        return  # derived view (distinct values, an aggregate): its key may differ
    bindings = {p["apiName"]: p.get("binding") for p in obj.get("properties", [])}
    keys = [bindings.get(k) for k in obj.get("primaryKey", [])]
    if not keys or any(b is None for b in keys):
        return
    targets = {(b["contract"], b["object"]) for b in keys}
    if len(targets) != 1:
        return
    alias, table = next(iter(targets))
    if alias in unvalidated or table not in by_alias.get(alias, {}):
        return
    contract_pk = {n for n, p in by_alias[alias][table].items() if p.get("primaryKey")}
    onto_pk = {b["property"] for b in keys}
    if contract_pk and onto_pk != contract_pk:
        res.fail(obj["apiName"],
                 f"primaryKey maps to columns {sorted(onto_pk)} but the contract's "
                 f"{table} primaryKey is {sorted(contract_pk)}")


def validate_ontology(path, contracts, res):
    """Validate the ontology against the contracts.

    Every ontology binding must resolve to a real contract property, and any
    enum stated in both places must agree. This is what stops the semantic layer
    drifting away from the data underneath it.

    Args:
        path: Path to the ontology file.
        contracts: Parsed contracts validated this run, by file basename.
        res: Result that receives every pass, failure and skip.

    Returns:
        The parsed ontology.
    """
    onto = yaml.safe_load(open(path))
    print(f"\n\033[1m{onto.get('name')} ontology v{onto.get('version')} "
          f"({onto.get('status')})\033[0m")

    by_alias = {}
    unvalidated = set()
    for entry in onto.get("contracts", []):
        c = contracts.get(os.path.basename(entry["path"]))
        if c is None:
            # Not validated in this run (deselected, or its database is
            # unavailable): its bindings cannot be judged, which is not drift.
            res.skip(f"ontology bindings to {entry['alias']}", "contract not validated this run")
            unvalidated.add(entry["alias"])
            continue
        by_alias[entry["alias"]] = {
            o["name"]: {p["name"]: p for p in o.get("properties", [])}
            for o in c.get("schema", [])
        }

    value_types = {v["apiName"]: v for v in onto.get("valueTypes", [])}
    object_types = {o["apiName"]: o for o in onto.get("objectTypes", [])}
    bound, failed_before = 0, len(res.failures)

    for obj in onto.get("objectTypes", []):
        for prop in obj.get("properties", []):
            ref = f"{obj['apiName']}.{prop['apiName']}"
            vt = prop.get("valueType")
            if vt and vt not in value_types and vt not in _BASE_TYPE_HOLDS:
                res.fail(ref, f"unknown valueType {vt!r}")
            binding = prop.get("binding")
            if not binding:
                if not prop.get("computed"):
                    res.fail(ref, "no binding and not marked computed")
                continue
            if binding["contract"] in unvalidated:
                continue
            schemas = by_alias.get(binding["contract"])
            if schemas is None:
                res.fail(ref, f"unknown contract alias {binding['contract']!r}")
                continue
            props = schemas.get(binding["object"])
            if props is None:
                res.fail(ref, f"contract has no object {binding['object']!r}")
                continue
            cprop = props.get(binding["property"])
            if cprop is None:
                res.fail(ref, f"{binding['object']} has no property {binding['property']!r}")
                continue
            bound += 1
            # Where both sides state an enum, they must agree.
            onto_enum = set(value_types.get(vt, {}).get("enum") or [])
            c_enum = {e["value"] for e in (cprop.get("enum") or [])}
            if onto_enum and c_enum:
                extra = onto_enum - c_enum
                if extra:
                    res.fail(ref,
                             f"valueType {vt} allows {sorted(extra)} which the contract does not")
                missing = c_enum - onto_enum
                if missing:
                    res.fail(ref,
                             f"contract allows {sorted(missing)} which valueType {vt} does not")

            # Nullability must agree: the contract is the truth. A primary-key column is
            # exempt (its null stream, if any, is handled by the key's own convention).
            if not cprop.get("primaryKey"):
                if cprop.get("required") and prop.get("nullable"):
                    res.fail(ref, "marked nullable but the contract column is required")
                elif not cprop.get("required") and not prop.get("nullable"):
                    res.fail(ref, "contract column is not required, so the property "
                                  "must be marked `nullable: true`")
            # The valueType's base type must be one the contract column can hold,
            # unless the binding declares `cast: true` (a deliberate conversion).
            base = value_types.get(vt, {}).get("baseType", vt)
            holds = _BASE_TYPE_HOLDS.get(base)
            logical = cprop.get("logicalType")
            if holds and logical and logical not in holds and not binding.get("cast"):
                res.fail(ref, f"valueType {vt} ({base}) over contract logicalType "
                              f"{logical!r}; declare `cast: true` on the binding if intended")
            # Every example the contract gives must satisfy the valueType's pattern.
            pattern = (value_types.get(vt, {}).get("constraints") or {}).get("pattern")
            if pattern:
                for ex in cprop.get("examples") or []:
                    if not re.search(pattern, str(ex)):
                        res.fail(ref, f"contract example {ex!r} does not match valueType "
                                      f"{vt} pattern {pattern}")

        for key in obj.get("primaryKey", []):
            if key not in {p["apiName"] for p in obj.get("properties", [])}:
                res.fail(obj["apiName"], f"primaryKey references unknown property {key!r}")
        _check_pk_parity(obj, by_alias, unvalidated, res)
        title = obj.get("titleProperty")
        if title and title not in {p["apiName"] for p in obj.get("properties", [])}:
            res.fail(obj["apiName"], f"titleProperty {title!r} is not a property")

    for link in onto.get("linkTypes", []):
        for side in ("from", "to"):
            spec = link[side]
            ot = object_types.get(spec["objectType"])
            if ot is None:
                res.fail(link["apiName"],
                         f"{side} references unknown objectType {spec['objectType']!r}")
            elif spec.get("property") and spec["property"] not in {
                    p["apiName"] for p in ot.get("properties", [])}:
                res.fail(link["apiName"],
                         f"{side} references {spec['objectType']}.{spec['property']} "
                         "which does not exist")
        _check_through(link, by_alias, unvalidated, res)

    # A function's `implementation: path::symbol` must name a real top-level def/class,
    # so the pointer an agent follows cannot rot silently.
    repo = Path(__file__).resolve().parent.parent
    for fn in onto.get("functions", []):
        impl = fn.get("implementation")
        if not impl:
            continue
        rel, _, symbol = impl.partition("::")
        src = repo / rel
        if not src.is_file():
            res.fail(fn["apiName"], f"implementation file {rel!r} does not exist")
        elif not re.search(rf"^(?:async\s+)?(?:def|class)\s+{re.escape(symbol)}\b",
                           src.read_text(), re.M):
            res.fail(fn["apiName"], f"implementation symbol {symbol!r} not defined in {rel}")

    if len(res.failures) == failed_before:
        res.ok(f"{bound} ontology property bindings resolve; "
               f"{len(onto.get('linkTypes', []))} link types consistent")
    return onto


_METRIC_REF_RE = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b(?!\s*\()")


def validate_ossie_model(path, onto, contracts, res):
    """Validate the Ossie model against the ontology and the contracts.

    The Ossie model (objects, links, metrics) must agree with the Foundry-style ontology,
    which stays the source of bindings, and through it with the contracts: every dataset
    source names a real contract object, every field reads a real column and the column the
    Foundry binding names, relationships and metrics use only declared datasets and fields.

    Args:
        path: Path to the Ossie model file.
        onto: The parsed Foundry-style ontology, from validate_ontology.
        contracts: Parsed contracts validated this run, by file basename.
        res: Result that receives every pass, failure and skip.
    """
    model = yaml.safe_load(open(path))
    print(f"\n\033[1m{model.get('name')} Ossie model v{model.get('version')}\033[0m")
    by_alias, unvalidated = {}, set()
    for entry in onto.get("contracts", []):
        c = contracts.get(os.path.basename(entry["path"]))
        if c is None:
            unvalidated.add(entry["alias"])
            res.skip(f"ossie bindings to {entry['alias']}", "contract not validated this run")
            continue
        by_alias[entry["alias"]] = {
            o["name"]: {p["name"] for p in o.get("properties", [])} for o in c.get("schema", [])
        }
    objects = {o["apiName"]: o for o in onto.get("objectTypes", [])}
    bridges = {
        (t["contract"], t["object"])
        for lk in onto.get("linkTypes", []) if (t := lk.get("through"))
    }
    failed_before = len(res.failures)
    declared = {}
    for ds in model.get("datasets", []):
        name = ds["name"]
        declared[name] = {f["name"] for f in ds.get("fields", [])}
        alias, _, obj = ds["source"].partition(".")
        foundry = objects.get(name)
        if foundry is None and (alias, obj) not in bridges:
            res.fail(name, "dataset has no Foundry objectType and is not a link join table")
        cols = None
        if alias in unvalidated:
            pass
        elif alias not in by_alias:
            res.fail(name, f"source {ds['source']!r} names unknown contract alias {alias!r}")
        elif obj not in by_alias[alias]:
            res.fail(name, f"source object {obj!r} is not in contract {alias!r}")
        else:
            cols = by_alias[alias][obj]
        props = {p["apiName"]: p for p in foundry.get("properties", [])} if foundry else {}
        for f in ds.get("fields", []):
            ref, col = f"{name}.{f['name']}", f["expression"].get("sql")
            if cols is not None and col not in cols:
                res.fail(ref, f"reads column {col!r}, not in {ds['source']}")
            if foundry is not None:
                binding = (props.get(f["name"]) or {}).get("binding")
                if not binding:
                    res.fail(ref, "no Foundry property with a binding of this name")
                elif binding["property"] != col:
                    res.fail(ref, f"reads {col!r} but the Foundry binding says "
                                  f"{binding['property']!r}")
        for k in ds.get("primary_key", []):
            if k not in declared[name]:
                res.fail(name, f"primary_key names undeclared field {k!r}")
    for rel in model.get("relationships", []):
        for side, cols in (("from", "from_columns"), ("to", "to_columns")):
            ds = rel[side]
            if ds not in declared:
                res.fail(rel["name"], f"{side} names unknown dataset {ds!r}")
                continue
            for c in rel.get(cols, []):
                if c not in declared[ds]:
                    res.fail(rel["name"], f"{cols} names undeclared field {c!r} of {ds}")
    for m in model.get("metrics", []):
        for ds, fld in _METRIC_REF_RE.findall(m["expression"].get("sql", "")):
            if ds not in declared or fld not in declared[ds]:
                res.fail(m["name"], f"expression names undeclared {ds}.{fld}")
    if len(res.failures) == failed_before:
        res.ok(f"{len(declared)} Ossie datasets, {len(model.get('relationships', []))} "
               f"relationships, {len(model.get('metrics', []))} metrics consistent")

GENERATED_MARK = "GENERATED by modelgen"
_VERSION_RE = re.compile(r"(GENERATED by modelgen )\S+")


def _modelgen_run(workdir):
    """Regenerate from the contracts into workdir (the committed tree is untouched)."""
    import shutil
    import subprocess
    shutil.copy(os.path.join(ROOT, ".modelgen.yml"), workdir)
    shutil.copytree(os.path.join(ROOT, "contracts"), os.path.join(workdir, "contracts"))
    subprocess.run(["modelgen", "run", "--from-contract"], cwd=workdir, check=True,
                   stdout=subprocess.DEVNULL)


def _normalise(text):
    """Blank the modelgen version in the header: a header-only version bump is not drift."""
    first, _, rest = text.partition("\n")
    return _VERSION_RE.sub(r"\1<version>", first) + "\n" + rest


def _generated_files(root, cfg):
    """Committed files carrying the generated header under the configured outputs."""
    found = {}
    for key in ("sources_output", "schema_output", "tests_output", "raw_output", "staging_output"):
        base = os.path.join(root, cfg[key]) if cfg.get(key) else None
        for dirpath, _, names in os.walk(base) if base else ():
            for n in names:
                path = os.path.join(dirpath, n)
                with open(path, errors="replace") as fh:
                    if GENERATED_MARK in fh.readline():
                        found[os.path.relpath(path, root)] = path
    return found


def check_generated(root, generate=None):
    """Problems (list of str) where committed generated files differ from a fresh regeneration.

    Only the modelgen version in the header line is tolerated; any other difference,
    a missing file or a stale generated file is a problem. `generate(workdir)` is injectable.

    Args:
        root: Repository root holding .modelgen.yml and the committed generated files.
        generate: Callable taking a working directory and regenerating into it;
            defaults to running modelgen there.

    Returns:
        One message per problem; empty when everything is in sync.
    """
    import tempfile
    root = str(root)
    with open(os.path.join(root, ".modelgen.yml")) as fh:
        cfg = yaml.safe_load(fh) or {}
    with tempfile.TemporaryDirectory() as work:
        (generate or _modelgen_run)(work)
        fresh = _generated_files(work, cfg)
        committed = _generated_files(root, cfg)
        problems = []
        for rel in sorted(set(fresh) | set(committed)):
            if rel not in committed:
                problems.append(f"{rel}: not committed; run modelgen run")
            elif rel not in fresh:
                problems.append(f"{rel}: generated file no contract produces any more")
            else:
                with open(fresh[rel]) as a, open(committed[rel]) as b:
                    if _normalise(a.read()) != _normalise(b.read()):
                        problems.append(f"{rel}: differs from regeneration "
                                    "(hand edit or stale); run modelgen run")
        return problems


def main():
    """Run the validator from the command line.

    Reads sys.argv (see the module docstring for the options), connects to the
    engines that are available, validates each contract, then the ontology and
    Ossie model, then the Ossie ontology (ontology_check, which needs no engine),
    and prints a summary. With --generated it only checks generated
    dbt files for drift.

    Returns:
        Process exit code: 0 if every obligation holds, otherwise 1.
    """
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--contract", action="append", default=None,
                    help="ODCS contract to validate (repeatable; default: both)")
    ap.add_argument("--ontology", default=os.path.join(HERE, "wraith-bus-ingestor.ontology.yaml"))
    ap.add_argument("--marts", default=None,
                    help="path to the DuckDB marts file (gate mode: nothing checked is a failure)")
    ap.add_argument("--gtfs", default=DEFAULT_GTFS, help="path to the served GTFS DuckDB file")
    ap.add_argument("--questdb", default=DEFAULT_QUESTDB)
    ap.add_argument("--questdb-window", type=int, default=5, metavar="MINUTES",
                    help="validate QuestDB over this recent window (default 5)")
    ap.add_argument("--ossie", default=os.path.join(HERE, "metrics.ossie.yaml"))
    ap.add_argument("--no-ontology", action="store_true")
    ap.add_argument("--generated", action="store_true",
                    help="only check generated dbt files against a fresh modelgen run")
    args = ap.parse_args()

    if args.generated:
        problems = check_generated(ROOT)
        for p in problems:
            print(f"  - {p}")
        print("generated files in sync" if not problems
              else f"{len(problems)} generated file(s) drifted")
        return 1 if problems else 0

    paths = args.contract or [os.path.join(HERE, f) for f in
                              ("bus-positions.odcs.yaml", "bus-marts.odcs.yaml",
                               "gtfs-timetable.odcs.yaml")]

    gate = args.marts is not None
    engines, res = {}, Result()
    try:
        engines["duckdb"] = DuckDBEngine(args.marts or DEFAULT_MARTS)
    except Exception as exc:
        print(f"\033[31mmarts unavailable:\033[0m {exc}")
    try:
        if not args.gtfs:
            raise RuntimeError("GTFS_DB_PATH is not set")
        engines["gtfs-served"] = DuckDBEngine(args.gtfs)
    except Exception as exc:
        print(f"\033[33mgtfs unavailable:\033[0m {str(exc).splitlines()[0][:120]}")
    try:
        engines["custom"] = QuestDBEngine(args.questdb, args.questdb_window)
        engines["custom"].columns("bus_positions")
    except Exception as exc:
        print(f"\033[31mquestdb unavailable:\033[0m {str(exc).splitlines()[0][:120]}")
        engines.pop("custom", None)

    contracts = {}
    for path in paths:
        server = (yaml.safe_load(open(path)).get("servers") or [{}])[0]
        server_type = server.get("type")
        if server.get("server") == "gtfs-served" and "gtfs-served" not in engines:
            print(f"\n\033[33mskipping {os.path.basename(path)}: GTFS database unavailable\033[0m")
            continue
        if (server_type not in engines and "duckdb" not in engines
                and server.get("server") not in engines):
            print(f"\n\033[33mskipping {os.path.basename(path)}: no engine available\033[0m")
            continue
        if server_type == "custom" and "custom" not in engines:
            print(f"\n\033[33mskipping {os.path.basename(path)}: QuestDB unreachable\033[0m")
            continue
        contracts[os.path.basename(path)] = validate_contract(path, engines, res)

    contract_passes = res.passes  # the gate is judged on these, not on ontology passes
    if not args.no_ontology and os.path.exists(args.ontology) and contracts:
        onto = validate_ontology(args.ontology, contracts, res)
        if os.path.exists(args.ossie):
            validate_ossie_model(args.ossie, onto, contracts, res)
    if not args.no_ontology:
        # Reads contract YAML only, so it runs even when no database is available.
        bound = {}
        for alias, name in ontology_check.CONTRACT_FILES.items():
            with open(os.path.join(HERE, name)) as fh:
                bound[alias] = yaml.safe_load(fh)
        ontology_check.check(
            os.path.join(HERE, "ontology.ossie.yaml"), os.path.join(HERE, "mapping.ossie.yaml"),
            args.ossie, os.path.join(HERE, "ontology.sidecar.yaml"), bound, res)

    if gate and "duckdb" not in engines:
        res.fail("gate", "the marts file requested with --marts is unavailable: nothing checked")
    elif gate and contract_passes == 0 and not res.failures:
        res.fail("gate", "no obligation was checked (every contract skipped): nothing checked")

    print(f"\n\033[1m{res.passes} passed, {len(res.failures)} failed, "
          f"{len(res.warnings)} warned, {res.skips} skipped\033[0m")
    if res.failures:
        print("\nUnmet obligations:")
        for f in res.failures:
            print(f"  - {f}")
    for e in engines.values():
        e.close()
    return 1 if res.failures else 0


if __name__ == "__main__":
    sys.exit(main())
