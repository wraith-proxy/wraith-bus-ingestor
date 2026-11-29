"""Publish Position reports to the stream, beside the ingestor's direct QuestDB write.

The streaming side channel (ADR-0012) is additive: bus_positions stays the system of record.
Publishing happens after the QuestDB post, so it can never fail or reorder that write. It
never raises and never waits for the broker (records are queued in librdkafka and delivered
in the background). Its only waits are bounded: the schema registry (one 2 s attempt, until
the schema is cached) and best-effort produce-stage dead letters (2 s per QuestDB call), so
in the worst case it adds a few seconds to a poll. When KAFKA_BOOTSTRAP is unset it does
nothing at all.

Records are Avro, serialised against the schema already registered for the topic's subject
(ops/schema_gate.py registers it; this client never does), keyed by operator and bus id.
A row that cannot be serialised because of its own values (no record time, say) becomes a
produce-stage dead letter (ingestor/deadletter.py), recorded best effort.

Environment:
    KAFKA_BOOTSTRAP: Broker bootstrap servers; unset disables publishing.
    SCHEMA_REGISTRY_URL: Schema registry base URL (default: the loopback host port).
    STREAM_TOPIC: Topic to publish to (default bus-positions).
    QUESTDB_URL: QuestDB HTTP base URL, for the dead-letter table (required when enabled).
    STREAM_DLQ_TOPIC, STREAM_DLQ_TABLE: see ingestor/deadletter.py.
"""

import logging
import os
from dataclasses import dataclass

from deadletter import PRODUCE, SERIALISE_FAILED, DeadLetter, DeadLetters
from positions import record_key

# confluent_kafka (the `stream` extra) is imported only where a publisher is actually built
# or used, so the ingestor imports and runs without it when KAFKA_BOOTSTRAP is unset.

log = logging.getLogger("stream")

DEFAULT_REGISTRY = "http://127.0.0.1:18081"
DEFAULT_TOPIC = "bus-positions"

# librdkafka settings. A record that cannot be delivered within 30 s is given up on (and
# counted) rather than queued forever; the queue cap bounds memory at roughly five polls of
# the whole GB feed; a short linger batches each poll's burst; zstd shrinks the repetitive
# symbols well.
PRODUCER_CONF = {
    "message.timeout.ms": 30000,
    "queue.buffering.max.messages": 100000,
    "linger.ms": 100,
    "compression.type": "zstd",
}
# Serialise with the latest registered version, and never register one from here: the
# schema changes only through the register gate, which enforces BACKWARD compatibility.
SERIALIZER_CONF = {"auto.register.schemas": False, "use.latest.version": True}
# Seconds per registry request; the schema is fetched once and then cached.
REGISTRY_TIMEOUT_S = 2
# The producer's registry client: one attempt per request, never the client's default of
# three retries with backoff. The poll loop waits for publish(), so a hung registry may
# cost one bounded attempt per poll, never tens of seconds; the batch is dropped and the
# next poll tries again.
PRODUCER_REGISTRY_CONF = {"timeout": REGISTRY_TIMEOUT_S, "max.retries": 0}


def quiet_http_logs():
    """Hold the HTTP client loggers to WARNING: the registry client logs every request at INFO.

    Called once by each entry point (ingest.py, consume.py) after it configures logging.
    """
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)


@dataclass(frozen=True)
class PublishStats:
    """What one publish() call did with its rows.

    Attributes:
        queued: Records handed to the producer for delivery.
        invalid: Rows that could not be serialised because of their own values, set
            aside as produce-stage dead letters.
        dropped: Rows given up on because the registry or the producer queue was not
            available (broker or registry trouble, not the row's fault).
        delivery_failed: Earlier records reported undeliverable since the previous call.
    """

    queued: int = 0
    invalid: int = 0
    dropped: int = 0
    delivery_failed: int = 0


class Publisher:
    """Publishes Position report rows to one topic; disabled when built without a producer.

    Build it with Publisher.from_env(). A disabled publisher accepts rows and does nothing.
    """

    def __init__(self, producer=None, serialise=None, topic=DEFAULT_TOPIC, dead_letters=None):
        """Wrap a producer and a value serialiser, or neither for a disabled publisher.

        Args:
            producer: A confluent_kafka Producer, or None to disable publishing.
            serialise: Value serialiser for the topic, called as serialise(row) -> bytes.
            topic: Topic to publish to.
            dead_letters: Produce-stage deadletter.DeadLetters (required with a producer).
        """
        self._producer = producer
        self._serialise = serialise
        self._topic = topic
        self._dead_letters = dead_letters
        self._delivery_failed = 0

    @classmethod
    def from_env(cls, environ=None):
        """Build the publisher the environment describes.

        Args:
            environ: Mapping to read instead of os.environ (tests).

        Returns:
            A Publisher, disabled (and logged as such once) when KAFKA_BOOTSTRAP is unset.
        """
        env = os.environ if environ is None else environ
        bootstrap = env.get("KAFKA_BOOTSTRAP")
        if not bootstrap:
            log.info("Stream publishing disabled: KAFKA_BOOTSTRAP is not set")
            return cls()
        from confluent_kafka import Producer
        from confluent_kafka.schema_registry import SchemaRegistryClient
        from confluent_kafka.schema_registry.avro import AvroSerializer
        from confluent_kafka.serialization import MessageField, SerializationContext

        registry = SchemaRegistryClient(
            {"url": env.get("SCHEMA_REGISTRY_URL", DEFAULT_REGISTRY), **PRODUCER_REGISTRY_CONF}
        )
        topic = env.get("STREAM_TOPIC", DEFAULT_TOPIC)
        producer = Producer({"bootstrap.servers": bootstrap, **PRODUCER_CONF})
        dead_letters = DeadLetters.from_env(PRODUCE, producer, env)
        try:
            dead_letters.ensure_table()
        except Exception as exc:
            # Not fatal: the ingestor must start without QuestDB's DDL; the first dead
            # letter tries again.
            log.warning("Dead-letter table not created yet (%s: %s)", exc.__class__.__name__, exc)
        log.info("Stream publishing to %s on %s", topic, bootstrap)
        avro = AvroSerializer(registry, None, conf=SERIALIZER_CONF)
        ctx = SerializationContext(topic, MessageField.VALUE)
        return cls(producer, lambda row: avro(row, ctx), topic, dead_letters)

    @property
    def enabled(self):
        """Whether rows are actually published."""
        return self._producer is not None

    def publish(self, rows):
        """Queue one record per row; never raises, never waits for delivery.

        A hung registry or QuestDB costs at most a few seconds (see the module docstring).
        Problems are logged as one line per call with counts, never one line per record.

        Args:
            rows: Position report rows (positions.from_activity), recorded_at required.

        Returns:
            The PublishStats for this call.
        """
        if not self.enabled:
            return PublishStats()
        from confluent_kafka.serialization import SerializationError

        queued = dropped = 0
        letters = []
        first_error = None
        for i, row in enumerate(rows):
            try:
                value = self._serialise(row)
            except (TypeError, ValueError, SerializationError) as exc:
                # The row's own values do not fit the schema: no retry can help.
                letters.append(DeadLetter.produced(row, self._topic, SERIALISE_FAILED, exc))
                first_error = first_error or exc
                continue
            except Exception as exc:
                # The registry is unreachable or has no schema for the subject: every other
                # row would fail (and wait) the same way, so give up on the rest of the batch.
                dropped += len(rows) - i
                first_error = first_error or exc
                break
            try:
                self._producer.produce(
                    self._topic,
                    key=record_key(row).encode(),
                    value=value,
                    on_delivery=self._on_delivery,
                )
                queued += 1
            except Exception as exc:  # BufferError (queue full) or KafkaException
                dropped += 1
                first_error = first_error or exc
        self._dead_letters.record(letters)  # best effort: never raises, never waits
        self._producer.poll(0)  # run delivery callbacks for earlier records; never blocks
        stats = PublishStats(queued, len(letters), dropped, self._take_delivery_failures())
        self._log(stats, first_error)
        return stats

    def close(self, timeout=5.0):
        """Flush outstanding records, waiting at most `timeout` seconds (shutdown only).

        Args:
            timeout: Seconds to wait for delivery.

        Returns:
            The number of records not delivered, still queued or failed since the last
            publish() (0 when everything was delivered).
        """
        if not self.enabled:
            return 0
        remaining = self._producer.flush(timeout)
        failed = self._take_delivery_failures()
        if remaining or failed:
            log.warning("Stream close: %d undelivered, %d delivery failures", remaining, failed)
        return remaining + failed

    def _on_delivery(self, err, msg):
        if err is not None:
            self._delivery_failed += 1

    def _take_delivery_failures(self):
        failed, self._delivery_failed = self._delivery_failed, 0
        return failed

    def _log(self, stats, error):
        if stats.invalid or stats.dropped or stats.delivery_failed:
            log.warning(
                "Stream: published %d, invalid %d, dropped %d, delivery failures %d (first: %s)",
                stats.queued,
                stats.invalid,
                stats.dropped,
                stats.delivery_failed,
                f"{error.__class__.__name__}: {error}" if error else "delivery",
            )
        else:
            log.info("Stream: published %d", stats.queued)
