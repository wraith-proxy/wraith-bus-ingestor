#!/usr/bin/env python
"""Check live data against its ODCS contracts, and the ontology against both.

A data contract nobody executes is a document. This runs the obligations:
every declared object and property must exist with a compatible type, every
required property must be non-null, every declared key must be unique, and
every quality rule must hold. The ontology (the Ossie ontology, mapping, semantic
model and local sidecar; see ontology_check) is checked against the contract
files on every run, database or not. With --contract it judges bindings into those
contracts only (matched by file name, read from beside this script); the others are
skipped and not even opened. --ontology, --mapping, --ossie and --sidecar
replace those four files; a missing one is a failure, and only --no-ontology
turns the check off.

    contracts/validate.py                      # all contracts + the ontology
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

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import ontology_check  # noqa: E402
import ontology_shapes  # noqa: E402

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
    engines that are available, validates each contract, then the ontology
    (ontology_check, which needs no engine), and prints a summary. With
    --generated it only checks generated dbt files for drift.

    Returns:
        Process exit code: 0 if every obligation holds, otherwise 1.
    """
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--contract", action="append", default=None,
                    help="ODCS contract to validate (repeatable; default: all three). "
                         "The ontology check then judges bindings into these only")
    ap.add_argument("--ontology", default=os.path.join(HERE, "ontology.ossie.yaml"))
    ap.add_argument("--mapping", default=os.path.join(HERE, "mapping.ossie.yaml"),
                    help="its iri references must resolve to the --ontology and --ossie files")
    ap.add_argument("--sidecar", default=os.path.join(HERE, "ontology.sidecar.yaml"))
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

    paths = args.contract or [os.path.join(HERE, f)
                              for f in ontology_check.CONTRACT_FILES.values()]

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

    for path in paths:
        contract = ontology_shapes.load(path, ontology_shapes.CONTRACT, res)
        if contract is None:
            continue
        server = (contract.get("servers") or [{}])[0]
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
        validate_contract(path, engines, res)

    contract_passes = res.passes  # the gate is judged on these, not on ontology passes
    if not args.no_ontology:
        # Reads contract YAML only, so it runs even when no database is available.
        selected = [os.path.basename(p) for p in args.contract] if args.contract else None
        bound = ontology_check.load_contracts(HERE, selected, res)
        if bound is not None:
            ontology_check.check(
                args.ontology, args.mapping, args.ossie, args.sidecar, bound, res)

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
