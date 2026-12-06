# Contracts

`contracts/` holds six
[Open Data Contract Standard v3.2.0](https://bitol-io.github.io/open-data-contract-standard/v3.2.0/)
specs, plus an [ontology](#the-ontology) bound to them:

| Contract | Layer |
|---|---|
| `bus-positions.odcs.yaml` | Raw ingest table (QuestDB) |
| `bus-positions-extract.odcs.yaml` | Parquet extract dbt reads |
| `bus-cdp.odcs.yaml` | Staging models |
| `bus-fdp.odcs.yaml` | Intermediate models, incl. the two history tables |
| `bus-marts.odcs.yaml` | Marts the API reads |
| `gtfs-timetable.odcs.yaml` | Published timetable |

The CDP and FDP contracts are derived from the dbt SQL (types inferred, each
column's upstream `consumes` recorded) and are not enforced by dbt yet. Validate
against live data with:

```bash
python contracts/validate.py
```

Exit code 0 means every schema, key, and quality rule holds; 1 gates a
build or a PR. `contracts/validate.py --marts /path/to/candidate.duckdb`
checks a not-yet-published marts file, which is how a rebuild could be
gated before `dbt/build.sh` moves it into place.

## Checks around the contracts

- **Validation** (`contracts/validate.py`): every declared object and property
  exists with a compatible type, required properties are non-null, declared keys
  are unique, every quality rule holds, and the
  [ontology check](#what-the-check-proves) passes. `info`-severity and `text`
  rules are reported, never failed.
- **Policy gate** (`contracts/policy.py`, CI step "Contract change policy"):
  compares each changed contract with its `origin/main` version. Fails on a
  breaking change without a major version bump (column removal, `logicalType` or
  `physicalType` change, `required` loosened true to false, `primaryKey` dropped
  or its position changed, an enum value removed; widening an enum or tightening
  `required` is not flagged), a whole contract file deleted relative to `origin/main`
  (CI step "deleted contracts"), a removal without a `sunset` or
  before its sunset date, a column removed while compiled SQL still reads it
  (a second CI step, "Contract change policy (compiled readers)", scans
  `dbt compile` output with sqlglot and names the reader), and a new column
  on an existing table without a valid `backfill` (`derive`, `null-before`,
  `replay`); the columns of a brand-new table are exempt, since they have no
  history. `sunset`,
  `backfill` and `consumes` are `customProperties` on the contract.
- **Generated-file drift gate** (CI step "Generated files in sync"): runs
  `modelgen check --from-contract --diff`, falling back to
  `python3 contracts/validate.py --generated`, which regenerates the dbt sources,
  schema yml and singular tests and fails if a committed generated file differs.
  A difference in the version header alone passes. Never hand-edit a generated
  file; change the contract and regenerate.
- **Avro schema drift gate** (`contracts/avsc.py`, CI step "Avro schema in sync"):
  the stream's Avro schema, `contracts/bus-positions.avsc`, is generated from
  `bus-positions.odcs.yaml` and committed. Optional properties become nullable
  fields with a null default; `recorded_at` is required, and the sink-assigned
  `timestamp` is left out. Regenerate with `python3 contracts/avsc.py run`;
  `python3 contracts/avsc.py check` fails with a diff when the file has drifted.
- **SLA checks** (`ops/sla_check.py`): `dbt/build.sh` publishes through
  `sla_check.py publish`, which stamps a `_meta` table (`data_as_of` = the newest
  ping in the extract, `contract_version`) into the staged warehouse before the
  atomic swap, then compares the marts contract's `latency` `slaProperties` with
  that stamp. A breach is reported, never a failed publish; a failure to stamp
  stops the build and the previous marts keep serving.
- **SQL ratchet** (`ops/sql_ratchet.py`): hand-written SQL in models, macros and dbt
  tests must equal `ops/sql_baseline.txt`. Growth fails; a lower count also fails until
  the baseline is lowered with `python3 ops/sql_ratchet.py --update`.

See [ADR-0011](adr/0011-contract-first-dbt.md) for why.

## `bus-positions.odcs.yaml` — the ingest boundary

**Producer:** `ingestor/ingest.py`. **Consumers:** `dbt/extract.py` and the
Flask API, which both read `bus_positions` directly.

This contract is as much about what the feed does **not** guarantee as
what it does:

- **The feed republishes dead records.** A vehicle that finished for the
  day keeps appearing with its last known position and original
  `RecordedAtTime`. Measured live: 32% of vehicles carry a position over 5
  minutes stale, 29% over 30 minutes, out to a full 24 hours. Consumers
  must judge freshness on `recorded_at`, never on `timestamp` (which is
  only when *this row* was written).
- **Vehicles stay logged onto a finished journey** while starting the
  next, so the aimed times on a row can belong to a working the bus
  completed an hour ago.
- **`bus_id` is not globally unique** — short numeric references like
  `3104` are reused by unrelated operators in different towns.
- **Schedule columns are recent.** `origin_ref`, `dest_aimed_arr`,
  `journey_ref` and others were added on 2026-09-12; every row before that
  has them permanently `NULL`, not merely "sometimes missing".

The contract's one hard quality gate: fewer than 1,000 rows in a poll means
the ingestor has died or the BODS API key has lapsed, not that the country
ran out of buses.

## `bus-marts.odcs.yaml` — the analytics boundary

**Producer:** the `wraith_bus_ingestor` dbt project. **Consumer:** `backend/app.py`,
which opens the file read-only. The API is not allowed to read anything in
`wraith_bus_ingestor.duckdb` that isn't described here — staging and intermediate
models are the producer's private business and may change without notice;
anything in this contract may only change via a version bump.

Six tables (`line_stops` and `line_localities` moved to the GTFS contract
below in 3.0.0; `line_punctuality_summary` joined in 4.1.0 and
`system_punctuality_summary` in 4.2.0, `eta_model_summary` in 4.3.0):

| Table | What it is |
|---|---|
| `eta_models` | Fitted OLS coefficients, one row per grain plus fallback rows — see [Bus Platform](bus-platform.md#the-eta-model) |
| `line_punctuality` | Observed delay distribution per Line (operator, line) and grain |
| `line_punctuality_summary` | One row per Line (operator, line): journeys, on-time journeys, median and p90 over its own journeys; shipped to QuestDB for the worst-lines list |
| `system_punctuality_summary` | One row for the whole system: journeys, on-time journeys, median and p90 over every journey at once; shipped to QuestDB for the headline figures |
| `eta_model_summary` | One row of ETA model fit over the real per-Operator-Line models (rollup rows excluded): average r2, % weak fit, average speed, model count; shipped to QuestDB for the model-fit panels |
| `localities` | Locality gazetteer powering `/search` |

Key quality rules: `eta_models` must have >500 rows and no duplicate
`(operator, line, direction, day_type, hour_band)` keys (the API takes the
first hit on a lookup, so a duplicate makes the answer arbitrary); the
global fallback row (`operator='*', line='*', direction='*', day_type='*',
hour_band='*'`) must exist exactly once, since it's the last rung of the
API's fallback chain, and no other row has operator `'*'` (ADR-0015); and every fitted grain's implied speed must fall in a
plausible range, so a regression bug can't silently publish a
mathematically-valid but physically-absurd prediction.

The contract's `limitations` section calls out what's structural, not
fixable in this layer: `line` is a published number, not a unique route
(the same "88" exists in unrelated towns); day classification has no
concept of bank holidays; the fitted window has a real gap (2026-08-28 to
08-30, a feed outage).

## `gtfs-timetable.odcs.yaml` — the timetable boundary

**Producer:** `gtfs/fetch.py`, weekly. **Consumer:** `backend/gtfs.py`, which
opens the file read-only **per query** and never holds it. Added in ADR-0008 to
replace the two marts that used to infer routes from pings.

| Table | What it is |
|---|---|
| `naptan_stops` | Every NaPTAN stop, national (London included); places a bus's origin and destination |
| `gtfs_route_patterns` | Each distinct stop sequence of a line, with `trip_share` |
| `gtfs_route_stops` | The ordered stops of each pattern, with scheduled seconds from the first |
| `gtfs_line_alias` | Reviewed live-label to timetable-label aliases (learned rows only if hand-accepted) |
| `gtfs_lines` | One row per Line (Operator + Line number), taken from the patterns |
| `gtfs_line_resolved` | Each live spelling of a Line mapped to its timetable Line: every Line to itself, plus the Line aliases (#145) |
| `gtfs_line_localities` | Which Lines (Operator + Line number) call in which localities; the join behind `/search` |

The structural limit is in the contract's `limitations`: **BODS GTFS has no TfL**,
so London has stop positions but no route, next stop or line search. The
nightly build does not validate this contract (a problem in a weekly-refreshed
file must never block a marts publish); run
`contracts/validate.py --gtfs <file>` to gate a refresh by hand.

## The ontology

The contracts say what the **columns** are; the ontology says what the
**things** are. It is written in
[Apache Ossie](https://github.com/apache/ossie), pinned to
`e53fda3c61ebe1bfb169e2c341529426fb348ee7` (ontology `0.3.0.dev0`), and is
read-only: it declares no actions. Why it is laid out this way:
[ADR-0013](adr/0013-ontology-moves-to-apache-ossie-with-a-local-sidecar.md).

| File | Holds |
|---|---|
| `ontology.ossie.yaml` | Concepts (entities and value types), relationships, derivations, descriptions |
| `mapping.ossie.yaml` | Which dataset field populates each concept and relationship |
| `metrics.ossie.yaml` | The Ossie semantic model: datasets and fields over contract columns, joins, metrics |
| `ontology.sidecar.yaml` | What Ossie has no place for |

A binding is a chain: concept, mapping, dataset field, contract column.

**Entities** are `Vehicle`, `Journey`, `Line`, `Operator`, `Stop`, `LineStop`,
`Locality`, `TravelTimeModel` and `PunctualityProfile`. Each names the
relationships that identify it. **Value types** such as `AtcoCode`,
`ServiceNumber` or `RagStatus` are declared once, with any allowed values or
pattern. **Links** are relationships between entities: `ManyToOne`, `OneToOne`,
or no multiplicity (`lineServesLocality` is many-to-many; `vehicleWorking` is
derived and can match several journeys). Declared multiplicities are not
counted against live data.

The **sidecar** holds:

- `functions`: where a computed value comes from (`path::symbol`) and which
  relationships it computes. `rateVehicle` and `predictArrival` deliberately
  share `backend/app.py::predict`.
- `enums`: plain value lists for agent consumers, repeating the `IN`
  constraints.
- `row_grain`: concepts whose identifier must be the contract's primary key.
- `display_unread`: display names, icons and render hints. Nothing reads them
  yet; they are kept for agent queries and a possible UI.

### What the check proves

`contracts/ontology_check.py` runs as part of `contracts/validate.py`
(`--no-ontology` turns it off). It reads YAML only, so it runs in full in CI
with no database; a missing file fails it. With `--contract`, only bindings into
the named contracts are judged: the rest are reported as skipped, and the other
contract files are not opened. It fails when:

- a file has a key the pinned schema does not allow, a duplicate name, or a
  mapping reference that does not name the file it was given;
- any step of the binding chain does not resolve, including the datasets,
  fields, joins and metrics of the semantic model;
- a dataset, or a field of one, is used by no mapping and no join (a lookup
  dataset such as `LineSpelling` is read by joins alone);
- a join does not land on the full primary key of its target, so it could
  match several rows (a join on half of `Line`'s key);
- an entity has no identifier or objects, an entity or relationship has no
  description, or a relationship is neither mapped, derived nor computed;
- a value type is not built on a base type, or has a constraint other than
  `IN (...)` or `REGEXP_LIKE(...)`, or `requires` appears anywhere else;
- a concept extends an unknown one;
- a value type does not fit its column's type (an explicit `CAST` in the mapping
  excuses it), a contract example misses a pattern, or an `IN` list differs from
  the contract's enum;
- a one-to-many link is declared from the one side, or one mapping reads more
  than one dataset;
- a derivation names no dotted concept path, or one that does not resolve (the
  rest of the expression is not parsed);
- a contract file is not shaped as the check reads it;
- a `row_grain` identifier differs from the contract's primary key;
- the sidecar names something that does not exist, a function pointer has no
  such file or top-level def or class, or an enum list differs from its
  constraint.

Nullability is not declared in the ontology: the check reads it from the
contracts and warns where an identifier reads an optional column, because a row
with a null there forms no object.
