{#
  ETA model fit at a glance: one row over eta_models, taken by dbt rather than
  by the publisher (#139). Only the real per-Operator-Line models count; the
  rollup rows (operator '*' or line '*') fit the same pings again at a coarser
  grain, so counting them would weight those pings twice (ADR-0011 item 6).
  With no real model the row is still there: n_models 0 and the figures NULL.
  dbt/publish_punctuality_summary.py ships this row to QuestDB unchanged.
#}

select
    avg(r2) as avg_r2,
    -- A model this weak is not wrong to publish (eta_models' own fallback
    -- chain handles a bad regression); the share is how much of the ETA
    -- surface runs on a weak fit. The cutoff is a chosen one, a project var.
    100.0 * count(*) filter (where r2 < {{ var('weak_fit_r2_cutoff') }})
        / nullif(count(*), 0) as pct_weak_fit,
    avg(mean_speed_kmh) as avg_speed_kmh,
    count(*) as n_models
from {{ ref('eta_models') }}
where operator <> '*' and line <> '*'
