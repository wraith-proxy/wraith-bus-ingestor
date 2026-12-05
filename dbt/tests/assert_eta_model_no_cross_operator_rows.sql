-- A Line number alone names no Line (docs/adr/0015): the ETA fallback may widen
-- from a Line to its Operator, never across Operators. So the only row whose
-- operator is '*' is the global one, with every other key column '*' as well.
--
-- A singular test is just a query that must return no rows. This one returns
-- every row that pools across Operators and is not the global row.

select
    operator, line, direction, day_type, hour_band
from {{ ref('eta_models') }}
where operator = '*'
  and not (line = '*' and direction = '*' and day_type = '*' and hour_band = '*')
