# ADR 0013: Ontology moves to Apache Ossie with a local sidecar

**Status:** Accepted 2026-11-30
**Date:** 2026-11-30
**Related:** spec #74, spike #75, tickets #76-#82, [ADR-0011](0011-contract-first-dbt.md), [contracts](../contracts.md), [glossary](../GLOSSARY.md), `contracts/ontology.ossie.yaml`, `contracts/mapping.ossie.yaml`, `contracts/ontology.sidecar.yaml`, `contracts/ontology_check.py`, [ADR-0016](0016-the-ontology-resolves-live-line-spellings-through-the-reviewed-alias.md)

## Context

[ADR-0011](0011-contract-first-dbt.md) left the move of the ontology to Apache
Ossie's ontology spec undone. The ontology was a hand-written file in a private
format, and the Ossie semantic model beside it repeated its objects and links.
Two files could drift, and an agent could not read the private one with open
tooling.

Ossie's ontology spec (`0.3.0.dev0`) is pre-release and its schemas are closed:
an unknown key on a concept or a relationship is rejected. Not everything the
old file said has a place in it.

## Decision

1. **Ossie is the authored model.** `ontology.ossie.yaml` holds concepts, value
   types, relationships and derivations. `mapping.ossie.yaml` binds them to the
   datasets of `metrics.ossie.yaml`, whose fields read ODCS contract columns.
   The old file and the checks that read it are removed (#82).
2. **A local sidecar holds what Ossie cannot.** `ontology.sidecar.yaml` is keyed
   by Ossie names and holds only function pointers (`path::symbol`, and what
   each computes), plain enum lists for agent consumers, `row_grain` (which
   concepts' identifiers must equal the contract primary key) and display
   metadata that has no reader yet. No bindings, no nullability.
3. **Nullability stays in the contracts.** The ontology does not declare it.
4. **One validator, ours.** `contracts/ontology_check.py` walks the binding chain
   and runs as part of `contracts/validate.py`, which CI already calls.
5. **Many-to-many is native.** `lineServesLocality` is a relationship with no
   multiplicity. Its stop count is a second, ternary relationship,
   `stopsInLocality` (Line, Locality, StopCount), `ManyToOne`. No link entity
   was needed and there is no gap to record.
6. **Pins held.** apache/ossie
   `e53fda3c61ebe1bfb169e2c341529426fb348ee7` and apache/ossie-converters
   `c6ecd781c3ec43326432b00a938e5bfe24584877`. The converter was not exercised
   by this work; at its pin it targets an older, incompatible version of the
   spec. A bump is a separate ticket.

## What Ossie would need to grow to remove the sidecar

| Ossie would need | Sidecar content it would absorb |
|---|---|
| An extension slot on concepts and relationships | All metadata keyed by name |
| Per-concept `ai_context` and display names | `display_unread` |
| Typed functions | `functions` |
| A marker separating row-grain concepts from derived views | `row_grain` |
| A defined, parsed language for `requires` and `derived_by` | `enums`, which agents could then read from the constraint itself |

Revisit when a pin bump brings any of these.

## Alternatives considered

- **The mapping document's `nonportable_extensions`.** Free-form and accepted by
  the schema, but meant for vendor state that portable behaviour must not depend
  on, and the validator depends on this content.
- **Extra keys in the ontology root's `ai_context`.** Also accepted by the
  schema, but it is context for agents, not a place for pointers and checker
  input.

Neither attaches to a concept, so both would still need keying by name.

## Trade-offs

- **We re-implement validation.** Ossie's validator does not check completeness
  or the text of `requires` and `derived_by`. Ours checks completeness, accepts
  exactly two `requires` forms (`IN` and `REGEXP_LIKE`), resolves the dotted
  paths in `derived_by` but does not parse the rest of it, and carries its own
  closed-key allowlist. CI does not run Ossie's validator; the spike ran it on a
  hand-converted slice. A spec bump means updating our allowlist by hand.
- **An identifier part cannot be null.** A row with no operator forms no object,
  and Journey loses rows with any null identifier part. The check warns about
  each optional identifier column.
- **`vehicleWorking` stays weak.** It has no multiplicity and no mapping, and is
  derived by joining operator, journey reference and line. That can still match
  more than one Journey, and the feed can leave a vehicle on a finished one.
- **Pooled `eta_models` rows** (`line='*'`) map through
  `travelTimeModelForLine` to a nominal Line that is not a published service.
- **One-to-many links are reversed.** Ossie has only `ManyToOne` and
  `OneToOne`, so `lineStopOnLine`, `travelTimeModelForLine` and
  `punctualityProfileForLine` are declared on the many side.
- **Display names are in the sidecar.** Spec #74 said they would stay on the
  concepts; the schema forbids it. Descriptions and `verbalizes` stay on the
  concepts, and cross-cutting agent guidance is in the root `ai_context`.
- **Function signatures are gone.** The old file listed each function's inputs
  and outputs; neither is kept. Outputs survive only as `computes`, where a
  function supplies a relationship, so `searchLocalities` and `routeGeometry`
  record none, and no function records its inputs.
- **Other things dropped.** The empty `actionTypes` list (its note is in the
  root `ai_context`) and the old file's header: `apiVersion`, `id`, `version`,
  `status` and `domain`.
- **One deliberate duplicate.** Enum lists repeat the `IN` constraints; the
  check fails when they differ.
