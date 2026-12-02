# ADR 0014: Write each Position report once

**Status:** Accepted 2026-12-02
**Date:** 2026-12-02
**Related:** spec #113, replay proofs #114, #118 and #120, ticket #115, watch #116, segmentation fixes #117, #119, #121 and #122 (same release), [ADR-0012](0012-streaming-side-channel-on-redpanda.md), [glossary](../GLOSSARY.md), `ingestor/ingest.py`, `backend/app.py`

## Context

BODS keeps serving each vehicle's last report for up to about 24 hours after
the vehicle stops reporting. The ingestor wrote the whole feed (about 27k
vehicles) on every 60-second poll, stamped with the receive time, so a dead
vehicle's last report was written about 45 times an hour until BODS dropped
it. `bus_positions` dedups on `(bus_id, timestamp)`, and the timestamp differed
on every poll, so nothing collapsed.

Measured on 2026-11-30 and 2026-12-01 (#113):

| Window | Rows written | Distinct reports (vehicle + `recorded_at`) | Repeats |
|---|---|---|---|
| 30 Nov, 03:00 hour | 816k | 54k | 93% |
| 30 Nov, 08:00 hour | 1.28M | 1.05M | 18% |
| 30 Nov, whole day | 28.3M | 15.0M | 47% |

At 03:00 on 1 Dec about 1.2k vehicles had reported within the last hour. The
other 26k or so were reports 1 to 23 hours old. Those repeats went to the SSD,
the Parquet archive, the stream and the dbt extract. dbt discarded them, but
only after segmentation, about 85% of the nightly build, had paid for them.

## Decision

1. **A report is new when its vehicle's `recorded_at` changed since the
   previous poll.** A vehicle is operator plus bus id. Repeats are dropped
   before the QuestDB post and the stream publish, so `bus_positions`, the
   stream, the shadow table and the archive each get every report once.
2. **`timestamp` in `bus_positions` now means first seen**: the time the
   ingestor first wrote that report, not the time of the latest poll that saw
   it. The table holds one row per new Position report, not one per vehicle
   per poll. Days written before this release keep their repeats.
3. **State is the previous feed, held in memory.** The poll loop keeps a map
   from vehicle to `recorded_at`, replaced each poll by the current feed's map.
   It is bounded by the feed. A restart writes the full feed once and needs no
   persisted state and no read from QuestDB, so the ingestor still never reads
   from QuestDB. A vehicle that leaves the feed and comes back with the same
   `recorded_at` is written again. That is rare and harmless.
4. **A report with no `recorded_at` is written on every poll**, as before: the
   rule cannot judge it.
5. **A QuestDB post that fails (non-2xx) does not advance the state** and is
   not published. The next poll posts those reports again, and the stream gets
   them once, after the post that goes through. The poll still counts as a
   success, as a non-2xx post did before. An unchanged feed is also a
   successful poll, with no backoff.
6. **The live API's window widens from 5 to 10 minutes**
   (`FRESHNESS_MINUTES = MAX_POSITION_AGE_S // 60`). The map shows a vehicle
   whose newest row is inside the window and whose `recorded_at` is at most 10
   minutes old. Under the old meaning, a vehicle between reports kept getting
   fresh rows. Now it does not, so a 5-minute window would have dropped any
   vehicle whose last report was 5 to 10 minutes old (340 of about 11.4k live
   vehicles at 06:27 UTC on 2 Dec). First seen is never earlier than
   `recorded_at`, so the 10-minute window keeps every vehicle the age check
   keeps. The map is unchanged.

The poll logs `Ingested N new reports, skipped M repeats (questdb <status>)`.
The status is `skipped` when nothing was new.

## Proof: replays of 30 Nov

Each replay took Mon 30 Nov, dropped repeats by the rule above, rebuilt the
dbt warehouse from it and compared journeys with the normal build.

- **#114, NO-GO.** Rows fell 47% (28.29M to 15.04M) and pings 44%. Surviving
  journeys fell 9.8% (342,196 to 308,767), the loop-back share rose from 6.5%
  to 11.9%, and journeys over 2 h rose from 0.62% to 3.83%. Cause: with fewer
  rows, segmentation's layover break glued real out-and-back journeys together.
- **#118, NO-GO, closer.** With the layover gap (#117): surviving journeys
  -2.3%, loop-back +1.63 points, over 2 h +0.54 points. Segmentation's
  standing test (condition 5) counted rows, and dropping repeats removes rows,
  so "three rows back" reached further back in time.
- **#120, GO, on condition that it ships with the segmentation fixes.** With
  condition 5 judged by position as of 9 minutes earlier (#119) and the fixes
  from #121 and #122: surviving journeys +0.36% (343,433), loop-back 6.47%,
  over 2 h 0.62%. All within the limits (1%, 0.5 points, 0.5 points).

Segmentation SQL alone, 29 and 30 Nov, median of 3 rounds (spread about 3%):

| | Segmentation |
|---|---|
| main, repeats kept (today) | 63.7 s |
| segmentation fixes, repeats kept | 99.7 s |
| segmentation fixes, repeats dropped | **42.4 s** |

Pings fall from 22.24M to 9.70M (-56%). The segmentation fixes on their own
make the build 57% slower, and dropping repeats on its own breaks journeys.
Together they are 33% faster than today and correct, so both ship in one
release. The nightly re-reads several days, and days written before the
release keep their repeats, so the full saving arrives on the third night.

## Consequences

- About 47% fewer rows a day and about 90% fewer overnight, by the 30 Nov
  figures. SSD writes, the archive, the stream and the shadow table shrink in
  step.
- Row counts and capacity figures written before this release (ADR-0006,
  ADR-0009, `docs/operations.md`) describe the old table.
- "Positions" panels and `positions_1h` now count new reports. "Buses" panels
  and `buses_tracked_5m` count vehicles with a new report in the window:
  vehicles that are actually reporting, so overnight lows show.
- `wraith-feed-stale` (no row in 15 minutes) is unchanged. Its meaning gets
  truer: nothing new has landed. About 870 vehicles have a report under 5
  minutes old at 03:00, so a normal night does not page.
- `stream_compare` already counts distinct (operator, bus id, `recorded_at`),
  so its parity check is unaffected.
- Code that needs "is this vehicle still in the feed" can no longer read it
  from `bus_positions`. Nothing does today.
- #116 confirms the effect on one night and one nightly build.
