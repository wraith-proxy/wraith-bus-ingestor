[![Documentation](https://img.shields.io/badge/docs-live-brightgreen)](https://www.thomaspeoples.com/gitea-repos/wraith-bus-ingestor/)
![Coverage](https://www.thomaspeoples.com/gitea-repos/wraith-bus-ingestor/coverage.svg)

# 👻 wraith-bus-ingestor
### *Live UK Bus Tracking for the Ghost Stack*

**wraith-bus-ingestor** is a live UK bus tracking data platform, running
end to end on a home NAS: a BODS SIRI-VM feed polled every 60 seconds,
landed in QuestDB, turned into DuckDB marts by a nightly dbt build, and
served by a Flask API. Extracted out of `ghost-site` (which now holds only
the nginx front door and the static sites) into its own repo, with full
history preserved.

The map that consumes this API — `www/slaycoach/bus-map/` — lives in
`ghost-site`; the two repos share a Docker network (`ghost-net`), not a
directory.

---

## 🌐 The Data Flow

```
BODS SIRI-VM feed (every 60s, mainland GB bbox)
  ↓ [ingestor container]
QuestDB (time-series, ILP)
  ├─ Live table: bus_positions (append-only, partitioned by day)
  └─ Retention: 3 days hot on SSD, older days exported to Parquet on a separate drive
  ↓ [dbt/build.sh, nightly 03:00 via systemd timer]
dbt models (DuckDB)
  ├─ Staging: one model per source system (bods/, naptan/), views
  ├─ Intermediate: journey cuts, direction inference, remaining distance
  └─ Marts: three frozen tables (eta_models, line_punctuality, localities)
  ↓
Flask API (read-only handle to wraith_bus_ingestor.duckdb, plus the GTFS timetable
           gtfs.duckdb -- routes, next stops and line search come from the published timetable).
           Full OpenAPI/Swagger docs at /api/docs, generated from the route
           decorators themselves (backend/schemas.py) so they can't drift.
  ├─ GET /buses              — live vehicle positions as GeoJSON, < 10 min old
  ├─ GET /bus/<bus_id>       — one vehicle: position, model grain used, predicted arrival
  ├─ GET /route              — stop sequence, geometry and live buses for one line
  ├─ GET /search             — locality search
  ├─ GET /model-info         — marts freshness, model coverage, degraded-state note
  ├─ GET /metrics/summary    — the dashboard's headline numbers
  └─ GET /metrics/punctuality — system-wide on-time %, model fit, worst Lines (operator + line)
  ↓
MapLibre map on slaycoach.quest/bus-map/ (in ghost-site)
```

### Why the build matters

The dbt build is split across three files by design:

- **`wraith_bus_ingestor_build.duckdb`** — persistent incremental warehouse. The
  one expensive model (`int_pings_segmented_to_journeys`) is incremental; it
  takes the fast path only when this file already exists. Deleted before each
  run, it silently became "full rebuild every time" (about an hour).
  Persisting it across runs is what makes the nightly a matter of minutes
  ([ADR-0009](docs/adr/0009-fast-nightly-build.md) has the measurements).
  It also holds the only copy of the ETA and punctuality history
  (`int_eta_daily_stats`, `int_journey_delays`), daily summaries meant to
  outlive the raw pings, so nothing deletes it any more, `FULL_REFRESH=1`
  included ([ADR-0010](docs/adr/0010-eta-from-daily-statistics-and-3-day-hot-window.md)).
- **`wraith_bus_ingestor_staged.duckdb`** — fresh per-run throwaway where the three
  marts are copied after `dbt test` and the contract gate both pass.
- **`wraith_bus_ingestor.duckdb`** — the published file the API opens read-only. Only
  `mv`d into place after both gates pass, so a bad build leaves the
  previous good marts serving instead of replacing them with something
  known to be wrong.

DuckDB holds an exclusive lock for the entire build. Moving the served file
avoids `Conflicting lock` errors and every bus on the map going grey while
the rebuild runs.

The build also runs at low priority (`nice -n 15`) because DuckDB will
steal every core it can get. Unconstrained, it drove load past 10 on a
6-core box and broke the API's response times.

### The ETA Model

One regression per `(operator, line, direction, day_type, hour_band)` grain:

```
remaining_secs = intercept_s + slope_s_per_km × remaining_km
```

The slope is the service's pace (seconds per km); invert it to get mean
speed. Fitted per-grain because the 192 outbound runs 14.7 km/h in the
morning peak and 19.2 km/h at night; pooling would predict neither.

Thin grains fall back through nine progressively coarser rungs — drop
band, drop day pattern, drop direction, then widen from the Line to all of
its Operator's Lines, ending at the network average. A fallback never mixes
Operators until that last row. Every fallback is
refitted at that width, not averaged from finer rows: the nightly keeps
per-day sufficient statistics and pools them, which gives the fit the raw
pings would, to rounding ([ADR-0010](docs/adr/0010-eta-from-daily-statistics-and-3-day-hot-window.md)).

See [`dbt/README.md`](dbt/README.md) for the hard parts (direction inference
from bearing, detecting journeys cut mid-stream, stop sequence limitations,
stale distance chords, etc.).

## 📜 Data Contracts and Ontology

The boundary between the ingestor and everything downstream is documented
in `contracts/bus-positions.odcs.yaml` — an Open Data Contract Standard
spec that names what the SIRI-VM feed guarantees (and deliberately does
not — stale records are republished, bus IDs are not globally unique,
aimed times may be stale, etc.).

The marts contract is in `contracts/bus-marts.odcs.yaml`. The ontology in
`contracts/ontology.ossie.yaml` (Apache Ossie, with its mapping and local
sidecar) names the semantic types (`AtcoCode`, `ServiceNumber`, `Direction`,
`HourBand`, etc.). Run `uv run python contracts/validate.py` to check it has
not drifted from the contracts.

## 🚀 Quickstart

```bash
git clone https://git.thomaspeoples.com/thomaspeoples/wraith-bus-ingestor.git
cd wraith-bus-ingestor
./bin/setup.sh              # uv sync + pre-commit install

# ghost-net must already exist -- bring ghost-site up first
docker compose up -d

docker logs -f ingestor     # polling BODS
docker logs -f archiver     # runs once daily, exports old days to Parquet
docker logs -f api          # Flask API startup

# Rebuild the dbt warehouse (~5 min once the incremental warehouse is warm,
# runs nightly at 03:00 via host systemd timer -- see docs/operations.md)
cd dbt
./build.sh                  # extract from QuestDB, build, test, validate contracts, publish

SKIP_EXTRACT=1 ./build.sh   # reuse the parquet already in data/, skip the QuestDB pull
FULL_REFRESH=1 ./build.sh   # dbt run --full-refresh (schema change, suspected drift); history tables kept
```

### Publishing dbt docs

`docs/dbt/index.html` is generated locally, against real live data, and
committed -- it is NOT built in CI. The runner has neither QuestDB nor the
NaPTAN register, so its own catalog would be sparse; CI just publishes
whatever's already committed and only falls back to generating a
placeholder if the file is missing entirely.

After a real dbt build, whenever you want the published catalog stats
refreshed:

```bash
uv run poe docs-dbt        # regenerates docs/dbt/index.html from dbt/target/
git add docs/dbt/index.html
git commit
```

## 🗂️ Layout

```
.
├── docker-compose.yml   — services: db (QuestDB), api, osrm, archiver, ingestor, tiles
│                          joins ghost-net as external -- see docs/architecture.md
├── backend/             — Flask API
├── dbt/                 — data warehouse (staging/bods, staging/naptan, intermediate, marts)
├── ingestor/            — BODS SIRI-VM → QuestDB poller
├── archiver/            — retention: export old days to Parquet on the archive drive, then drop
├── contracts/           — ODCS data contracts + ontology
│
│                        untracked, 29GB, written by the containers:
├── questdb_data/        — live QuestDB store (19G, owned by uid 10001)
├── maps/                — basemap pmtiles served by tiles (2.1G)
└── osrm_data/           — OSM extract + built routing graph (8.3G, + build.sh)
```

## 🧩 The Hard Decisions Baked In

**Days are archived, not deleted.** QuestDB's native `SET TTL` drops
data outright; this keeps 3 days hot on fast SSD (`RETENTION_DAYS`, cut
from 22 to 8 on 2026-09-14 — see `docs/ROADMAP.md` 1.0.0 — and to 3 by
`docs/adr/0010`) and exports older
days to Parquet on a separate drive, verified row for row before the live
copy is dropped (`docs/adr/0007`). The archive is self-describing and can be
queried in place with DuckDB.

**Direction comes straight from the feed.** `int_journeys_shaped_and_directed`
used to infer it (compass bearing on linear routes, signed area on circular
ones) whenever the feed's `DirectionRef` was NULL, which was true of almost
every historical row. Retired 2026-09-23 (`docs/ROADMAP.md` 1.2.0): measured
against the build warehouse, the feed now tags 68.1% of journeys, and where
both existed the heuristic disagreed with it 53.9% of the time -- chance
level, since its inbound/outbound split was never tied to the feed's own
convention. `direction` is now `feed_direction`, unmodified; NULL on the rest.

**Journeys are cut by speed and movement, not time gaps.** Bus engines keep
sending position pings while parked at the terminus every three minutes, so
a "20 minutes with no pings" rule never fires.
`int_pings_segmented_to_journeys` breaks on 120 km/h crossings (physical
impossibility — a bus cannot do that but a bus_id collision can) and on
layovers (less than 500 m in nine minutes). This gets loop-back journeys
from 60% down to 16%.

**Stop sequences are not gospel.** They are measured as 6-9x inflated on a
coherent line and 200-480x on a number reused across towns, before
`operator` joined the grain (which fixes cause 1 for post-2026-09-12 data).
The contract documents this; the API consumer is warned not to trust them
as a next-stop oracle.

**Stationary time is trimmed.** The first and last pings of a journey are
often the bus sitting still at the stand. Trimming them moved the
regression's r² from 0.52 to 0.69.

## 🔒 Security Posture

* **No public ingress:** `api`, `osrm`, `archiver` and `ingestor` are reachable only from inside `ghost-net`; only `tiles` and `db` expose host ports, both configurable in `.env`.
* **Secrets stay in `.env`:** the BODS API key and QuestDB credentials are never committed; `.env.example` documents the shape.
* **Contract-gated publish:** `build.sh` refuses to publish new marts if `contracts/validate.py` finds a violation — a broken contract leaves the previous good marts serving.

## License

MIT. See LICENSE.

---

<div align="center">
<sub><i>"Sovereignty is found in the Source."</i></sub>
</div>
