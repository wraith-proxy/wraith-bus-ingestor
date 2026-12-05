# Operations

## The nightly rebuild

Two host units, installed by the owner with `sudo ops/install_event_trigger.sh`
(stage echoes, log in `ops/logs/`), which also disables the old build timer:

1. `wraith-bus-extract.{timer,service}` at **03:00** runs `dbt/extract.py`, then
   `ops/ready_gate.py`, which writes the marker `dbt/data/.extract_ready` only
   when the extract meets its contract.
2. `wraith-bus-extract.path` (`PathExists=` that marker) starts
   `wraith-bus-build.service`, which keeps its `MemoryMax`, window and failure
   hook. Its first `ExecStartPre` deletes the marker, so a failing build cannot
   retrigger itself. It sets `SKIP_EXTRACT=1` (the extract already ran).

For a fresh run by hand, start `wraith-bus-extract.service`, not the build unit:
`sudo systemctl start wraith-bus-build.service` sets `SKIP_EXTRACT=1` and silently
reuses whatever is already in `dbt/data/`. Stale input shows up as an `SLA breach`
line in `build.log` (from `ops/sla_check.py`); the build stops and the previous
marts keep serving.

The timer and the path unit are never both enabled for the build. Alerts: no
successful build row in 25.5 hours is the non-paging "waiting on the
extract" rule; a failed build is a warning; only `marts state not ok` (the API
cannot serve) pages.

```
sudo systemctl status wraith-bus-extract.timer wraith-bus-extract.path
sudo systemctl list-timers wraith-bus-extract.timer
journalctl -u wraith-bus-extract.service -u wraith-bus-build.service
```

(History: the build ran from `wraith-bus-build.timer` at 03:00 until this change;
the unit auto-stops `ghost-osrm`/`ghost-backend`/`ghost-tiles` for the window and
restarts them after, which the old cron entry never did.)

A run does four things in order: extract each of the last `EXTRACT_DAYS`
(default 4) of `bus_positions` that has no `data/bus_positions_<day>.done`
marker yet out of QuestDB into `data/*.parquet`, `dbt run`
every model into a scratch warehouse, `dbt test` the result, and — only if
the tests pass — publish the five marts into `wraith_bus_ingestor.duckdb`, the file
the API reads. A failed test run leaves the previous night's marts serving
rather than replacing them with something known to be wrong.

The whole thing runs under `nice -n 15` (and `ionice -c3` where available):
DuckDB will happily take every core on the box, and unconstrained it drove
load past 10 on the same 6-core host that also runs QuestDB, the ingestor
and the API — pushing the API's p50 from 1.3s to 15.6s, long enough for
nginx to start returning 504s. A slower rebuild is an acceptable cost; the
site falling over during it is not.

### The 02:00 precleanup, one hour ahead

`ops/systemd/wraith-bus-precleanup.{service,timer}`, added 2026-09-18,
runs `ops/precleanup.sh` an hour before the build: a safety-checked
`swapoff`/`swapon` per swapfile (only attempted if `MemAvailable` actually
covers that file's used bytes, skipped and logged otherwise — see the
script's own comments) plus a dangling-image/unused-build-cache Docker
prune. Closes the swap half of docs/ROADMAP.md's "Known issues" entry —
swap that accumulates during the day never clears on its own, and a tight
host makes the 03:00 build itself more likely to hit its `MemoryMax`
cgroup cap. Every step soft-fails: a skipped or failed reclaim never
blocks the build that follows it.

```
sudo systemctl status wraith-bus-precleanup.timer
journalctl -u wraith-bus-precleanup.service
```

### marts_state, every 5 minutes

`ops/systemd/wraith-marts-state.{service,timer}` (1.16.0, `docs/ROADMAP.md`)
runs `ops/publish_marts_state.py` every 5 minutes: polls the API's own
`GET /api/model-info` and writes one row to QuestDB (`state`, `n_models`),
feeding the "marts state not ok" Grafana rule described below. Not root, not
in the build's stop/start window -- it only does HTTP GET/POST. **Not yet
enabled** (`sudo systemctl enable --now wraith-marts-state.timer`), so it
sits in the same cold-start `health=error` state the other first-run-
dependent rules already document until it has run once.

```
sudo systemctl status wraith-marts-state.timer
journalctl -u wraith-marts-state.service
```

### The three-file handoff

`build.sh` never lets dbt build the file Flask has open. DuckDB holds an
exclusive lock for the whole run, so an earlier version that built in
place made every read-only open from the API fail with `Conflicting lock
is held`, greying out every bus on the map for the run's duration.

Instead:

1. `dbt run` builds into **`wraith_bus_ingestor_build.duckdb`**, a persistent
   scratch warehouse (see below for why it persists).
2. Once `dbt test` passes, the five marts are copied into a fresh
   **`wraith_bus_ingestor_staged.duckdb`**.
3. `wraith_bus_ingestor_staged.duckdb` is `mv`'d over **`wraith_bus_ingestor.duckdb`** — atomic
   within a filesystem, so the API sees either the whole old file or the
   whole new one, never a lock or a partial write.

### The API needs two read-only mounts

`ghost-backend` reads `dbt/` (the marts, at `/models`) **and** the GTFS timetable
directory (`/mnt/<archive>/wraith-bus-ingestor-gtfs`, at `/gtfs`, or `$GTFS_DIR`). If the
GTFS mount or file is missing the API still answers, but with no stop positions: every
bus loses its regression ETA and delay, and `/route` returns no stops. Check with
`docker exec ghost-backend ls /gtfs`. Deploy is unchanged from ADR-0004: `docker compose
build api`, `up -d --force-recreate --no-deps api`, then `docker exec ghost-web nginx -s
reload`. The pre-GTFS image is tagged `wraith-bus-ingestor-api:pre-gtfs`. The first
`/buses` after a restart or a GTFS refresh takes about 4 s; steady state about 2.6 s.
The weekly GTFS refresh timer is not installed, so nothing refreshes the file yet.

### Why the scratch warehouse persists across runs

`wraith_bus_ingestor_build.duckdb` used to be wiped before every run. One of the
models — `int_pings_segmented_to_journeys` — is incremental,
and dbt's `is_incremental()` only takes the fast path when the target
table **already exists**. Wiping the file every run silently turned
"incremental" into "full rebuild every time", which is exactly what
happened until 2026-09-13 and is why fixing a single stale test used to
cost a 20–30 minute rebuild. The file now survives between runs by
default; a normal night reprocesses only the trailing ~2 days for that
model.

Since ADR-0010 the file is also the only place the ETA and punctuality
history lives: `int_eta_daily_stats` and `int_journey_delays` keep daily
summaries for `history_days` (8) however long the raw pings are kept. It is
not backed up. If it is lost, the next run rebuilds the history from the days
still in `data/` and the rest regrows a night at a time (the fallback rungs
keep ETAs sane meanwhile), or a replay from the SATA archive rebuilds it
(below).

### Forcing a full rebuild: `FULL_REFRESH=1`

```bash
cd dbt
FULL_REFRESH=1 ./build.sh
```

Passes `--full-refresh` to `dbt run`, forcing `int_pings_segmented_to_journeys`
to rebuild from the parquet in `data/`. Use this after a schema change to that
model, or if incremental drift is suspected — not routinely, since it's the
slow path the persistence above exists to avoid. Since ADR-0010 it no longer
deletes `wraith_bus_ingestor_build.duckdb`, and it leaves the two history
models, `int_eta_daily_stats` and `int_journey_delays`, alone: they keep
days `data/` may no longer hold, so they set
`full_refresh=var('replay', false)`, which dbt puts ahead of the flag. Only
a replay (below) rebuilds them. To rebuild one of them on purpose without a
replay, drop its table by hand; the next run rebuilds it from the days
`int_pings_segmented_to_journeys` still holds, and anything older is gone. A
full refresh also no longer shrinks the file: dbt builds the new segmentation
table beside the old one, and DuckDB does not shrink a file on `DROP`
(ADR-0010 has the one-off compaction, below).

### One-off: compacting the scratch warehouse, `ops/compact_build_db.sh`

DuckDB never shrinks a file, so `wraith_bus_ingestor_build.duckdb` sits at its
high-water mark (10.7G on 2026-10-25, 40% of the segmentation table deleted
rows). `ops/compact_build_db.sh` copies the three incremental tables
(segmentation trimmed to its last five dates and without `shoelace_term`, and
both history tables, whole) into a fresh file; the probe put the result near
2.8G. Table models and views are not copied, and dbt rebuilds them on the next
run. Run it by hand as your own user, never root, outside 01:30-05:00 UTC:

```bash
ops/compact_build_db.sh --check   # preflight only, writes nothing
ops/compact_build_db.sh           # back up to vault2, build, verify, swap (~10 min)
```

The preflight refuses a build in progress, a process holding the file, too
little space, or a history table missing or under 9 `stats_date`s (a thin
history copied is a thin history kept). Logs go to
`ops/logs/compact-<UTC stamp>/compact.log`. A run that fails before the swap
leaves the old file untouched; a failure after STAGE 1 leaves a stamped ~10G
backup in `$COMPACT_BACKUP_DIR` (on vault2, e.g. `/mnt/vault2/build_db_backup/`) that is safe to delete.

Rollback needs both the backup restored (the `rsync` line it prints) **and**
the pre-PR2 code checked out: the backup still has `shoelace_term` and nine
dates, which PR2's segmentation model fails on. So check PR2 out here only
after the compaction, never before (the working tree at 03:00 is the gate, not
the merge).

Other flags:

```bash
SKIP_EXTRACT=1 ./build.sh   # reuse the parquet already in data/, skip the QuestDB pull
REPLAY=1 ./build.sh         # disable the incremental models' retention post-hooks
                            # and rebuild the two history models from data/
                            # (set by ops/incident.py — see below)
```

### The segmentation window (amended 2026-09-20)

`int_pings_segmented_to_journeys` reads `ping_local_date >= max(this) - 2 days`
and rewrites `>= max(this) - 1 day`. On a `DATE` both are inclusive and `max` is
the previous night's date, so a run reads the three dates around it and rewrites
the newest two, about 27.5 million and 16.4 million rows (it was 40.9 and 27.5
million before 2026-09-20, five dates and four; both counts predate ADR-0014, which
writes each report once, about 47% fewer rows a day). Two consequences to know. Late
data for a date older than that is not re-segmented nightly: when it is suspected
(a backfill, or a restored day) run `FULL_REFRESH=1 ./build.sh` as above, the
slow path that recomputes every date in the window. Since ADR-0010 that reaches
segmentation only: the two history tables keep what they wrote, and only a
replay (`ops/incident.py`, below) rebuilds them. And the rewrite reaches one
date further back than "yesterday" on purpose: in British Summer Time a 03:00 run
sees data only about an hour past the end of the previous local date, so that
date is rewritten again the next night with a full day behind it (ADR-0009
explains the 18.2% truncation this avoids).

### The deterministic-key migration, and what `build.sh` does if it meets old data

`int_pings_segmented_to_journeys` keys vehicles by `(operator, bus_id)` and its
`journey_key` is `<operator>|<bus_id>#<epoch_ms>` since 2026-09-20 (ADR-0009). The
one-off migration was run by hand, supervised, on the night of 2026-09-20: a real
extract, a forced `FULL_REFRESH`, tests, contract gate and publish (measured
timings are in ADR-0009). It should never need to run again, but the guard stays as
a safety net: before the first dbt run, `build.sh` checks the build database and,
if `int_pings_segmented_to_journeys` holds any `journey_key` not matching
`'%|%#%'`, prints "==> legacy journey_key shape detected: forcing FULL_REFRESH=1
(one-off migration)" and rebuilds from cold. A missing file or table, an
already-migrated warehouse, or a preset `FULL_REFRESH=1` leave it alone, and a
warehouse it cannot read (locked, corrupt) prints "!! journey_key migration check
skipped" and does not force.

If you ever need it deliberately (restoring an old warehouse, or rolling the change
back), expect a cold rebuild of the whole window: about an hour on this host, of
which segmentation alone was 44 minutes for 71.9 million rows. Published marts keep
serving if it fails. Rolling the change back is a `git revert` of the model and
extract commits plus one `FULL_REFRESH=1` run, because the old model must not read
new-shape keys and has no detector.

**Dry runs.** `SKIP_EXTRACT=1 ./build.sh` reuses the parquet already in `dbt/data/`.
That is fine once the new extract has run (the files then carry `recorded_at` and
operator-keyed rows). Against parquet written by the OLD extract it still builds
(staging types the missing column `NULL`), but the source tests in
`_wraith_bus_extract_positions__sources.yml` (`columns_match_set`) and the generated
`bus_positions__extract_unique_key` test that pin the column set and the uniqueness key will report the
old shape.

### Test results are recorded, pass or fail

Straight after `dbt test`, `build.sh` runs `publish_run_results.py`, which
reads `dbt/target/run_results.json` and writes two tables into QuestDB over
ILP: **`dbt_test_results`**, a row per test with its status, failure count
and execution time, and **`dbt_build_runs`**, a row per run with the
overall result, elapsed seconds, model count and the passed/failed/warned
test counts. `run_results.json` rather than `build.log` because it is
structured, versioned by dbt, and written even when the run fails.

The ordering in `build.sh` is deliberately awkward. `set -e` would abort
the script the moment `dbt test` returned non-zero — correct for the
publish gate, but it would mean the single most interesting run, the
failing one, was the only one never recorded. So the exit code is captured,
the results are published either way, and the code is re-raised before
anything reaches the marts. Publishing is itself best-effort: a failure
there prints a warning and exits 0, because a dashboard missing a datapoint
is a far smaller problem than a nightly build that dies because its metrics
sink was down.

The effect is that a failed night is now visible on the dashboard and
pages a phone (see below), instead of being a non-zero exit sitting in
`build.log` waiting for somebody to think to open it. Warn-severity test
results and freshness warnings — which never failed the build, and so
previously surfaced nowhere at all — are counted in the same rows.

### Proving a build end to end: `ops/verify_build.sh`

```bash
sudo ops/verify_build.sh --detach   # recommended: prompt returns at once, survives the terminal closing
sudo ops/verify_build.sh            # foreground: blocks ~2.5-3 hours; a dropped SSH session aborts it
ops/verify_build.sh --check         # preflight only (no sudo, stops nothing)
ops/verify_build.sh --dry-run       # the whole flow with fake builds, in seconds
tail -f ops/logs/verify-*/verify.log   # watch a detached run (the newest directory)
```

A clean isolated `dbt run` proved little on 2026-09-18/19: the failures only
showed under the real nightly conditions. This runs **Run 1**, `SKIP_EXTRACT=1
./build.sh` as your user under `time -v` (peak RSS of the biggest process, the
DuckDB one that hits `memory_limit`), then **Run 2**, `systemctl start
wraith-bus-build.service` (the production path after the event-trigger install: it
reuses `dbt/data` rather than extracting; build, test, publish,
under the unit's `MemoryMax`, sampling peak RSS from its cgroup). It stops the
containers the unit stops plus ollama/immich (all restored by a trap however it
exits), reclaims swap first, and afterwards checks the marts were republished,
the build was recorded as a success, the public site answers, and the API's
`marts_state` is `ok`. Everything goes to one log, `ops/logs/verify-<stamp>/
verify.log`, which is also tailed live in the terminal. The public site is dark
for the duration (backend, tiles, grafana stopped). Exit status 0 means safe to
push.

Run 1 uses the same minimal environment systemd gives the unit (`env -i`, no
`~/.local/bin` on PATH, not root's `HOME`), on purpose.

### The build window stops what the build does not need, and restarts it

`wraith-bus-build.service` stops `ghost-osrm`, `ghost-backend`, `ghost-tiles` and
`ghost-grafana` before the build and starts them after (the public site is dark
for the build's ~1h+), and, since 2026-09-19, **ollama and immich** too (~4GB,
only the owner uses them). ollama/immich go through `ops/build_window.sh`, not a
plain `docker stop`/`start` pair, so only containers that run actually stopped
come back: one you had deliberately left off stays off. It records each
container before stopping it, restarts them in reverse order (postgres/redis
before `immich_server`), and refuses to stop anything if it cannot write its
state file (`/run/wraith-bus-build/`, the unit's `RuntimeDirectory`), because
without a record nothing could bring them back. The restart runs when the build
fails too (`ExecStopPost`), and both lines are `-`-prefixed so this can never
fail a build. `ops/verify_build.sh` does the same stopping itself for its
manual Run 1. Changing the unit file needs `sudo cp` to `/etc/systemd/system/`
and `daemon-reload`.

### A failed nightly now alerts within ~10 minutes

`wraith-bus-build.service` runs `ops/record_build_failure.sh` as an `ExecStopPost`.
If the unit did not end in `success` (an OOM in `dbt run`, an extract failure, a
kill), it writes a `failed` row to `dbt_build_runs`, and the existing Grafana rule
"nightly build missing or failed" (`last(result) != 'success'`) notifies ntfy.
Before this, a run that died before dbt published its results recorded nothing:
on 2026-09-20 the 03:00 build failed with a DuckDB OOM and everything looked fine,
because the API kept serving the previous good marts and the rule only fires 26h
after the last success. The next successful build writes its own `success` row,
which resolves the alert. A hard crash of the host itself cannot record anything;
the 26h rule is still the backstop for that.

### GOTCHA: `memory_limit` is a coin flip at the edge, and RSS runs above it

DuckDB's `memory_limit` (`dbt/profiles.yml`) bounds only its own buffer manager.
On this stack the process RSS ran ~4.7GB **above** it (8.69GB RSS at a 4GB limit),
so the limit and the systemd `MemoryMax` (13000M) must be sized together, not
separately. 4GB passed `int_pings_matched_to_stops` (deleted in ADR-0008) twice
on 2026-09-19 (under `ops/verify_build.sh`) and failed it at 03:00 the next
morning, so "it passed" twice was not proof. It is 6GB since 2026-09-20 (~11GB peak RSS, under the cap);
8GB would need `MemoryMax` raised first. Extra host RAM does not raise this limit.

### GOTCHA: the API holds every mart row in Python memory, and the marts outgrew its limit

*Historical: this is what `line_stops` cost. Since ADR-0008 the API loads only
`eta_models` and `localities` and reads the GTFS timetable per query, so its
real footprint is far below the 6g limit; the limit has not been re-tuned.*

`backend/app.py` loaded `eta_models`, `localities`, `line_localities` and
`line_stops` (~2.6M rows) into Python dicts on the first request after a
publish. Since the whole-GB bounding box (2026-09-12) that needed 2.46GiB steady
after a fresh load and **4.29GiB peak on an in-place reload** (old and new
copies coexist), settling at 3.44GiB. Its container limit was 1.5g, so on
2026-09-19 the first request after a good publish took it from 93MB to the limit
in ~6s, the kernel OOM-killed it, and Docker restarted it into the same
death: `marts_state: ok` never came, the public `/api` returned nothing, and
predictions stayed dead even though the build had succeeded. The limit is 6g
now (`docker-compose.yml`). Symptoms to recognise: `journalctl -k | grep "Killed
process"` naming a `python` in a `ghost-backend` docker scope, `docker inspect
ghost-backend` with a climbing `RestartCount`, and the API log showing only
repeated startup banners. Nothing alerts on this; an API-state alert is an open
gap. Same root cause as the memory GOTCHA above: every capacity number sized
before 2026-09-12 was sized for the North West.


### GOTCHA: systemd's PATH does not include `~/.local/bin`

`uv` lives there. On an interactive shell it is found; under
`wraith-bus-build.service` it was not, so the contract gate (`uv run
contracts/validate.py`) would have failed after an hour of build and before
publishing. Nothing had ever run a systemd build that far. `build.sh` now
resolves `uv` itself (PATH, then `$HOME/.local/bin`) and exits in seconds if it
cannot find it.

### GOTCHA: every number sized before 2026-09-12 was sized for the North West, not Great Britain

On 2026-09-12 the ingest bounding box went from the **north-west of England
only** to **all of mainland Great Britain** (`bus-positions.odcs.yaml`
`boundingBox`; a same-instant measurement showed 4.72x the vehicles). Rows
per day went from ~3M (Sep 7-11) to ~13M at the Sep 15-16 peak. Anything
tuned or measured before that date was measured against the wrong volume:
`memory_limit`, `MemoryMax` (ADR-0001/0002/0005), QuestDB's 8g cap, the
44GB `bus_positions` before ADR-0006, the ~65-minute nightly, the parquet
window in `dbt/data/`. Treat every pre-09-12 number as suspect and retune
against the current volume. The 8-day window also took a week to fill with
wide-box days, so a limit that held on Sep 15 could fail on Sep 19 with
nothing else changed. Whether to keep the whole-GB box is an open decision
(ROADMAP, "Known issues").

### GOTCHA: dbt reads every parquet file in `dbt/data/`, so the SSD must hold exactly the window

`stg_bods__vehicle_pings` globs `data/bus_positions_*.parquet` with no date
filter. `extract.py` keeps the last `EXTRACT_DAYS` (4) days, fetching each
day once (a `data/bus_positions_<day>.done` marker records a complete day),
but until 2026-09-19 nothing ever deleted a day that had slid out of the
window, so the 03:00 build that night read 12 days (81.9M rows) instead of
8. The SSD holds the 4-day window and nothing older; **SATA is the archive**
("glacier"), not a second copy of the working set. `extract.py` now prunes
parquet and `.done` markers older than the window, but only after a
successful extract, so a failed run can never be the thing that deletes the
last good data. The parquet is derived data and is regenerable from QuestDB,
so it is pruned rather than archived.

If you delete a day's parquet by hand, delete its `.done` marker too.
`extract.py` skips every day that has a marker, so a day whose parquet is gone
but whose marker is left stays missing from every build, with no warning,
until it slides out of the window. Deleting only the marker makes the next
extract fetch the day again.

## Reviewing alias proposals

The GTFS refresh (`gtfs/fetch.py`, weekly, via `wraith-gtfs-refresh.service`) learns candidate line aliases from the live feed, but applies **only those accepted by hand** in `gtfs/alias_review.csv`; see [ADR-0008](adr/0008-published-timetables-vs-inferred-routes.md) (h)(ii). A learned pair that is not in the file is dropped and logged as a proposal:

```
build_alias: WARNING 3 unreviewed learned aliases NOT applied: XXXX/12->XXXX/12A, ...; review them in gtfs/alias_review.csv
```

That line is written with `print` by `build_alias.py`, which goes to standard output, and `fetch.py`'s file log (`gtfs/refresh.log`) holds only its own `logging` messages. So look for the WARNING in the journal (`journalctl -u wraith-gtfs-refresh.service | grep unreviewed`) or in the terminal of a manual run, and check `gtfs/refresh.log` for the resulting `alias: N rows` line. (This split was found while writing this section from the code; it has not been observed on a real run.) The warning lists at most twenty pairs.

To decide one, add a row to `gtfs/alias_review.csv` with the columns `live_operator,live_line,gtfs_operator,gtfs_line,decision,reason,reviewed_on`, where `decision` is `accept` or `reject` and `reason` records the evidence. A `reject` row beats an `accept` for the same pair, and a rejected pair is never warned about again. Rubric in two lines: accept a same-operator pair that differs only by case, punctuation, a brand or code name or a number written as a word, and whose live buses sit within 120 m of the target's stops for at least 80% of them; reject cross-operator pairs unless the label is identical and both NOCs are the same company (same `agency_name` or sister companies), labels that differ by a digit or letter, a share under 0.9, and anything the geography contradicts. The next refresh applies the file; nothing needs restarting. A missing or unreadable CSV applies no learned aliases (it fails closed) and logs a warning, while the NCTR `NT` rule rows are still built.

## Archiving, not deleting

`archiver/archive.py` runs continuously in its own container, checking
once every 24 hours (`POLL_S`) for `bus_positions` days older than
`RETENTION_DAYS` (3, set in `.env`; 8 until ADR-0010). QuestDB's native
`SET TTL` was considered and rejected because TTL **drops** partitions
outright; this box exports them to a separate cold drive first (ADR-0007).
QuestDB therefore holds three UTC days (X-2..X) while dbt works over four
(`extract_days` 4): the older days come from the parquet already in
`dbt/data/` (the `.done`-marked chunks), never from QuestDB.

The 24 hours count from the container's start, so the sweep runs at
whatever time of day the archiver was last created (about 18:00 UTC since
2026-09-19, ~30s later each day by the length of each run). Day D is dropped
on day D+3 at that time, and the 03:00 extract still reads D that morning
if an earlier night failed to fetch it, so create the archiver outside
00:00-05:00 UTC. An archiver started between 00:00 and ~03:10 UTC puts its
sweep ahead of that night's extract, which can then find a day it needs
already dropped. A changed `.env` needs a recreate; `docker restart` keeps
the old value.

To move from 8 to 3 (ADR-0010 step 7), outside 00:00-05:00 UTC:

```bash
docker restart questdb        # QuestDB no longer restarts nightly; start from a clean memory
# set RETENTION_DAYS=3 in .env
docker compose up -d --force-recreate --no-deps archiver
```

The first run is immediate and archives every day already past the new
cutoff in one go (8 -> 3: five or six days, ~33s and ~0.7GB of Parquet
each, ~3.5GB written to the cold drive). Watch it in `archive.log` (in
`ARCHIVE_PATH`) and watch `docker stats questdb` for the next few days: memory should settle
well below the 8g cap. Nothing proxies to the archiver, so no nginx reload is
needed. Afterwards run `uv run poe docs-dbt` (outside 01:30-05:00 UTC) so
the generated dbt docs drop `shoelace_term`.

**The archive is Parquet.** For each eligible day the archiver:

1. streams QuestDB's own Parquet export (`/exp?fmt=parquet`, zstd level 3) to
   `${ARCHIVE_PATH}/bus_positions_parquet/<day>.parquet.part`;
2. reads that file back with DuckDB and checks it against QuestDB: the row
   count must equal `count()` for that day, and the first and last timestamps
   must fall inside the day;
3. only then renames it into place, hands it to the archive owner
   (`ARCHIVE_OWNER`, default `1000:1000`), and `ALTER TABLE bus_positions DROP
   PARTITION`s the live copy.

A day is never dropped before its file has been read back and matches. If
verification fails the file is discarded and the live copy stays. Measured on
a 34.1M-row day: 3.0GB of QuestDB partition became 0.69GB of Parquet in 25s
(the QuestDB default codec gave 1.22GB; zstd level 9 saved only 3.6% more for
2.3x the time). QuestDB peaked at ~4GB of its 8GB doing it.

Each file is self-describing: real strings, its own schema, no dependency on
`bus_positions` continuing to exist. So the archive can be **queried in place**
without restoring anything:

```bash
duckdb -c "SELECT line, count(*) FROM read_parquet(
  '/mnt/<archive>/wraith-bus-ingestor-archive/bus_positions_parquet/*.parquet',
  union_by_name = true) GROUP BY 1 ORDER BY 2 DESC LIMIT 10"
```

`union_by_name` matters: the 63 numeric-only days (below) have `bus_id_key` /
`line_key` instead of `bus_id` / `line`, and read as NULL for those columns.

Before touching anything, the archiver checks for a `.this-is-vault2`
sentinel file inside `ARCHIVE_PATH`. If it's missing, the run refuses to
touch any partition rather than risk archiving onto the wrong disk if the
real archive mount isn't actually mounted there. An export interrupted
mid-write leaves a `.part` file, which the next run deletes; a half-written
file can never look like a finished archive.

Every run records itself in QuestDB (`archiver_runs`: `ts, status, archived,
skipped, detail`; status `ok` / `attention` / `error`). Grafana can see QuestDB
but not the archive drive, so that table is what the two archiver alert rules
read, and they reach your phone through the same ntfy path as the others (every rule
notifies in plain text: the rule's name as the title, `ALERT: <the rule's summary>`
as the body while it fires, and `RESOLVED` when it clears. ntfy renders that from
Grafana's JSON with inline templates set in `contactpoints.yaml`; without them the
phone shows the raw JSON and the topic name, which is the credential, as the
title):

- **archiver has not run cleanly**: no `ok` row in 36h. The dead-man switch:
  container down, or every run failing. This is the alert that would have caught
  the 2026-09-16 to 09-19 jam, when nothing was archived and nobody was told.
- **archiver needs attention**: the latest run was `attention` (a day was left
  in place on purpose) or `error`. It clears when a later run is clean;
  `docker restart ghost-archiver` runs one immediately.

### The 63 numeric-only days

The archive was raw QuestDB partition directories until ADR-0007. Those were
converted and then **deleted on 2026-09-19** (46.7GB; a manifest is in
`raw_partitions_deleted_2026-09-19.txt` on the archive drive). Parquet is the
only archive now, 68 files:

- 5 days (2026-09-07 to 09-11) were archived after the schema migration, so they
  decoded fully and were converted losslessly (restored, then exported).
- 63 days (2026-07-03 to 2026-09-06) had their `bus_id` / `line` symbol maps
  destroyed (ADR-0006). `ops/salvage_legacy_archive.py` wrote what still exists:
  `timestamp`, `lat`, `lon`, `bearing` and the raw `bus_id_key` / `line_key`
  integers, with the file's key/value metadata (`wraith.layout =
  numeric-salvage`) saying so. Padding rows were trimmed and every assumption
  asserted first; an independent recount matched all 63 before the raw copy was
  deleted. That script is kept as provenance and cannot be re-run: its source is
  gone.

### GOTCHA: `RENAME TABLE` keeps the physical directory name

QuestDB renames the SQL name only. After ADR-0006's cutover the live
`bus_positions` is the directory `bus_positions_v2~17`, so any
`bus_positions~*` glob or `find` matches nothing. The archiver failed
on exactly that at 06:00 on 2026-09-19 (`expected exactly one bus_positions~*
dir, found []`), and `ops/incident.py` had the same pattern. Both now ask
QuestDB: `SELECT directoryName FROM tables() WHERE table_name = 'bus_positions'`.
Never hardcode or glob a table's directory.

### GOTCHA: raw QuestDB partitions are not self-contained (why the archive is Parquet)

A DETACHed partition holds SYMBOL columns (`bus_id`, `line`, ...) as integer
keys into the **source table's** symbol maps, and those map files are not in
the archive. QuestDB also re-attaches a partition only into the table it was
detached from (`Detached partition metadata [table_id] is not compatible with
current table metadata`). So a raw archive is only as good as the table it came
from: dropping or recreating that table strands every archived day, which
happened to 63 days in ADR-0006's migration. Parquet has neither problem, and
is the archive format since ADR-0007. The raw directories were deleted once
the Parquet copies were verified.

### GOTCHA: a restored day comes back through the archiver

`ops/incident.py restore` puts the day back in the live table. Once it is older
than `RETENTION_DAYS` the archiver picks it up again and finds
`bus_positions_parquet/<day>.parquet` already exists (that is where it came
from). Until 2026-09-19 the old archiver logged `archive destination ... already
exists -- stopping, needs a human` and stopped the whole run, and every later
run stopped again, so **nothing else was archived** from 2026-09-16 to
2026-09-19.

It now never rewrites an existing file and never stops for it. It reads the file
back: if its row count equals the live day it drops the live copy ("already
archived (N rows verified)"); if not, it logs a `WARNING`, leaves the live day
in place and skips it, the run status becomes `attention`, and the alert fires.
Nothing is dropped on a guess about which side is right. The normal outcome is
the first (verified on 2026-09-11, twice). Any other failure (an export that
fails verification, a failed DROP, a missing sentinel) stops the run.

## Recovering a lost day: `ops/incident.py`

`ops/incident.py` is the other half of the archive: `archive.py` exports days
out, this brings them back and rebuilds whatever depended on them. It runs on
the host rather than in a container because it needs both `docker` (to copy the
file into QuestDB's import directory, which is owned by uid 10001) and this
repo's virtualenv, since it imports `extract.py` and reuses its chunked fetch
rather than reimplementing it.

```bash
ops/incident.py restore 2026-09-08             # one archived day back into QuestDB
ops/incident.py replay 2026-09-01 2026-09-03   # restore + re-extract + rebuild
```

`restore <day>` reads the day's Parquet file, copies it into QuestDB's `import`
directory, and `INSERT`s it back through `read_parquet()`. It then polls until
QuestDB's row count for the day equals the file's, because the insert is applied
asynchronously, and removes the copy. It is idempotent: a day already in the
table is a no-op, not an error, which is what makes it safe for `replay` to call
blindly. It **refuses the 63 numeric-only days** (2026-07-03 to 2026-09-06),
which have no `bus_id` to load; read those in place with DuckDB. Fidelity is
checked, not assumed: on 2026-09-11 the restored partition matched its file on
row count, distinct buses, distinct lines and the lat/lon/bearing sums.

`replay <start> <end>` is built on `restore` rather than duplicating it.
For each day in the range it restores the day if that day falls outside the
hot `RETENTION_DAYS` window, re-extracts it into `dbt/data/` through
`extract.py`'s own `fetch()`, and then covers the whole range with a single
`SKIP_EXTRACT=1 FULL_REFRESH=1 REPLAY=1 ./build.sh` at the end rather than
one rebuild per day.

Two details in there matter more than they look:

- The extract deletes `data/bus_positions_<day>.parquet` before it starts.
  That whole-day filename predates the 4-hour chunking but still matches
  the glob the chunks are read back through, so one left behind by an older
  run silently double-counts the day. `extract.py`'s own `main()` does the
  same thing for the same reason. It also deletes the day's `.done` marker
  before re-fetching, so the nightly never skips a day on the strength of a
  marker written for the old copy: a day still inside the window is fetched
  and marked again by the next nightly.
- Replay leans on `bus_positions`' `DEDUP UPSERT KEYS(timestamp, bus_id, operator)`.
  Replaying a day that was only *partially* lost re-inserts rows that are
  already there; without dedup those land as duplicates instead of no-ops.
  The key was `(bus_id, timestamp)` until `ops/dedup_key.sh` (#106): bus ids
  repeat across operators, so the operator belongs in it. The script is
  idempotent; `--check` reads the key and changes nothing.

### What `REPLAY=1` does to retention

`incident.py` always sets `REPLAY=1`, which makes `build.sh` pass
`--vars '{replay: true}'`. The three incremental models
(`int_pings_segmented_to_journeys`, `int_eta_daily_stats`,
`int_journey_delays`) collapse their retention `post_hook` to an empty list
when that var is true.

Without it, a replay quietly undoes itself. Those hooks prune each model to
`max(journey_local_date)` minus the retention window, and `max` is still
today — so replaying days deliberately *older* than the window rebuilds
exactly the rows the post-hook then deletes, in the same run, with every
step reporting success. The var applies to that one run only; the next
nightly prunes as normal.

Since ADR-0010 the var also switches on the two history models' own
`full_refresh` (`full_refresh=var('replay', false)`), which a plain
`FULL_REFRESH=1` cannot. So a replay rebuilds `int_eta_daily_stats` and
`int_journey_delays`, and `eta_models` and `line_punctuality` with them, from
whatever is in `data/`, the same way it rebuilds segmentation. Afterwards the
history holds only the days `data/` held for that run; any older day it had
before is gone from it.

### The day you cannot get back

`replay` only helps for days that still exist in cold storage. A day lost
*inside* the hot `RETENTION_DAYS` window is not recoverable — not by this
script, and not by anything else:

- `extract_day()` re-reads the day from QuestDB, which is precisely where
  the rows are already missing.
- The archive does not have it. That is what "inside the window" means.
- BODS serves live positions only. There is no backfill API and no second
  source to go back to.

Which is why the feed-stale alert pages a phone rather than sitting on a
dashboard someone opens on Mondays. An ingest outage is not a backlog to
catch up on afterwards: every minute the ingestor is down is a minute no
tool in this repo can ever fill in. Noticing quickly is the whole
mitigation.

## The API never needs a restart

`backend/app.py` opens `wraith_bus_ingestor.duckdb` (mounted read-only from `dbt/`)
and caches its contents in memory. Rather than watching for a restart or a
signal, it polls the file's `mtime` — checked at most once a minute
(`MARTS_TTL`) — and reloads automatically the moment the nightly build's
atomic rename lands a new file. A rebuild in progress, a missing file, or a
corrupt one all degrade to `"unknown"` status and null predictions instead
of a crash; `GET /model-info` reports which of those states is currently
active and how stale the served marts are.

Practically: after `FULL_REFRESH=1 ./build.sh` completes, there is nothing
further to do — the API picks up the new marts on its own within a minute,
with no `docker compose restart` and no downtime.

That is data. A change to `backend/app.py` itself is a different thing
entirely, and easy to conflate with the above: **merging a PR does not
deploy it.** See [ADR-0004](adr/0004-api-container-has-no-deploy-automation.md)
for the full story — none of the three `.gitea/workflows/*.yml` files
rebuild `api`, so a merged, released, tagged change sits inert in the
image until someone runs, by hand, on the host:

```bash
docker compose build api
docker compose up -d --force-recreate api
docker exec ghost-web nginx -s reload
```

The `nginx -s reload` is not optional: recreating a container changes its
IP on `ghost-net`, and `ghost-web` cached the old one at its own startup
(see [Architecture](architecture.md)). Skipping it means the new code is
running but unreachable, which looks identical from the outside to the
old code still running — check with `curl` against a route the change
actually touches, not just that the container is healthy.

## Dashboards and alerting

### Reaching Grafana

Grafana is public and read-only at the site's `/grafana/` path. The nginx
`location` that proxies it lives in `ghost-site`, not here (see
[Architecture](architecture.md)); this repo only puts the container on
`ghost-net`, with no host port, exactly like `api` and `osrm`.

Anonymous access is on with the `Viewer` role, so the dashboards read
without a login. That is the load-bearing setting: the admin password gates
*editing*, not *reading*, and anything the panels can see is public by
definition. Editing and admin need a login as `admin` with
`GRAFANA_ADMIN_PASSWORD` from `.env`.

Two settings have to agree or the page comes up broken rather than erroring:
`GRAFANA_ROOT_URL` must match the nginx location *including its trailing
slash*, since Grafana builds every asset URL by appending to that string,
and `GF_SERVER_SERVE_FROM_SUB_PATH=true` must be set for a subpath to be
served at all.

Datasource, dashboards, contact point and alert rules are all provisioned
from `ops/grafana/provisioning/`, mounted read-only, with
`allowUiUpdates: false`. The files in git are the source of truth, so an
edit made in the UI does not survive — change the file and the provisioner
picks it up within 30s. All three alert rules provision, schedule and
evaluate to `health=ok` against live QuestDB — confirmed live, not just
written against the docs.

### The Grafana image is pinned to `11.6.16` — do not casually bump it

`:latest` first shipped Grafana 13's "Dynamic dashboards" (GA and on by
default since 2026-04-08): a provisioned classic-schema dashboard like
this one renders fine — layout, titles, panels all correct — but its
frontend never issues the panel query request at all. Confirmed live by
watching nginx's access log across four full page loads from a real
device: zero `/api/ds/query` calls, ever, while the exact same query
worked correctly through `curl`. Every panel showed "No data". Known
upstream issue: [grafana/grafana#122663](https://github.com/grafana/grafana/issues/122663).

`12.3.11` did **not** fix it — that version runs the same
apiserver-backed dashboard path under a `v1beta1` API instead of `v2`,
and setting `GF_FEATURE_TOGGLES_KUBERNETESDASHBOARDS=false` (plus the
three `dashboardScene*` toggles) had no effect: `/api/frontend/settings`
reported them back as `true` regardless of the setting. That toggle is
locked at General Availability, not merely defaulted on — no config
combination turns it off.

`11.6.16` predates Dynamic Dashboards existing in any form (introduced in
12.0, May 2025). Both `/apis/dashboard.grafana.app/v1beta1/...` and
`/apis/dashboard.grafana.app/v2/...` genuinely 404 on it — the code isn't
there, not just hidden. Before bumping this image, confirm those
endpoints still 404 on whatever version you're moving to; if either
responds, the dashboard will silently stop querying.

`GRAFANA_DATA_PATH` has two traps of its own. It is written by Grafana's
in-container uid 472, so it must be `chown`ed once before first boot or
Grafana exits on a permission error — the same class of problem as
QuestDB's uid 10001 next door. And it must be absolute or `./`-prefixed: a
bare name is read by Compose as a *named volume*, so Grafana would come up
empty every time with nothing obviously wrong.

`ghost-site`'s `proxy_pass` for `/grafana/` has a trap too, found the hard
way as a `net::ERR_TOO_MANY_REDIRECTS` incident: it must have **no
trailing slash and no path** (`proxy_pass http://upstream;`). A trailing
slash strips the matched `/grafana/` prefix, which `GF_SERVER_SERVE_FROM_SUB_PATH=true`
needs preserved — stripped, Grafana 301s to re-add it, nginx strips it
again, forever. See [Architecture](architecture.md).

### What's on the dashboard

`ops/grafana/provisioning/dashboards/wraith-bus.json` — "Wraith Bus
Platform", four rows:

- **Is the pipeline alive?** Feed age, buses tracked (5 min), positions
  ingested (1 h), hours since last dbt build, DQ issues on the last
  build — the five things worth glancing at first.
- **Ingest over time / Fleet right now.** Positions-per-hour and
  distinct-buses trends, busiest operators and lines in the last 15
  minutes. Operators show by real name ("Transport for London"), not the
  raw four-letter NOC code ("TFLO") — a `LEFT JOIN` against a small
  `operator_names` table, `COALESCE`d back to the raw code for anything
  unmapped so an unrecognised operator never disappears from the panel.
  That table is loaded by `dbt/publish_operator_names.py` from
  `dbt/noc_operator_names.csv`, a curated extract of the real National
  Operator Code database (`travelinedata.org.uk`) covering the operators
  this feed has actually seen, not the full ~3,300-operator UK-wide
  database. It's reference data, not build output, so nothing calls this
  script automatically — run it by hand when a new operator's code shows
  up unmapped on the dashboard.
- **Data quality.** dbt test outcomes and build duration per run (a
  callout with the delta from the previous build, not a graph — the
  build only runs nightly, so one point a day reads better as a number),
  slowest tests and any non-passing tests on the latest build.
- **Punctuality & ETA models.** System on-time % (DfT standard, see
  below), system median delay, average model fit (r2), % of ETA-model
  grains with a weak fit, average modelled speed, and a full table of
  every Line (Operator code beside Line number, e.g. "FBRI 2") with 50+
  journeys ranked by delay. Backed by
  `dbt/publish_punctuality_summary.py`, which ships the
  `line_punctuality_summary`, `system_punctuality_summary` and
  `eta_model_summary` marts row for row (all otherwise stuck in duckdb,
  same problem as the DQ results) into QuestDB after every build. The
  model-fit figures are over the per-Operator-Line models only, the rollup rows
  (operator or line `'*'`) left out, and a weak fit is r2 below the dbt var
  `weak_fit_r2_cutoff` (0.5). Each Line's
  on-time count, median and p90 are taken by dbt over that Line's own
  journeys in the per-journey history, and the system on-time % and
  median over every journey at once, so the on-time % is a real share of
  journeys and the median a real median. "On-time" is the DfT Traffic
  Commissioner standard for local bus services — 1 minute early to 5
  minutes 59 seconds late, 95% the statutory target — defined once in
  dbt's `is_on_time` macro, not a number picked for this dashboard.

`slaycoach.quest/oma` 302-redirects straight to this dashboard — a
redirect rather than a proxy, since Grafana's `GF_SERVER_ROOT_URL` is
fixed to the `thomaspeoples.com` domain and serving the dashboard under a
second domain would break its own generated asset URLs.

### Where the alerts actually go

A rule fires in Grafana Alerting, Grafana's webhook contact point POSTs to
`http://ntfy:80/<topic>`, the self-hosted `ntfy` container holds that topic,
and the stock ntfy Android app — subscribed to the same topic — raises the
notification on the phone. No SMTP hop, no mail account, no third-party push
service in the middle.

Six rules are provisioned today (all in `ops/grafana/provisioning/alerting/rules.yaml`):

- **feed stale** — nothing written to `bus_positions` for 15 minutes, which
  never happens during service hours. `NoData` counts as alerting here: a
  query that cannot run is its own outage, not a reason to stay quiet.
- **nightly build missing or failed** — no successful `dbt_build_runs` row
  in the last 26 hours. 26 rather than 24 gives the nightly job room to
  drift or run long without flapping, and one rule covers both "never ran"
  and "ran and failed" — the first being the failure that went unnoticed
  for weeks after the September repo split, because a build that never runs
  produces no output to read.
- **dbt test failures or warnings** — the most recent run's
  `tests_failed` plus `tests_warned` is above zero. Warnings count
  deliberately: a warn-severity result (a freshness check, say) exits the
  build green and publishes anyway, so before this rule existed it
  reached nothing but `build.log` — this is the alert that closes that
  gap, not just the outright failures.
- **archiver has not run cleanly** and **archiver needs attention** (1.11.0)
  — the two rules over `archiver_runs` described just above.
- **marts state not ok** (1.16.0, `docs/ROADMAP.md`) — `last(state) != 'ok'`
  in `marts_state` over the last 30 minutes, or nothing published there at
  all in that window. `state` comes from polling the API's own
  `GET /api/model-info` (`'ok'` / `'locked'` / `'missing'` / `'unreadable'` /
  `'no_driver'`, or `'unreachable'` if the poll itself failed) every 5
  minutes (`ops/publish_marts_state.py`, `wraith-marts-state.timer`) and
  writing one row to QuestDB — the same reuse-the-ILP-transport pattern as
  `dbt/publish_run_results.py`, not a new dependency. Closes the gap that let
  the marts sit `unreadable` for about 26 hours on 2026-09-19 (the abandoned
  dbt v2 alpha's storage format, ADR-0005's aftermath, see `docs/ROADMAP.md`
  "Known issues") with nothing alerting on it. The timer is not yet enabled
  on the host (`sudo systemctl enable --now wraith-marts-state.timer`) and
  this rule is unproven until it has actually fired once.

### The topic name is the credential

`ntfy` runs here with no accounts and no auth. Anyone who knows the topic
name can subscribe to it, and anyone who knows it can publish to it — that
is the whole access model, so `NTFY_TOPIC` is a secret in the ordinary
sense: random, kept in `.env`, never committed, never printed to
`build.log`, never returned in an HTTP response. Grafana's POST is
server-side over `ghost-net`, so the topic never appears in anything a
browser loads.

### Rotating the topic

1. Change `NTFY_TOPIC` in `.env`.
2. `docker compose up -d --force-recreate grafana ntfy`. The value is
   injected into `grafana`'s environment and read by the alerting
   provisioner, so a restart is not enough — the container has to be
   recreated. `ntfy` carries no topic configuration of its own; it goes in
   the same command so nothing cached against the old topic outlives it.
3. `docker exec ghost-web nginx -s reload`, because recreating containers
   changes their IPs and nginx cached the old ones (see
   [Architecture](architecture.md)).
4. Enter the new topic on the phone: in the Wraith Bus app, About > Alerts, paste
   it and Save (it restarts the listener). The app has no baked-in topic any
   more, so there is no rebuild. If you use the stock ntfy app as well,
   re-subscribe there and delete the old subscription.

The public nginx `/ntfy/` location is an allowlist: only
`/ntfy/<topic>/ws|json|sse` is forwarded, and the web UI, `/v1/health` and the
GET-publish paths (`/publish`, `/send`, `/trigger`) return 404. Publishing only
happens server-side from Grafana. A leaked topic still lets a stranger read the
alerts.

Nothing else stores it. `ntfy` creates topics on demand and keeps no
registry, so there is nothing server-side to pre-create or to delete — the
new topic exists the first time Grafana posts to it. Grafana picks the name
up from its environment each time it provisions the contact point, so
recreating the container is the whole update; there is no copy anywhere to
hand-edit. `$NTFY_TOPIC` interpolation in `contactpoints.yaml` is
confirmed to resolve — Grafana documents env-var interpolation for
datasource provisioning only, but reading the contact point back from
the API after a recreate shows the real topic, not the literal
`$NTFY_TOPIC` string, so the same mechanism covers the alerting
provisioner too.

The old topic keeps working for anyone who still knows it. That is the
point: a leaked topic cannot be revoked, only abandoned.

## Container lifecycle

The stack is long-running; this repo's automation does not restart,
rebuild, or otherwise touch running containers. Standard compose commands
apply directly on the host:

```bash
docker compose up -d              # start/reconcile the stack
docker compose logs -f ingestor   # tail the BODS poller
docker compose logs -f archiver   # tail the daily retention sweep
docker compose build api          # rebuild the API image after a code change
```

### GOTCHA: `docker compose down` + `up` silently breaks the public site

Not just a single-service `--force-recreate` -- a full stack bounce does
this too, and it's easier to forget precisely because nothing looks
wrong. Hit for real on 2026-09-17/18: the whole stack was stopped
deliberately (`docker compose down`) for the dbt v2 migration, then
brought back with `docker compose up -d`. Every container came back
`Up`/`healthy`. Grafana (`/grafana/d/wraith-bus/...`) came back as a
Cloudflare error; the public map (`/bus-map/`) came back with `map
error: AJAXError: Bad Gateway (502): .../tiles/great-britain/0/0/0`.
Both containers were fine -- confirmed with `docker exec ghost-tiles`/
`ghost-grafana` directly. The break was entirely in `ghost-web`.

**Cause** (see [Architecture](architecture.md)): `ghost-web` resolves
`ghost-tiles`/`ghost-grafana`/`ghost-backend`/`ghost-ntfy` by container
name to an IP once, at its own nginx startup, and never again. `down` +
`up` gives every container a new IP on `ghost-net`. `ghost-web` itself
was untouched (still `Up`, uptime unaffected by the other containers
restarting), so it just kept sending traffic to the old, now-dead IPs --
indefinitely, until told to look again.

**Not just recreate -- plain `docker stop` + `start` on an existing
container does this too**, confirmed directly 2026-09-18: no recreate,
same container ID, still a new IP. This matters because
`wraith-bus-build.service` does exactly `docker stop` then `docker
start` on `ghost-osrm`/`ghost-backend`/`ghost-tiles` every single night
(see `ops/systemd/wraith-bus-build.service`) -- so this bug had been
silently breaking `/tiles/` and `/bus-map/` after every nightly build,
not just after manual full-stack bounces. Fixed at the source 2026-09-18:
the unit now carries its own `ExecStopPost=-docker exec ghost-web nginx
-s reload` rather than depending on a human remembering.

**Fix, every time this stack (or any subset of it) is stopped/started
or recreated by hand:**

```bash
docker exec ghost-web nginx -s reload
```

Cheap, instant, zero downtime of its own -- but there's no automation
that runs it for a manual action, and no health check that catches its
absence, because every container this stack owns reports genuinely
healthy the whole time. The only signal is the public site itself
breaking. **After any manual `docker compose down`/`up`, `docker
stop`/`start`, or `--force-recreate` on this stack, check `/grafana/`,
`/bus-map/`, and `/tiles/...` from outside the host -- not just `docker
compose ps`.**

## Contract-first dbt cutover

The one-off weekend switch to the contract-first project, `ops/cutover.sh`, with its
rollback and the limit on it (lossless only within `EXTRACT_DAYS=4`), is in
[the cutover runbook](runbook-cutover.md).

## Streaming side channel

A single-node Redpanda (`redpanda` in `docker-compose.yml`, container `ghost-redpanda`)
carries Position reports alongside the direct write to `bus_positions`, which stays the
system of record ([ADR-0012](adr/0012-streaming-side-channel-on-redpanda.md)). One core,
`--memory=1G` inside a 1300m cap, data in the `redpanda_data` named volume.

| What | ghost-net | Host (loopback only) |
| --- | --- | --- |
| Kafka API | `redpanda:9092` | `127.0.0.1:19092` |
| Schema registry | `http://redpanda:8081` | `http://127.0.0.1:18081` |
| Admin API, metrics | `redpanda:9644` | `127.0.0.1:19644` |

Set it up, or check it, after the container is up (idempotent, no sudo; log under
`ops/logs/stream-setup-<UTC>/`):

```bash
ops/stream_setup.sh --check   # preflight, changes nothing
ops/stream_setup.sh           # topics bus-positions + bus-positions-dlq, then the gate
```

The **register gate**, `ops/schema_gate.py`, is the only way a schema reaches the subject
`bus-positions-value`: the producer never auto-registers. It refuses a schema that has
drifted from its contract (exit 2), sets the subject to BACKWARD, refuses a schema the
registry finds incompatible (exit 1, nothing registered), then registers. After a contract
change: `python3 contracts/avsc.py run`, commit, then `python3 ops/schema_gate.py`
(`--check-only` to check without writing anything to the registry: it also refuses a
subject that is not BACKWARD yet, which is what `ops/stream_setup.sh --check` runs).

`rpk` from the host, through the container:

```bash
docker exec -it ghost-redpanda rpk cluster info
docker exec -it ghost-redpanda rpk topic list
docker exec -it ghost-redpanda rpk group describe bus-positions-shadow-sink
docker exec -it ghost-redpanda rpk topic consume bus-positions -n 1
```

The **producer** is the ingestor itself (`ingestor/stream.py`): after each QuestDB post it
queues the same rows as Avro records on `bus-positions`, keyed `operator:bus_id`, against
the latest registered schema. It never blocks or raises; a failed publish is counted, logged
as one line per poll, and dropped. A row that will not serialise because of its own values
(no record time, say) becomes a produce-stage dead letter (below). Without `KAFKA_BOOTSTRAP`
it is a no-op, so the ingestor runs unchanged without the broker.

The **shadow sink** is the `stream-consumer` service (`ingestor/consume.py`, container
`ghost-stream-consumer`, 256m), in consumer group `bus-positions-shadow-sink`. It creates
`bus_positions_stream` by DDL before consuming (the live table's columns, WAL,
`DEDUP UPSERT KEYS(timestamp, operator, bus_id)`, designated timestamp = the publish second plus the offset as micros,
`TTL 1 DAY`, about 2.5 GB a day before ADR-0014 and about half that since, because the archiver only moves `bus_positions`), then loops: poll up to 500
records, decode through the registry, one ILP write, and commit only once QuestDB has
accepted it. QuestDB or the registry away: the same batch is retried with backoff (1 s
doubling to 30 s), nothing committed. A record that can never be processed becomes a
dead letter and the consumer commits past it; anything else crashes it and the restart
policy resumes at the last commit. Replays are harmless: dedup collapses them.

**Dead letters** (`ingestor/deadletter.py`) are records the stream can never process, set
aside with the reason, so one poison pill never jams the stream. Each goes to two places:
the `bus-positions-dlq` topic (original key and value, Kafka Connect style
`__connect.errors.*` headers: topic, partition, offset, exception class and message, plus
`stage` and `reason`; 30 days, kept for a redrive) and a row in `stream_dead_letters`
(`TTL 30 DAYS`), which feeds the "Stream dead letters" row on the Wraith Bus Platform
dashboard and the `stream dead letters` alert (any in 15 minutes, to ntfy).

| Stage | Reason | What happened |
| --- | --- | --- |
| produce | `serialise_failed` | The row does not fit the Avro schema; the DLQ value is the row as JSON. Best effort: never slows the ingestor. |
| consume | `corrupt_bytes` | The value will not decode: bad framing, garbled Avro. |
| consume | `unknown_schema_id` | The record names a schema id the registry never issued. |
| consume | `sink_rejected` | QuestDB refused the record (HTTP 400); the rest of its batch is retried one by one and lands. |

At the consume stage a dead letter is committed past only once the broker has confirmed it
on the DLQ topic and QuestDB has its row; if either is away, the batch retries. Inspect:

```bash
docker exec -it ghost-redpanda rpk topic consume bus-positions-dlq -n 5 --format '%h %k\n'
```

**Shadow vs live.** Both tables keep one row per new Position report (ADR-0014; older days
repeat each report once per poll): the live one at the time the ingestor first saw it, the
shadow at publish time (the Kafka record's second, plus the offset as micros so stamps never tie; the report's own time is in
`recorded_at`). So the comparison is per hour of record time, distinct
`(operator, bus_id, recorded_at)` on each side, over the last full hours ending 10 minutes
ago. When the stream started inside that window, pass its start with `--since`: only hours
starting at or after it are compared (the shadow's oldest record time is no guide, because
republished stale buses carry record times from before the stream started):

```bash
python3 ops/stream_compare.py              # last 6 h, tolerance 0.5 %, exit 0/1
python3 ops/stream_compare.py --since 2026-11-29T14:20   # UTC unless an offset is given
python3 ops/stream_compare.py --hours 24 --tolerance 0.002
```
