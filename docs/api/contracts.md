# Contracts

<a id="avsc"></a>

## avsc

Generate the stream's Avro schema from the bus-positions data contract.

The contract is the single source of the schema (ADR-0011's contract-first rule, applied
to the stream). `run` writes contracts/bus-positions.avsc from the contract; `check`
exits non-zero, printing a unified diff, when the committed schema has drifted or is
missing. Same run/check shape as modelgen, but kept here beside contracts/validate.py.

    python3 contracts/avsc.py run
    python3 contracts/avsc.py check

This module owns the mapping from contract logical types to Avro, and the two rules
where the stream differs from the table (SINK_ASSIGNED, RECORD_TIME). Optional contract
properties become ["null", T] unions with a null default, so adding one later stays a
BACKWARD-compatible change for the registry.

<a id="avsc.generate"></a>

### generate

```python
def generate(contract_path)
```

Build the Avro record schema for the bus_positions object of a contract.

**Arguments**:

- `contract_path` - Path to an ODCS contract holding a `bus_positions` schema object.
  

**Returns**:

  The Avro schema as a dict, fields in contract property order.
  

**Raises**:

- `ValueError` - If a property has a logicalType with no Avro mapping.

<a id="avsc.render"></a>

### render

```python
def render(schema)
```

Serialise a schema exactly as it is committed.

**Arguments**:

- `schema` - The Avro schema dict from generate().
  

**Returns**:

  JSON text, 2-space indent, with a trailing newline.

<a id="avsc.check"></a>

### check

```python
def check(contract_path, avsc_path)
```

Compare a committed schema with what the contract generates now.

**Arguments**:

- `contract_path` - Path to the source contract.
- `avsc_path` - Path to the committed Avro schema.
  

**Returns**:

  Problems found, empty when the schema is in sync: one message for a missing
  schema, or one unified diff (committed -> generated) for a drifted one.

<a id="avsc.main"></a>

### main

```python
def main(argv)
```

Command-line entry point: `run` writes the schema, `check` reports drift.

**Arguments**:

- `argv` - Command-line arguments, without the program name.
  

**Returns**:

  Process exit code: 1 when `check` finds a problem, otherwise 0.

<a id="ontology_check"></a>

## ontology\_check

Prove the Ossie ontology is bound to the data contracts, link by link.

The binding chain is: ontology concept, mapping, Ossie dataset field, contract column.
`check` walks it over four files (ontology, mapping, semantic model, sidecar)
and the parsed contracts. It reads YAML only: no database is needed, none is touched.

Pinned to apache/ossie e53fda3c61ebe1bfb169e2c341529426fb348ee7 (ontology 0.3.0.dev0).
Ossie's own validator checks neither completeness nor the expression text, so this
module does both.

<a id="ontology_check.load_contracts"></a>

### load\_contracts

```python
def load_contracts(directory, names, res)
```

Load the contracts the dataset source aliases name.

**Arguments**:

- `directory` - Folder holding the contract files of CONTRACT_FILES.
- `names` - File names of the selected contracts, or None for all of them. A file
  that is not selected is not even opened.
- `res` - Result that receives a selected file that is missing or malformed.
  

**Returns**:

- `{alias` - parsed contract, or None when not selected}, or None if a selected
  file could not be loaded.

<a id="ontology_check.check"></a>

### check

```python
def check(ontology, mapping, model, sidecar, contracts, res, repo=ROOT)
```

Check the ontology, its mapping and the semantic model against the contracts.

**Arguments**:

- `ontology` - Path to the Ossie ontology file.
- `mapping` - Path to the Ossie mapping file.
- `model` - Path to the Ossie semantic model (datasets, fields, metrics).
- `sidecar` - Path to the local sidecar.
- `contracts` - {dataset source alias: parsed contract}, as `load_contracts` gives.
  An alias mapped to None is not selected: what binds into it is skipped.
  An alias that is absent is a failure.
- `res` - Result that receives every pass, warning, skip and failure.
- `repo` - Repository root the sidecar's function pointers resolve against.

<a id="ontology_shapes"></a>

## ontology\_shapes

The shapes of the files the ontology check reads, and the loader that holds them to it.

The ontology, mapping and sidecar are closed (an unknown key fails), as the pinned Ossie
schema is. The semantic model and the contracts are open: only what is walked is shaped.
`load` turns every malformed file into a failure, so nothing downstream has to doubt the
shape of what it reads.

<a id="ontology_shapes.load"></a>

### load

```python
def load(path, shape, res)
```

Read one YAML file and check its shape.

**Arguments**:

- `path` - The file to read.
- `shape` - The spec it must satisfy: ONTOLOGY, MAPPING, MODEL, SIDECAR or CONTRACT.
- `res` - Result that receives every problem as a failure.
  

**Returns**:

  The parsed document, or None when it could not be read or has the wrong shape.

<a id="policy"></a>

## policy

Expand/contract gate for ODCS contract changes.

check_change(base, head) compares two contract files and returns the policy
violations of going from base to head. sunset/backfill are customProperties
entries ({property, value}) on a schema property.

This module is the pure policy check behind the contract change gate: it reads
two contract files (and optionally a directory of compiled SQL) and reports
violations. It must never open a live database or warehouse, and never modify
any contract file.

<a id="policy.Violation"></a>

### Violation

```python
@dataclass(frozen=True)
class Violation()
```

One policy violation found by check_change.

**Attributes**:

- `code` - Stable machine-readable violation code, for example
  "removal-without-sunset".
- `message` - Human-readable description naming the table.column at fault.

<a id="policy.removed_contracts"></a>

### removed\_contracts

```python
def removed_contracts(base_listing, root: Path) -> list[str]
```

Contract files on base (paths like contracts/x.odcs.yaml) missing under root.

**Arguments**:

- `base_listing` - Paths of files present on the base ref; only those ending
  in ".odcs.yaml" are considered.
- `root` - Directory the paths are resolved against.
  

**Returns**:

  The contract paths from base_listing that do not exist under root.

<a id="policy.check_change"></a>

### check\_change

```python
def check_change(base: Path,
                 head: Path,
                 *,
                 today: date | None = None,
                 compiled_sql_dir: Path | None = None) -> list[Violation]
```

Compare two contract files and return the policy violations of going from base to head.

**Arguments**:

- `base` - Contract file as it is on the base ref.
- `head` - Contract file as it is on the head ref.
- `today` - Date used to judge sunsets; defaults to date.today().
- `compiled_sql_dir` - Optional directory of compiled SQL files. When given, a
  removed column that any file still reads is a violation.
  

**Returns**:

  The violations found; an empty list means the change is allowed.
  

**Raises**:

- `FileNotFoundError` - If base or head does not exist.
- `yaml.YAMLError` - If either file is not valid YAML.

<a id="policy.main"></a>

### main

```python
def main(argv)
```

Command-line entry point for the contract change gate.

Usage is either `base head [compiled_sql_dir]` to run check_change and print
one "code: message" line per violation, or `--deleted listing [root]` to report
contract files present on origin/main but missing under root.

**Arguments**:

- `argv` - Command-line arguments, without the program name.
  

**Returns**:

  Process exit code: 1 if any violation or deleted contract was reported,
  otherwise 0.

<a id="validate"></a>

## validate

Check live data against its ODCS contracts, and the ontology against both.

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

<a id="validate.Result"></a>

### Result

```python
class Result()
```

Running tally of passes, failures, warnings and skips, printed as they happen.

**Attributes**:

- `failures` - "what: detail" lines for unmet error-severity obligations.
- `warnings` - "what: detail" lines for failed info-severity rules.
- `passes` - Count of obligations that held.
- `skips` - Count of obligations that could not be judged.

<a id="validate.Result.__init__"></a>

#### \_\_init\_\_

```python
def __init__()
```

Start with nothing recorded.

<a id="validate.Result.ok"></a>

#### ok

```python
def ok(what)
```

Record and print a passing obligation.

**Arguments**:

- `what` - Description of the obligation that held.

<a id="validate.Result.fail"></a>

#### fail

```python
def fail(what, detail, severity="error")
```

Record and print an unmet obligation.

**Arguments**:

- `what` - Description of the obligation.
- `detail` - Why it was not met.
- `severity` - "info" records a warning that never fails the run; any
  other value records a failure.

<a id="validate.Result.warn"></a>

#### warn

```python
def warn(what, detail)
```

Record and print a warning, which never fails the run.

**Arguments**:

- `what` - Description of the obligation.
- `detail` - What deserves attention.

<a id="validate.Result.skip"></a>

#### skip

```python
def skip(what, why)
```

Record and print an obligation that could not be judged.

**Arguments**:

- `what` - Description of the obligation.
- `why` - Reason it was skipped.

<a id="validate.DuckDBEngine"></a>

### DuckDBEngine

```python
class DuckDBEngine()
```

Read-only DuckDB file engine used to check the marts and served GTFS contracts.

<a id="validate.DuckDBEngine.__init__"></a>

#### \_\_init\_\_

```python
def __init__(path)
```

Open a DuckDB file read-only.

**Arguments**:

- `path` - Path to the DuckDB database file.
  

**Raises**:

- `RuntimeError` - If path does not exist or is a directory.

<a id="validate.DuckDBEngine.columns"></a>

#### columns

```python
def columns(table)
```

Look up a table's columns.

**Arguments**:

- `table` - Table name.
  

**Returns**:

  {column name: upper-cased data type}; empty if the table is absent.

<a id="validate.DuckDBEngine.scalar"></a>

#### scalar

```python
def scalar(sql)
```

Run a query and return its first value.

**Arguments**:

- `sql` - A query returning at least one row and column.
  

**Returns**:

  The first column of the first row.

<a id="validate.DuckDBEngine.quote"></a>

#### quote

```python
def quote(ident)
```

Quote an identifier for this engine.

**Arguments**:

- `ident` - Column or table name.
  

**Returns**:

  The name double-quoted, with embedded quotes doubled.

<a id="validate.DuckDBEngine.scope"></a>

#### scope

```python
def scope(table)
```

Return the SQL fragment that stands for the table in a check.

**Arguments**:

- `table` - Table name.
  

**Returns**:

  The quoted table name; DuckDB checks cover the whole table.

<a id="validate.DuckDBEngine.close"></a>

#### close

```python
def close()
```

Close the connection.

<a id="validate.QuestDBEngine"></a>

### QuestDBEngine

```python
class QuestDBEngine()
```

Engine that checks QuestDB over a recent window only.

QuestDB holds ~1e9 rows of append-only history, so validating the whole
table is neither affordable nor meaningful -- the contract describes what the
ingestor is landing NOW, and historical rows predate several of its clauses.
Every check is therefore scoped to a recent window by substituting a bounded
subquery wherever a rule names the object.

Only ever queries QuestDB over HTTP (/exec); it never writes.

<a id="validate.QuestDBEngine.__init__"></a>

#### \_\_init\_\_

```python
def __init__(url, window_minutes=5)
```

Point the engine at a QuestDB HTTP endpoint.

**Arguments**:

- `url` - QuestDB HTTP base URL.
- `window_minutes` - Recent window, in minutes, every check is scoped to.

<a id="validate.QuestDBEngine.columns"></a>

#### columns

```python
def columns(table)
```

Look up a table's columns.

**Arguments**:

- `table` - Table name.
  

**Returns**:

  {column name: upper-cased QuestDB type}.
  

**Raises**:

- `RuntimeError` - If QuestDB reports an error, for example a missing table.

<a id="validate.QuestDBEngine.scalar"></a>

#### scalar

```python
def scalar(sql)
```

Run a query and return its first value.

**Arguments**:

- `sql` - A query returning at least one row and column.
  

**Returns**:

  The first column of the first row.
  

**Raises**:

- `RuntimeError` - If QuestDB reports an error.

<a id="validate.QuestDBEngine.quote"></a>

#### quote

```python
def quote(ident)
```

Return an identifier for this engine.

**Arguments**:

- `ident` - Column or table name.
  

**Returns**:

  The name unchanged; QuestDB identifiers are not quoted here.

<a id="validate.QuestDBEngine.scope"></a>

#### scope

```python
def scope(table)
```

Return the SQL fragment that stands for the table in a check.

**Arguments**:

- `table` - Table name.
  

**Returns**:

  A subquery restricting the table to the recent window.

<a id="validate.QuestDBEngine.close"></a>

#### close

```python
def close()
```

Nothing to release; QuestDB is queried statelessly over HTTP.

<a id="validate.types_compatible"></a>

### types\_compatible

```python
def types_compatible(declared, actual)
```

Judge whether a declared physical type matches the engine's actual type.

**Arguments**:

- `declared` - Physical type declared in the contract, for example "VARCHAR(18)".
- `actual` - Type reported by the engine.
  

**Returns**:

  True if they are equal, equal after dropping a length suffix, or listed
  as aliases in TYPE_ALIASES.

<a id="validate.check_quality"></a>

### check\_quality

```python
def check_quality(engine, res, rule, table, prop=None)
```

Run one ODCS quality rule. Returns nothing; records into res.

**Arguments**:

- `engine` - The engine to evaluate against.
- `res` - Result that receives the pass, failure or skip.
- `rule` - The ODCS quality rule dict.
- `table` - Table (object) the rule belongs to.
- `prop` - Property (column) the rule belongs to, or None for an object rule.

<a id="validate.validate_contract"></a>

### validate\_contract

```python
def validate_contract(path, engines, res)
```

Check one contract's objects, properties and quality rules against live data.

**Arguments**:

- `path` - Path to an ODCS contract file.
- `engines` - Available engines by server name or type ("duckdb", "gtfs-served",
  "custom"); the contract's server picks one, falling back to "duckdb".
- `res` - Result that receives every pass, failure and skip.
  

**Returns**:

  The parsed contract.

<a id="validate.check_generated"></a>

### check\_generated

```python
def check_generated(root, generate=None)
```

Problems (list of str) where committed generated files differ from a fresh regeneration.

Only the modelgen version in the header line is tolerated; any other difference,
a missing file or a stale generated file is a problem. `generate(workdir)` is injectable.

**Arguments**:

- `root` - Repository root holding .modelgen.yml and the committed generated files.
- `generate` - Callable taking a working directory and regenerating into it;
  defaults to running modelgen there.
  

**Returns**:

  One message per problem; empty when everything is in sync.

<a id="validate.main"></a>

### main

```python
def main()
```

Run the validator from the command line.

Reads sys.argv (see the module docstring for the options), connects to the
engines that are available, validates each contract, then the ontology
(ontology_check, which needs no engine), and prints a summary. With
--generated it only checks generated dbt files for drift.

**Returns**:

  Process exit code: 0 if every obligation holds, otherwise 1.

