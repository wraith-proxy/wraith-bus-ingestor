# ADR 0015: The ETA fallback stays within the Operator

**Status:** Accepted 2026-12-05
**Date:** 2026-12-05
**Related:** ticket #135, spec #134, [ADR-0010](0010-eta-from-daily-statistics-and-3-day-hot-window.md), [ADR-0011](0011-contract-first-dbt.md), [glossary](../GLOSSARY.md), `dbt/models/marts/eta_models.sql`

## Context

Under the glossary a Line is Operator plus Line number, and a Line number alone
names no Line. `eta_models` still had five fallback rungs keyed `('*', line,
...)` that pooled every Operator's Line with that number. When an Operator's
Line had too few journeys for its own model, its buses took an ETA fitted over
someone else's service. On 2026-12-05, 70 of 11,500 live buses (0.6%) were on
those rows, and 31 more were on the global row.

## Decision

The fallback ladder is nine rungs and never leaves the Operator until the last:

1. `(operator, line, direction, day_type, hour_band)`
2. `(operator, line, direction, day_type, *)`
3. `(operator, line, direction, *, hour_band)`
4. `(operator, line, direction, *, *)`
5. `(operator, line, *, *, *)`
6. `(operator, *, *, day_type, hour_band)`
7. `(operator, *, *, *, hour_band)`
8. `(operator, *, *, *, *)`
9. `(*, *, *, *, *)`, the global row

Rungs 6 to 8 are operator-wide estimates. The five line-pooled rungs are gone.
The only row whose operator is `'*'` is the global one. Rows keep the five-column
key, with `'*'` for columns outside the grain. Pings with no Operator (before
2026-09-12) feed only the global row.

A metric over `eta_models` must exclude rollup rows: operator `'*'` or line
`'*'` (ADR-0011 item 6, amended). Data tests pin the rule:
`assert_eta_model_no_cross_operator_rows`, the grain-uniqueness test, the
global-fallback test, and the raw-fit test, which now checks the coarsest
operator rung and the global row.

## Consequences

ETA error for the Lines that were affected (cells that used a pooled row):

| | In-sample RMSE | Out-of-sample RMSE |
|---|---|---|
| Pooled rows (before) | 12.1 min | 13.27 min |
| Global row only | 14.25 min | 14.47 min |
| Operator-wide (this decision) | 10.63 min | 10.58 min |

The operator-wide ladder beat the old pooled one in 10 of 10 train/test splits.

- About 23,624 pooled rows are replaced by about 3.4k operator-wide rows, so the
  table shrinks.
- A bus whose Operator has too little history for any of its own rungs falls to
  the global row, as before.
- `eta_model_summary` already excludes rollup rows, so its figures do not change
  meaning; its counts shift only by the rows no longer produced.
- The contract text for `eta_models` changed (patch version), with no column
  change.
