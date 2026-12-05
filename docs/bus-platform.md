# Bus Platform

The pipeline from live vehicle GPS pings to a working ETA prediction, in
four stages.

```
BODS SIRI-VM feed (polled every 60s, GB mainland bbox)
  ↓  ingestor/ingest.py
QuestDB  —  bus_positions (append-only, partitioned by day)
  ↓  dbt/build.sh, nightly at 03:00
DuckDB marts  —  wraith_bus_ingestor.duckdb (staging → intermediate → marts)
  ↓  backend/app.py, opened read-only, reloaded on mtime change
Flask API  →  MapLibre map on slaycoach.quest/bus-map/
```

## Ingest: `ingestor/ingest.py`

Polls the DfT Bus Open Data Service (BODS) SIRI-VM AVL feed every 60
seconds, bounded to a bounding box covering mainland Great Britain
(`-6.3,49.9,1.8,58.75`). The bbox is rectangular, so it can't carve out
Northern Ireland, the Isle of Man or the Channel Islands as enclaves — but
it does exclude Orkney, Shetland, the Outer Hebrides and the Scillies, at a
measured cost of 0.5% of the feed (129 of 24,536 vehicles GB-wide, all
excluded islands combined). Northern Ireland, Man and the Channel Islands
aren't in BODS regardless, so nothing is lost there.

Each `VehicleActivity` in the SIRI XML becomes one Influx Line Protocol
line written to QuestDB's `/write` endpoint. Vehicle reference and line
number become low-cardinality ILP tags (SYMBOL columns); everything else —
position, bearing, journey/origin/destination refs, aimed times — becomes a
field. The ingestor writes best-effort: a `VehicleActivity` that fails to
parse is skipped, not fatal to the poll.

The feed itself is considerably less trustworthy than it looks — see
[Contracts](contracts.md) for what it does and does not guarantee.

## Storage: QuestDB, 3 days hot

`bus_positions` is an append-only QuestDB table, partitioned by day. Hot
retention is 3 days (`RETENTION_DAYS` in `.env`, ADR-0010); anything older is moved,
not deleted — see [Operations](operations.md#archiving-not-deleting) for
how `archiver/archive.py` does that.

## Transform: dbt, staging → intermediate → marts

`dbt/` is a DuckDB-backed dbt project laid out in the conventional three
layers, each doing exactly one job:

- **`models/staging/`** — one model per source, organised by source system,
  views. Rename, cast, and per-row derivation only; no joins, no business
  logic. `staging/bods/stg_bods__vehicle_pings` drops physically impossible
  rows and derives local-time bands; `staging/naptan/stg_naptan__stops`
  decides once what counts as a bus stop.
- **`models/intermediate/`** — the actual work, five models:
    - `int_pings_segmented_to_journeys` — cuts each vehicle's endless ping
      stream into individual journeys, breaking on 120 km/h speed jumps (a
      bus_id collision, since a real bus can't do that) and on layovers
      (under 500 m of movement in 9 minutes, since parked buses keep
      transmitting).
    - `int_journeys_shaped_and_directed` — one row per journey; drops
      journeys cut off by a data-coverage edge; carries the feed's
      direction (see below).
    - `int_pings_measured_to_journey_end` — the ETA model's training set:
      for every ping, how far and how long is left in its journey.
    - `int_eta_daily_stats` — the training set reduced to one row of
      sufficient statistics per cell per day, kept for `history_days` (8)
      however long the pings themselves are kept (ADR-0010).
    - `int_journey_delays` — one row per journey `line_punctuality` can
      use, kept the same way.

  `int_pings_segmented_to_journeys` is materialized as an **incremental
  table**, not a view: the downstream models scan the journeys table, and
  recomputing window functions over the full retention window every run would
  dominate the build. Each run reprocesses only the trailing ~2 days;
  `FULL_REFRESH=1` forces it to rebuild from `data/` (see
  [Operations](operations.md)). The two history models are incremental
  too, and a plain `FULL_REFRESH=1` leaves them alone: only a replay
  rebuilds them. Stop matching and stop sequences are no longer
  built here: ADR-0008 replaced them with the published GTFS timetable, read by
  the API from `gtfs.duckdb` (`contracts/gtfs-timetable.odcs.yaml`).
- **`models/marts/`** — five tables, frozen by `contracts/bus-marts.odcs.yaml`,
  read by the Flask API and the punctuality publisher: `eta_models`, `line_punctuality`, `line_punctuality_summary`, `system_punctuality_summary`, `localities`. Named as plain entities rather than
  `mart_*`-prefixed, per dbt's own structure guide. Real tables, not
  views — a long-lived Flask process reads them over a read-only handle.

### Direction comes straight from the feed

`int_journeys_shaped_and_directed` used to infer direction two ways when the
feed's `DirectionRef` was NULL (true of almost every row before 2026-09-12):
linear routes split on the journey's first-to-last compass bearing against
the line's modal bearing; circular routes (median `straight_km / path_km`
below 0.35) split on the sign of the enclosed area (shoelace formula). Retired
2026-09-23 (`docs/ROADMAP.md` 1.2.0) once measurement showed why it should be:
the feed now tags 68.1% of journeys, and where both existed the heuristic
disagreed with it 53.9% of the time -- chance level, because its
inbound/outbound split was never tied to the feed's own convention, and the
feed already reports `clockwise`/`anticlockwise` directly for loops anyway.
`direction` is now `feed_direction`, unmodified; NULL where the feed didn't
tag a journey, which nothing downstream requires non-null.

### The grid trick for stop matching

Matching ~13M pings against ~344k stops within 120 m is a 4.5×10¹² distance
calculation as a naive cross join — not slow, impossible. Instead, both
pings and stops are binned onto a fixed grid (`floor(lat*500), floor(lon*500)`,
~0.002° cells), each stop is replicated into its own cell plus its eight
neighbours, and pings join to that on the integer cell pair — a hash join,
linear in size. Haversine distance is only computed on the handful of
candidates that survive. Cell size and match radius are chosen together: a
0.002° cell is ~222m N–S and ~131m E–W at UK latitudes, so a ping at the
very edge of its cell still has a full neighbouring cell of guaranteed
coverage. Result: ~6.1M matches in about 20 seconds, median match distance
30m.

## The ETA model

One ordinary-least-squares regression per `(operator, line, direction,
day_type, hour_band)` grain, fitted in SQL — no Python, no serialized model
artifact, no training/serving skew. DuckDB's `regr_*` aggregates reduce each
day's pings to six sufficient statistics per cell (`int_eta_daily_stats`),
and `eta_models` pools eight days of them into the same fit the raw pings
would give, to rounding (ADR-0010):

```
remaining_secs = intercept_s + slope_s_per_km × remaining_km
```

`slope_s_per_km` is the service's pace; `3600 / slope` gives its mean speed
in km/h. Fitted per-grain because pace genuinely varies by all four axes —
e.g. the 192 outbound averages 14.7 km/h in the morning peak against
19.2 km/h at night, and pooling those would predict neither well.

Grains with too few observations fall back through eleven progressively
coarser rungs, ending at a global network-average row that is always
present. The operator-specific rungs only exist where operator is not
null, so every pre-2026-09-12 ping can only ever feed the `'*'`-operator
half of the chain — the original six-rung version this table used to be
in full:

```
(operator, line, direction, day_type, hour_band)   this operator, the real thing
(operator, line, direction, day_type, '*')
(operator, line, direction, '*',      hour_band)
(operator, line, direction, '*',      '*')
(operator, line, '*',       '*',      '*')
('*',      line, direction, day_type, hour_band)
('*',      line, direction, day_type, '*')
('*',      line, direction, '*',      hour_band)
('*',      line, direction, '*',      '*')
('*',      line, '*',       '*',      '*')
('*',      '*',  '*',       '*',      '*')         always present
```

Every fallback is refitted at that width from the pooled statistics,
never averaged from finer rows — averaging slopes would weight a
300-observation grain the same as a 300,000-observation one. A grain
publishes only with ≥200 observations, a positive slope, and an implied
speed between 3–90 km/h; a grain that fails the guard is simply omitted so
the lookup falls through.

## Serving: `backend/app.py`

A Flask API with five routes:

| Route | Purpose |
|---|---|
| `GET /buses` | Live vehicle positions as GeoJSON, filtered to positions under 10 minutes old |
| `GET /bus/<bus_id>` | Detail for one vehicle: position, model grain used, predicted arrival |
| `GET /route` | Stop sequence, geometry and live buses for one line |
| `GET /search` | Locality search against `localities` |
| `GET /model-info` | Marts freshness, model coverage, and any degraded-state note |

The marts are optional by design: if `wraith_bus_ingestor.duckdb` is missing,
mid-rewrite, or a table inside it is absent, the API still answers — with
`"unknown"` status and null predictions — rather than 500ing. See
[Operations](operations.md#the-api-never-needs-a-restart) for how it
notices a rebuild without being restarted.

The feed's own unreliability leaks all the way to this layer: a vehicle
whose most recent position (`recorded_at`) is stale is dropped from
`/buses` even though the record itself just arrived, and a schedule
(`dest_aimed_arr`) more than 3 hours in the past or 12 hours in the future
is treated as untrusted rather than used to compute a delay.
