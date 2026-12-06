# ADR 0016: The ontology resolves live Line spellings through the reviewed alias

**Status:** Accepted 2026-12-06
**Date:** 2026-12-06
**Related:** issue #143, spec #145, tickets #148, #149, #150, [ADR-0008](0008-published-timetables-vs-inferred-routes.md) (h)(ii) and (h)(iii), [ADR-0013](0013-ontology-moves-to-apache-ossie-with-a-local-sidecar.md), [ADR-0015](0015-eta-fallback-stays-within-the-operator.md), [glossary](../GLOSSARY.md) "Line alias", `contracts/ontology.ossie.yaml`, `contracts/mapping.ossie.yaml`, `contracts/metrics.ossie.yaml`, `contracts/ontology_check.py`, `contracts/gtfs-timetable.odcs.yaml`, `gtfs/build_alias.py`, `gtfs/patterns.sql`, `gtfs/fetch.py`

## Context

The glossary says a Line is Operator plus Line number. The ontology keyed
`Line` by the Line number alone. So a Journey, a travel-time model or a
punctuality profile could attach to another Operator's Line with the same
number, and the `Line` key was not unique in its table.

Re-keying alone is not enough. The live feed and the published timetable
sometimes spell the same Line differently. Journeys and the marts carry the
live spelling; the timetable carries its own. Under a pair key every Line alias
stops resolving. That includes all of Nottingham City Transport (NCTR): the
feed's `NT1` is the timetable's `1`. Without the NCTR rule, 62 of 62 NCTR
keys missed the timetable when counted for spec #145 on 2026-12-06. Four of
the 28 rows of `gtfs/alias_review.csv` (reviewed 2026-09-20) change the
Operator, not the number (BORD to PERY on `B1`, MDCL to DIAM on `66`).

## Decision

1. **A Line is (operatorRef, lineId) in the timetable's spelling.** `Line`
   reads `gtfs_lines`, one row per Line, so its key is unique.
2. **One mechanism resolves live spellings.** The `LineSpelling` dataset reads
   `gtfs_line_resolved`, keyed by the live pair. It holds every timetable Line
   mapped to itself plus every row of `gtfs_line_alias`, which holds only rule
   and reviewed rows (ADR-0008 (h)(ii) and (h)(iii)). A direct match always
   wins. It is a many-to-one lookup, not a join table like `LineLocality`.
3. **Three links cross from live to timetable spelling.** `journeyOnLine`,
   `lineHasTravelTimeModel` and `lineHasPunctualityProfile` each join the live
   (operatorRef, lineId) to `LineSpelling`, then take the shared
   `lineSpellingIsLine` hop to `Line`. Both hops are many-to-one, so the links
   stay many-to-one.
4. **Timetable-only links join on the pair.** `lineCallsAt` and
   `lineLocalityIsLine` join on (operatorRef, lineId) directly. `LineLocality`
   is keyed (operatorRef, lineId, localityNorm).
5. **`vehicleWorking` compares live to live** (#149). A Vehicle and its Journey
   share the live spelling, so London, which has no timetable, still matches.
6. **The mapping states the live pair as a value.** A Journey, a travel-time
   model and a punctuality profile each map their live (operatorRef, lineId) as
   values, and the model and the profile are identified by them. No source maps
   a link to `Line`. The `LineSpelling` concept is mapped once, from the
   `LineSpelling` dataset alone, with `spellingOfLine` to `Line`. Line identity
   is derived through it: the three crossing links each carry a `derived_by`
   from the live pair through `LineSpelling` to `Line`. The joins of decision 3
   are its executable form.
7. **The checker guards the keys.** Every join must land on the full primary key
   of its target, so a join on half of Line's key fails.

## Consequences

- An NCTR Journey on live `NT1` runs on the timetable's NCTR Line `1`, and
  BORD `B1` reaches PERY `B1`.
- A live spelling the timetable does not know resolves to no Line. So do rows
  with no Operator (before 2026-09-12), and the operator-wide and global `'*'`
  rows of `eta_models`, because no live spelling is `'*'`: the timetable
  refresh drops a route named `'*'`.
- Only rule and reviewed aliases enter Line identity. Unreviewed learned guesses
  never do.
- ADR-0008 (h)(ii) says nothing reads the alias table yet. That is stale: the
  backend reads it, and now the ontology does too, through the resolver.

## Alternatives considered

- **Accept the gap and document it.** Every aliased Line, Nottingham's whole
  network among them, would drop out of the ontology.
- **Re-key Line to the live spelling.** It breaks the timetable-only links
  (`lineCallsAt`, `lineLocalityIsLine`), whose tables carry the timetable's
  spelling.
- **Compute the crossing links in the sidecar.** It removes links that are
  mapped today and hides the join from anything that reads the semantic model.
