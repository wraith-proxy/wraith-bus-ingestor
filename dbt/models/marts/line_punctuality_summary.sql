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
    {{ punctuality_figures() }}
from {{ ref('int_journey_delays') }}
group by operator, line
-- The same journey floor as line_punctuality, per Line here.
having count(*) >= {{ var('min_punctuality_journeys') }}
