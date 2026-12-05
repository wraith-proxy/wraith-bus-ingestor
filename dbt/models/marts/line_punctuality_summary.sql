{#
  Punctuality per Line (operator, line): one row per Line, computed from its
  journeys in int_journey_delays, not rolled up from line_punctuality's cells.
  A median of cell medians is no median, so every figure here is taken over
  the Line's own per-journey delays (#134).

  On time is the is_on_time macro's window (the DfT Traffic Commissioner
  standard), the same one system_punctuality_summary counts with.
  dbt/publish_punctuality_summary.py ships these rows to QuestDB unchanged and
  the API reads them from there.
#}

select
    operator,
    line,
    cast(count(*) as bigint)                                            as n_journeys,
    cast(count(*) filter (where {{ is_on_time('delay_s') }}) as bigint) as on_time_journeys,
    cast(median(delay_s) as double)                                     as median_delay_s,
    cast(quantile_cont(delay_s, 0.9) as double)                         as p90_delay_s
from {{ ref('int_journey_delays') }}
group by operator, line
-- The same 3-journey floor as line_punctuality, per Line here.
having count(*) >= 3
