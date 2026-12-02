# ADR 0012: Streaming side channel on Redpanda

**Status:** Accepted 2026-11-29
**Date:** 2026-11-29
**Related:** map #85, research #86-#90, spec #99, tickets #100-#105, [ADR-0007](0007-parquet-archive.md), [ADR-0011](0011-contract-first-dbt.md), [contracts](../contracts.md), [glossary](../GLOSSARY.md), `contracts/bus-positions.odcs.yaml`, `contracts/avsc.py`

## Context

The ingestor polls the BODS SIRI-VM feed and writes every **Position report**
straight to QuestDB over ILP. That works, but there is no streaming layer, no
typed contract at the point where data is produced, and no way to replay what
was produced.

The owner wants hands-on experience they can name with the tools enterprise
streaming teams use every day: a Kafka-API broker, a schema registry, Avro,
consumer groups, offsets, consumer lag, dead-letter queues and lag
observability. It has to be built on this real pipeline, shaped as closely to
enterprise practice as one home server allows, and it must not put the live
table, the Parquet archive (ADR-0007) or the nightly dbt build at risk. The box
is shared: QuestDB, OSRM and the nightly build already compete for its RAM.

## Decision

1. **A side channel, not the live path.** The ingestor keeps its direct ILP
   write to `bus_positions`, unchanged; that table stays the system of record.
   The stream is additive: the ingestor also publishes each Position report as
   one Avro record to the `bus-positions` topic, keyed by operator plus bus id.
   A failed publish is logged and dropped, never retried or buffered, so a
   broker outage cannot slow or stop the QuestDB write. Feeding the live table
   only from the topic is deferred until the shadow-table comparison has
   numbers.
2. **Redpanda, one node.** Image pinned to `v26.2.7`, started with
   `--mode dev-container --smp 1 --memory 1G`: one core and about 1 GB. One
   container gives the Kafka API, a schema registry and Prometheus metrics. The
   meaning of `--memory` was not confirmed from primary sources (#87), so real
   memory use is checked on the box.
3. **Contract-first Avro.** The Avro schema is generated from
   `contracts/bus-positions.odcs.yaml` by `contracts/avsc.py`, with a drift
   check in CI, in the same way as the dbt layers in ADR-0011. The contract
   stays the single source of truth; the schema is never edited by hand.
4. **Schemas are registered only through a manual gate.** The producer runs with
   `auto.register.schemas=false`. The gate generates the schema, checks it for
   compatibility against the registry, and only then registers it. The subject
   `bus-positions-value` is set to BACKWARD.
5. **Publish time, not record time** (amended 2026-11-30). The shadow table
   `bus_positions_stream` uses the Kafka record's time as its designated
   timestamp, with `DEDUP UPSERT KEYS(timestamp, operator, bus_id)`. It keeps one
   row per published report, like the live table (one per new report since
   [ADR-0014](0014-write-each-position-report-once.md), one per poll before), and the record time (SIRI RecordedAtTime)
   stays in `recorded_at`. A replayed record carries the same timestamp and offset, so
   it overwrites its row: at-least-once delivery into an idempotent sink. The
   original decision stamped rows with the record time, so that a republished
   report collapsed to one row (#90). Reports arrive hours old, so nearly every
   batch merged into the middle of the day's partition: QuestDB wrote 675 rows for
   each row it received, saturated the SSD and set off false alerts.
   Amended again the same day: the Kafka timestamp is in milliseconds and about 13
   records share each one, so a batch started on the stamp the last one ended on
   and dedup still rewrote the partition tail (637x). The stamp is now the publish
   second plus the offset as microseconds (`shadow_stamp_us`): unique, forward-moving
   and replay-stable, measured at 1x in steady state on a 200k-row test table. It
   steps back once per million offsets, one tail rewrite each time.
6. **Dead letters, not retries, for what can never succeed.** A record that
   fails Avro serialisation (produce stage) or can never be written (consume
   stage) becomes a dead letter: raw bytes to `bus-positions-dlq`, and a row in
   `stream_dead_letters` for Grafana. Transient failures are retried with
   backoff and not committed, so an outage grows lag and then drains.
7. **Lag is measured by the broker.** Prometheus scrapes Redpanda's consumer-group
   lag metrics (#86), so lag still shows when the consumer itself is down.

## How the concepts map to the enterprise stack

| Here | Enterprise counterpart |
|---|---|
| Python consumer writing ILP to the shadow table | Kafka Connect sink connector |
| Redpanda's built-in schema registry | Confluent Schema Registry |
| Redpanda consumer-group lag metrics, scraped by Prometheus | Burrow, kminion or kafka-lag-exporter |
| DLQ topic with reason, stage and origin headers | Kafka Connect `errors.deadletterqueue` with `__connect.errors.*` headers |
| Manual register gate, `auto.register.schemas=false` | Schemas registered by CI, producers never auto-register |

The point of the mapping is that each skill carries over: the client
(`confluent-kafka`), the Avro wire format and the registry REST API are the
same ones used against Confluent.

## Alternatives rejected

- **Apache Kafka + Confluent Schema Registry + Kafka Connect.** The real
  enterprise stack, but three JVMs at about 3 GB together, on a home server
  already shared with QuestDB, OSRM and the nightly build. Rejected on RAM.
- **Apache Kafka + Apicurio Registry.** Swaps only the registry; the broker and
  the registry are still JVMs. Rejected on RAM for the same reason.

## Licence

Redpanda's core is BSL 1.1. Its Additional Use Grant permits any use except
offering a streaming or queueing service to third parties, and each release
becomes Apache 2.0 four years after it ships. Self-hosting for personal use is
permitted (#87). No enterprise features are used: no Tiered Storage, no schema
registry authorization, no RBAC. The clients are permissive: `confluent-kafka`
is Apache-2.0 and the bundled librdkafka BSD-2-Clause (#88).

## Consequences

- The live table, the archive, the dbt build and the API do not depend on the
  broker. Stopping Redpanda costs only the stream.
- Dev-container mode skips fsync, so a host crash can lose recent records in
  the topic. Acceptable for a side channel: the ingestor is the source and the
  live table is untouched.
- A contract change now also needs a regenerated Avro schema and a deliberate
  registration; a change that breaks BACKWARD compatibility is refused by the
  registry.
- The shadow table and the live table use different timestamps (publish time
  against receive time), so any comparison between them must allow for that
  and is not an exact row match.
- Dead letters are at least once on the DLQ topic: if the table write fails after the
  topic has confirmed the batch's dead letters, the batch is retried and the topic can
  carry duplicates; the dead-letter table is a plain append.
- Single partition, no replication, no TLS or SASL: these do not fit one home
  server, so partitioning, rebalancing and broker security are not practised
  here.
- The client wheel adds about 46 MB to the ingestor image (#88).
