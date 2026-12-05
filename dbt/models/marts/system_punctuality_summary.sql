{#
  System-wide punctuality: one row, computed from every journey in
  int_journey_delays, not rolled up from line_punctuality_summary's rows. An
  average of Line medians is no median, so the headline on-time count, median
  and p90 are taken over all the per-journey delays at once (#134). On time is
  the is_on_time macro's window, the same one line_punctuality_summary counts
  with. dbt/publish_punctuality_summary.py ships this row to QuestDB unchanged.
#}

select
    cast(count(*) as bigint)                                          as n_journeys,
    cast(count(*) filter (where {{ is_on_time('delay_s') }}) as bigint) as on_time_journeys,
    cast(median(delay_s) as double)                                   as median_delay_s,
    cast(quantile_cont(delay_s, 0.9) as double)                       as p90_delay_s
from {{ ref('int_journey_delays') }}
-- The same 3-journey floor as the per-Line marts; it also means no journeys
-- at all publish no row, rather than one row of NULLs.
having count(*) >= 3
