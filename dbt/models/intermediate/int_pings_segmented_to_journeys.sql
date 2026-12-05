{{ config(
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key='ping_local_date',
    post_hook=[] if var('replay', false) else ["delete from {{ this }} where ping_local_date < (select max(ping_local_date) from {{ this }}) - interval '{{ retention_days() }} days'"]
) }}

{#
  Cut each vehicle's continuous ping stream into journeys.

  A bus_id is reused all day: the same vehicle runs the 88 outbound, sits at the
  terminus, runs it back, then goes on the 130. Fitting an ETA model over the
  raw stream would measure "distance remaining until this vehicle stops
  reporting tonight", which is nonsense. So we segment.

  Break conditions, ORed:
    1. journey_ref changes  -- authoritative when present (post 2026-09-12 only)
    2. gap > 20 minutes and moved at least 500 m across it -- pings are
                               3-minute buckets, so 20 min is ~7 consecutive
                               missing buckets: depot, end of shift, or
                               sustained signal loss. A long silence at the
                               same place is a stand, not a break: it splits at
                               the pull-away through condition 5, whether the
                               feed re-sent the position meanwhile or not.
                               Or a gap of 23 hours or more, moved or not:
                               that is past the as-of lookback (below), so
                               condition 5 could not see the stand any more.
                               The two bounds are equal on purpose: a
                               same-place silence between them would get
                               neither split and be glued.
    3. line changes         -- the vehicle has been reassigned to another service
    4. implied speed > 120 km/h between consecutive pings
    5. the vehicle has just pulled away after standing still for ~9 minutes
  (A condition 6, "gap > 9 minutes" from #117, was superseded by #119 and
  removed: time-based condition 5 sees a layover without repeats, see below.)

  A vehicle is (operator, bus_id), NOT bus_id. Operators mint their own vehicle
  refs, so bus_id '154' is line 37/SWWD in Hampshire, line 11/TFCN in Cornwall
  and line Jo/GPLM near Luton at one and the same instant. Every window below
  therefore partitions by (coalesce(operator,'~none~'), bus_id): keyed by
  bus_id alone 6.2% of a day's rows (822,278 of 13,365,206 on 2026-09-16) shared
  a (bus_id, timestamp) with another vehicle; keyed by (operator, bus_id) 0.37%
  do, and dbt/extract.py now keeps operator in the QuestDB SAMPLE BY grouping
  so two operators' vehicles can no longer be merged into one row at the source.
  Because operator cannot change inside a partition, there is no "operator
  changed" break any more. NULL operator (files before 2026-09-12, and part of
  09-12) is its own stream, '~none~'; that is no worse than before, where all
  of them shared bus_id alone.
  Condition 4 stays as a safety net, no longer as the way vehicles are told
  apart: one operator can still reuse a ref across depots.
  Ceiling: 120 km/h. Raise it if long-distance coaches start being dropped.

  DETERMINISM. The old `order by ping_ts` had ties (several vehicles per
  bus_id, or one vehicle on two lines in one 3-minute bucket) and DuckDB puts
  tied rows in an arbitrary, run-dependent order, so journeys were split
  differently from run to run: the unchanged model could not reproduce
  itself. Every window now orders by the TOTAL key
  (ping_ts, recorded_at, line, lat, lon), defined once as `ord` below.
  After the extract change (operator + line are in the bucket grouping) two
  rows of one (operator, bus_id) can only share ping_ts if they are on
  different lines, and recorded_at (the feed's own observation time, always
  populated in the new extract) then gives their true chronological order;
  line/lat/lon are the backstop for old files where recorded_at is NULL. Two
  rows that share the WHOLE key are true duplicates with identical payload, so
  their order cannot show in any output column.

  Why 5 exists, and it is the important one. Buses keep transmitting while they
  sit on the stand at a terminus, so condition 2 never fires on a layover: a bus
  working the same route all day came out as ONE journey of a dozen round trips.
  Measured on this dataset, 60% of surviving journeys ended within 30% of a
  straight line of where they started -- i.e. they were out-and-backs glued
  together, which makes "distance remaining" meaningless and makes the
  first-ping-to-last-ping bearing (used to infer direction) pure noise.
  Detecting the layover directly fixes it: with condition 5 the loop-back share
  drops to 16% and the median journey becomes a plausible 45 min / 9.8 km.
  Condition 5 is read off positions AS OF earlier times, not off earlier rows.
  asof(T) = the position of the latest ping, by `ord`, at or before T and no
  more than 23 hours before the ping being judged (none there in what was
  read: no position). Long, because a repeat carries a position forward for
  as long as the feed serves it: a bus that reaches the stand at 10:09, stays
  silent, sends a stand report at 10:24 and pulls away at 10:30 has, without
  repeats, its last report before the stand report 15 minutes back from it,
  and a 20-minute lookback from 10:30 would not see it (#121). Bounded (#122),
  because BODS serves a report for up to about 24 hours, so nothing much
  older can be what a repeat would have carried; and because an unbounded
  lookback made journey_key differ between a full refresh and an incremental
  run (about 175 a day fleet-wide): a vehicle silent for about a day that
  came back within 500 m was judged standing against a position the
  incremental read (see the buffer below) does not have. The bound is 23
  hours, not 24, because 23 hours is the shortest local day (the
  spring-forward Sunday), so the lookback never reaches past the 1-day
  buffer, whichever date that buffer is.
    is_standing(P)  = asof(P - 9 min) exists and P is less than 500 m from it.
    was_standing(P) = asof(P - 3 min) and asof(P - 12 min) both exist and are
                      less than 500 m apart.
  A split is was_standing and not is_standing: it had stood for 9 minutes up
  to the previous bucket, and this ping has left.
  The journey trim (first/last_moving_seq) uses a tighter was_still
  (within 200 m over the same 9 minutes) so a shuffle after a stand is not
  running but a slow crawl is (#123).
  Ceilings: stood still = less than 500 m over 9 minutes. A bus crawling
  below 3.3 km/h for nine solid minutes in extreme congestion will be split
  in two; that loses a little data but corrupts none.

  Why as-of, not a count of rows (#119). Condition 5 used to compare a ping
  with the one three rows back (within 15 minutes), and was_standing was that
  test on the previous row. Once repeats stop being written (#115) that
  breaks: a stationary bus's AVL sends no new report and the feed re-sends
  the last one, so the rows that drop out are exactly the standing ones.
  "Three back" then reaches past the start of the standing spell (the #118
  replay: 3,831 of 4,920 glued journeys), and "the previous row" is no longer
  the previous bucket. With one row per 3-minute bucket asof(P - 3) IS the
  previous row and asof(P - 12) is four rows back, so this is the old rule.
  It differs where a bucket holds two rows (a line change inside the bucket,
  about 45k buckets a day): the old count reached back less than 9 minutes
  and split one ping early; the as-of test splits at the pull-away. A dropped repeat
  has the same position as the report before it, so every asof value is the
  same whether or not repeats were written: the test is invariant to #115 by
  construction, not by tuning. It also replaces #117's condition 6 ("gap > 9
  minutes"), which split one ping early when the bus sent a new report from
  the stand just before pulling away.
  What is NOT invariant: condition 4. Without repeats it divides the step by
  the real silent gap, so a moving vehicle that reappears after signal loss is
  no longer split as "too fast" against a stale repeat. Known and accepted
  (#121): it is an improvement, not a regression. Nor condition 5 on a repeat
  row: the asof values are invariant, but without repeats there is no repeat
  row for condition 5 to fire on. With repeats it fires on one when the
  re-sent position is within 500 m of asof(P - 12) but 500 m or more from
  asof(P - 9). Mostly that is GPS creep or jitter, and the split only moves
  by a ping (#122). But sometimes it is the only layover split between two
  real trips: in the #120 replay of 30 Nov, dropping repeats glued 59
  out-and-backs this way (TFLO|SN17MKU). They all change
  origin_aimed_dep_ts with journey_ref NULL, which segmentation ignores; #124
  tracks that. Conditions 1 and 3 read
  journey_ref and line, which a repeat copies; condition 2 needs movement or
  23 hours' silence, so a shorter silence at one place cannot split there
  with or without repeats.

  The trick in `keyed`: flag each break as 1, then a running sum() of that flag
  over the vehicle's pings gives every journey a distinct increasing number.
  This is the standard "gaps and islands" pattern and it is worth knowing --
  it turns a row-by-row loop into one window function.

  ---------------------------------------------------------------------------
  Incremental strategy
  ---------------------------------------------------------------------------
  This is the single most expensive model in the project (724s measured over
  the old 22-day, ~45M-row window; retention_days() is now 4, a 5-local-date
  table) and the one three downstream models scan, so it is incremental by
  ping_local_date rather than a full `table` rebuild every run.

  Read window vs. write window: `lag() over (partition by (operator, bus_id)
  order by <total key>)` needs real history at the edge of whatever window gets
  reprocessed, or a bus mid-journey when local midnight ticks over looks like
  it has no previous ping and gets wrongly flagged as a journey start. So the
  `pings` CTE reads 3 calendar dates on an incremental run (2 dates to
  rewrite + 1 date of buffer purely for lag() context), every window function
  below runs over that full read, and only the final `filtered` step keeps
  the 2 dates that actually get (re)written. The buffer size is fixed at
  1 day, not a tuning knob -- it comes from the 20-minute gap / 9-minute
  standing break conditions above, which need nowhere near a full day of
  context to resolve correctly (the as-of lookback and condition 2's long
  gap are 23 hours, the shortest local date, so the 1-day buffer always
  covers them), and
  from journey_key (below), which is only stable if a journey's start ping is
  inside what was read: surviving journeys last at most 5 hours
  (int_journeys_shaped_and_directed).

  AMENDED 2026-09-20 -- the window arithmetic used to be off by dates, and the
  first correction of it was too aggressive. It read
  `max(ping_local_date) - interval '3 days'` and rewrote `... - interval '2 days'`:
  5 and 4 calendar dates, not the 3 and 2 described above, because `>=` on a
  DATE is inclusive and because max(ping_local_date) is evaluated when the run
  STARTS, which is the PREVIOUS night's date. The 2026-09-20 03:00 run read
  40,868,178 rows and rewrote 27,504,425.
  Rewriting only `>= max` looked sufficient and is NOT. extract.py pulls whole UTC
  days up to yesterday; in BST local date D ends at 23:00 UTC, so a 03:00 run
  sees data only about an hour beyond the end of local date N-1 and rewrites it
  from that truncated view. If the next run rewrote only `>= max` (= N), date N-1
  would never be refreshed: a night simulation measured 18.2% of that date's rows
  (24,314 journeys) keeping a wrong journey_end_ts, journey_n_pings and
  last_moving_seq. Every local date has to be rewritten at least once with a full
  day of data behind it. So a run now READS `>= max - 2 days` and REWRITES
  `>= max - 1 day` (the previous night's date, the one before it, and today's):
  about 27.5M rows read and 16.4M rewritten on the same night's numbers, against
  40.9M and 27.5M before. (In GMT the same window over-rewrites by one date,
  harmlessly.) A date older than that is not recomputed nightly, so late-arriving
  data for it is not healed; use FULL_REFRESH=1 or ops/incident.py replay.

  AMENDED 2026-09-20 (determinism) -- journey_key is now
  '<operator or ~none~>|<bus_id>#<epoch_ms of the journey's first ping>', e.g.
  'SWWD|154#1789545600000'. Two vehicles that share a bus_id can no longer
  produce the same key. The consequence is a ONE-OFF MIGRATION: rows written
  before this change carry the old '<bus_id>#<epoch_ms>' shape, and an
  incremental run rewrites only the newest 3 dates, so old and new keys would
  coexist in this table (and in the downstream tables keyed off it) until the
  old dates age out of retention. dbt/build.sh detects a journey_key that does
  not match '%|%#%' and forces FULL_REFRESH=1 once. The fix relies on
  dbt/extract.py carrying `operator` in the QuestDB grouping and `recorded_at`
  through to the parquet; recorded_at is used ONLY inside window ORDER BYs here
  and is not part of this table's columns, so no downstream model changes.

  `delete+insert` with `unique_key='ping_local_date'` is dbt's standard
  "partition replace" pattern even though the key repeats across many rows:
  it deletes every existing row whose ping_local_date appears anywhere in the
  new batch, then inserts the whole batch -- exactly "replace the last 2
  dates" semantics, with no need for a genuinely unique per-row key.

  The post-hook prunes anything older than the retention window so this table
  doesn't grow past what extract.py actually still has behind it.
#}

{%- set part = no_operator_sentinel('operator') ~ ", bus_id" -%}
{%- set ord = 'ping_ts, recorded_at, line, lat, lon' -%}

with pings as (

    select
        bus_id,
        line,
        feed_direction,
        operator,
        recorded_at,
        journey_ref,
        origin_ref,
        dest_ref,
        ping_ts,
        ping_local_date,
        hour_band,
        day_type,
        lat,
        lon,
        origin_aimed_dep_ts,
        dest_aimed_arr_ts,
        -- The total order `ord` as one integer, numbered once, so the as-of
        -- lookups below compare an integer rather than a five-field key.
        row_number() over (partition by {{ part }} order by {{ ord }}) as rn
    from {{ ref('stg_bods__vehicle_pings') }}
    {% if is_incremental() %}
    where ping_local_date >= (select max(ping_local_date) from {{ this }}) - interval '2 days'
    {% endif %}

),

with_previous as (

    select
        *,
        lag(ping_ts) over w as prev_ping_ts,
        lag(line)    over w as prev_line,
        lag(lat)     over w as prev_lat,
        lag(lon)     over w as prev_lon,
        -- asof(P - K min), for the "standing on the stand" test below: the
        -- latest ping by the total order in asof_K, as one {lat, lon} so both
        -- come from the same row and ties are settled. NULL when the frame is
        -- empty.
        arg_max({'lat': lat, 'lon': lon}, rn) over asof_3  as pos_asof_3,
        arg_max({'lat': lat, 'lon': lon}, rn) over asof_9  as pos_asof_9,
        arg_max({'lat': lat, 'lon': lon}, rn) over asof_12 as pos_asof_12,
        -- journey_ref is NULL for every historical row; coalescing to a sentinel
        -- keeps "NULL then NULL" from reading as a change.
        lag(coalesce(journey_ref, '~none~')) over w as prev_journey_ref
    from pings
    window w as (partition by {{ part }} order by rn),
           -- Every ping from 23 hours up to K minutes before P.
           asof_3  as (partition by {{ part }} order by ping_ts
                       range between interval 23 hours preceding and interval 3 minutes preceding),
           asof_9  as (partition by {{ part }} order by ping_ts
                       range between interval 23 hours preceding and interval 9 minutes preceding),
           asof_12 as (partition by {{ part }} order by ping_ts
                       range between interval 23 hours preceding and interval 12 minutes preceding)

),

with_step as (

    select
        *,
        case when prev_ping_ts is null then null
             else {{ haversine_km('prev_lat', 'prev_lon', 'lat', 'lon') }}
        end as step_km,
        date_diff('second', prev_ping_ts, ping_ts) as step_secs,
        -- Standing now: less than 500 m from where it was 9 minutes ago.
        (
            pos_asof_9 is not null
            and {{ haversine_km('pos_asof_9.lat', 'pos_asof_9.lon', 'lat', 'lon') }} < 0.5
        ) as is_standing,
        -- Standing as of the previous bucket: less than 500 m between where
        -- it was 12 and 3 minutes ago. No position there (the vehicle's first
        -- 12 minutes in what was read) is not standing.
        (
            pos_asof_3 is not null and pos_asof_12 is not null
            and {{ haversine_km('pos_asof_12.lat', 'pos_asof_12.lon', 'pos_asof_3.lat', 'pos_asof_3.lon') }} < 0.5
        ) as was_standing,
        -- Stood within 200 m for the 9 minutes up to the previous bucket (GPS
        -- drift at a stand can exceed 100 m); a tighter notion than
        -- was_standing, used only by the trim (#123).
        (
            pos_asof_3 is not null and pos_asof_12 is not null
            and {{ haversine_km('pos_asof_12.lat', 'pos_asof_12.lon', 'pos_asof_3.lat', 'pos_asof_3.lon') }} < 0.2
        ) as was_still
    from with_previous

),

flagged as (

    select
        *,
        case
            when prev_ping_ts is null                                              then 1
            when step_secs > 20 * 60
                 and (step_km >= 0.5 or step_secs >= 23 * 3600)                   then 1
            when line is distinct from prev_line                                   then 1
            when coalesce(journey_ref, '~none~') is distinct from prev_journey_ref  then 1
            when step_secs > 0 and (step_km / (step_secs / 3600.0)) > 120          then 1
            -- Layover finished: it was standing, now it is not. The new journey
            -- starts with the first moving ping, which is what we want.
            when was_standing and not is_standing                                  then 1
            else 0
        end as is_journey_start
    from with_step

),

keyed as (

    select
        *,
        -- A running "sum of is_journey_start" would give every journey a
        -- distinct increasing number, but that number is only stable WITHIN
        -- one read: on an incremental run it restarts near zero for whatever
        -- vehicle has journeys in the (narrow) window being reprocessed,
        -- while a non-reprocessed older region of this same table still
        -- carries numbers from a wide, full-history read. A busy vehicle can
        -- rack up dozens of journey-starts in just the incremental window,
        -- so the two numbering schemes can coincidentally collide on the
        -- same suffix for two totally different physical journeys -- caught
        -- live as a duplicate ping_seq in int_pings_matched_to_stops (since removed, ADR-0008) the
        -- first time this ran as a true incremental (non-first) build.
        --
        -- journey_key has to be a property of the journey itself, not of how
        -- many journeys came before it in whatever slice happened to be
        -- read. Carrying the current journey's own start ping_ts FORWARD
        -- gives exactly that: the same physical journey always starts at the
        -- same instant no matter how wide a window it is read through.
        --
        -- max(case ...) rather than last_value(... ignore nulls): both are
        -- correct here (ping_ts is monotonic within the frame, so the max
        -- non-null value up to the current row IS the most recent one), but
        -- IGNORE NULLS window frames OOM'd the box outright at full 45M-row
        -- scale -- twice, on two different formulations -- while max() is
        -- the same accumulator shape as the sum() this replaces, which has
        -- run this exact scale repeatedly tonight without incident. NULLs
        -- need no special handling: max() already ignores them.
        {{ no_operator_sentinel('operator') }} || '|' || bus_id || '#' || cast(
            epoch_ms(
                max(case when is_journey_start = 1 then ping_ts end) over (
                    partition by {{ part }} order by {{ ord }}
                    rows between unbounded preceding and current row
                )
            ) as varchar
        ) as journey_key
    from flagged

),

measured as (

    select
        *,
        -- Distance travelled since the previous ping. Zero on the first ping of
        -- a journey, because there the lag() still points at the *previous*
        -- journey's last position (often a different town).
        case when is_journey_start = 1 then 0.0 else step_km end as hop_km,
        -- A hop counts as moving unless it is a shuffle (under 500 m) right
        -- after a stand (still within 200 m for 9 minutes), and it must be at
        -- least 50 m (~1 km/h) in a 3-minute bucket (#123). `not is_standing`
        -- was tried and rejected: is_standing (under 500 m in 9 min) also
        -- matches slow driving into a terminus (replay 30 Nov: -3.65%
        -- surviving journeys vs -0.72%).
        -- is_moving_hop feeds first/last_moving_seq in the final CTE.
        hop_km >= 0.05 and not (was_still and hop_km < 0.5) as is_moving_hop,
        row_number() over (partition by journey_key order by {{ ord }}) as ping_seq
    from keyed

),

final as (

    select
        journey_key,
        bus_id,
        line,
        feed_direction,
        operator,
        journey_ref,
        origin_ref,
        dest_ref,
        ping_ts,
        ping_local_date,
        hour_band,
        day_type,
        lat,
        lon,
        hop_km,
        origin_aimed_dep_ts,
        dest_aimed_arr_ts,
        ping_seq,
        -- Cumulative path length from the journey's first ping to this one.
        -- int_pings_measured_to_journey_end subtracts this from the journey
        -- total to get "how far is left"; int_journeys_shaped_and_directed
        -- takes its max as the path length.
        sum(hop_km) over (
            partition by journey_key order by {{ ord }}
            rows between unbounded preceding and current row
        ) as cum_km,
        min(ping_ts) over (partition by journey_key) as journey_start_ts,
        max(ping_ts) over (partition by journey_key) as journey_end_ts,
        count(*)     over (partition by journey_key) as journey_n_pings,
        -- A bus that is sitting at its terminus still reports. Those pings are
        -- part of the journey's row range but not part of its *running*, and
        -- leaving them on the end means every journey finishes with several
        -- minutes of "0 km remaining, still 6 minutes to go" -- which the
        -- regression absorbs into a large positive intercept. Marking the first
        -- and last genuinely moving ping lets int_journeys_shaped_and_directed
        -- trim both ends.
        -- Measured effect of trimming: r2 0.52 -> 0.69, intercept 1060s -> 749s.
        min(ping_seq) filter (where is_moving_hop)
            over (partition by journey_key) as first_moving_seq,
        max(ping_seq) filter (where is_moving_hop)
            over (partition by journey_key) as last_moving_seq
    from measured

),

filtered as (

    select *
    from final
    {% if is_incremental() %}
    -- Only the last 2 days are ever (re)written; the 1-day buffer read above
    -- was for lag() context only and never lands here.
    where ping_local_date >= (select max(ping_local_date) from {{ this }}) - interval '1 day'
    {% endif %}

)

select * from filtered
