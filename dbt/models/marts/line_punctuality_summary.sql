{#
  Punctuality per Line (operator, line): one row per Line, computed from its
  journeys in int_journey_delays, not rolled up from line_punctuality's cells.
  A median of cell medians is no median, so every figure here is taken over
  the Line's own per-journey delays (#134).

  On time is the DfT Traffic Commissioner standard for local bus services: no
  more than 1 minute early and no more than 5 minutes 59 seconds late, both
  ends included. This is the only place the window is defined;
  dbt/publish_punctuality_summary.py ships these rows to QuestDB unchanged and
  the API reads them from there.
  https://www.stoneking.co.uk/literature/e-bulletins/punctuality-and-reliability-bus-services-what-are-rules-and-what-traffic
#}

select
    operator,
    line,
    cast(count(*) as bigint)                                             as n_journeys,
    cast(count(*) filter (where delay_s between -60 and 359) as bigint)  as on_time_journeys,
    cast(median(delay_s) as double)                                      as median_delay_s,
    cast(quantile_cont(delay_s, 0.9) as double)                          as p90_delay_s
from {{ ref('int_journey_delays') }}
group by operator, line
-- The same 3-journey floor as line_punctuality, per Line here.
having count(*) >= 3
