# Contracts

`contracts/` holds six
[Open Data Contract Standard v3.2.0](https://bitol-io.github.io/open-data-contract-standard/v3.2.0/)
specs, plus a Foundry-style ontology layered over them:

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
  are unique, every quality rule holds, and the ontology's bindings, link
  `through` joins and primary keys agree with the contracts. `info`-severity and
  `text` rules are reported, never failed.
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

Three tables (since 3.0.0; `line_stops` and `line_localities` moved to the
GTFS contract below):

| Table | What it is |
|---|---|
| `eta_models` | Fitted OLS coefficients, one row per grain plus fallback rows — see [Bus Platform](bus-platform.md#the-eta-model) |
| `line_punctuality` | Observed delay distribution per line/grain |
| `localities` | Locality gazetteer powering `/search` |

Key quality rules: `eta_models` must have >500 rows and no duplicate
`(operator, line, direction, day_type, hour_band)` keys (the API takes the
first hit on a lookup, so a duplicate makes the answer arbitrary); the
global fallback row (`operator='*', line='*', direction='*', day_type='*',
hour_band='*'`) must exist exactly once, since it's the last rung of the
API's fallback chain; and every fitted grain's implied speed must fall in a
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
| `gtfs_line_localities` | Which lines call in which localities; the join behind `/search` |

The structural limit is in the contract's `limitations`: **BODS GTFS has no TfL**,
so London has stop positions but no route, next stop or line search. The
nightly build does not validate this contract (a problem in a weekly-refreshed
file must never block a marts publish); run
`contracts/validate.py --gtfs <file>` to gate a refresh by hand.

## `wraith-bus-ingestor.ontology.yaml` — the semantic layer

Modelled the way Palantir Foundry structures an ontology — shared value
types, object types with a primary key and title property, typed link
types with explicit cardinality — because there's no open standard for
this the way ODCS covers the contract layer itself. Every ontology property
binds to a contract + schema object + property, so `validate.py` can prove
the ontology hasn't drifted from the data it describes.

**Value types** — semantic primitives declared once so a concept can't be
typed two different ways in two different places: `AtcoCode` (NaPTAN stop
ID, pattern-constrained), `ServiceNumber` (deliberately *not* a route
identifier — the same number is reused across towns), `LocalityNorm`,
`Direction`, `DayType`, `HourBand`, `RagStatus`, `DelaySeconds`,
`EpochMillis`.

**Object types** — the things in this domain: `Vehicle`, `Journey`,
`Line`, `Operator`, `Stop`, `LineStop`, `Locality`, `TravelTimeModel`,
`PunctualityProfile`. Each carries a primary key and binds every property
back to a contract column.

**Link types** — typed relationships with real cardinality, e.g.
`vehicleOperatedBy` (many vehicles to one operator), `vehicleWorking` (a
vehicle to the journey it's currently running), `journeyOnLine`,
`journeyStartsAt`. This is what turns "a table with a `line` column" into
"a Journey runs on exactly one Line" — a claim `validate.py` can check
against the actual data, not just assert in prose.

**Display metadata is kept on purpose.** The ontology serves an MCP for agent
queries, and a UI may follow. `pluralDisplayName`, `icon`, `renderHints`,
`displayName`, `reverseDisplayName` and `unit` are therefore deliberately kept
even though no code in this repo reads them today.

**Function pointers are validated.** Each `functions[].implementation`
(`path::symbol`) must name a real file and a top-level def or class in it;
`validate_ontology` fails otherwise. `rateVehicle` and `predictArrival`
deliberately share `backend/app.py::predict`.

The contracts say what the **columns** are; the ontology says what the
**things** are.
