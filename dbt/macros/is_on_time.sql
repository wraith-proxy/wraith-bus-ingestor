{#
  On time is the DfT Traffic Commissioner standard for local bus services: no
  more than 1 minute early and no more than 5 minutes 59 seconds late, both
  ends included. This is the only place the window is defined: the per-Line
  and system punctuality marts both count with it, and the publisher and the
  API only ship and read their counts.
  https://www.stoneking.co.uk/literature/e-bulletins/punctuality-and-reliability-bus-services-what-are-rules-and-what-traffic
#}
{% macro is_on_time(delay_expr) -%}
({{ delay_expr }} between -60 and 359)
{%- endmacro %}

{# The four figures both punctuality summary marts select, over int_journey_delays' delay_s. #}
{% macro punctuality_figures() -%}
    cast(count(*) as bigint)                                            as n_journeys,
    cast(count(*) filter (where {{ is_on_time('delay_s') }}) as bigint) as on_time_journeys,
    cast(median(delay_s) as double)                                     as median_delay_s,
    cast(quantile_cont(delay_s, 0.9) as double)                         as p90_delay_s
{%- endmacro %}
