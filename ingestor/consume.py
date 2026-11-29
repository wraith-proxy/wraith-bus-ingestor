"""The stream's shadow sink: consume Position reports and write them to bus_positions_stream.

The ghost-stream-consumer process (ADR-0012). At-least-once: a batch's offsets are committed
only after QuestDB has accepted the batch, and a replayed batch is harmless because the
shadow table deduplicates on (timestamp, operator, bus_id), with the record time (SIRI
RecordedAtTime) as its designated timestamp. A transient failure (QuestDB or the registry
unreachable) retries the same batch with backoff and commits nothing; anything else crashes
the process, and the restart policy brings it back at the last committed offset.

Environment:
    KAFKA_BOOTSTRAP: Broker bootstrap servers (required).
    SCHEMA_REGISTRY_URL: Schema registry base URL (default: the loopback host port).
    QUESTDB_URL: QuestDB HTTP base URL (required).
    STREAM_TOPIC: Topic to consume (default bus-positions).
    STREAM_GROUP: Consumer group (default bus-positions-shadow-sink).
    STREAM_TABLE: Shadow table (default bus_positions_stream).
"""

import logging
import os
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2
import requests
from confluent_kafka import Consumer, KafkaException, TopicPartition
from confluent_kafka.schema_registry import SchemaRegistryClient
from confluent_kafka.schema_registry.avro import AvroDeserializer
from confluent_kafka.schema_registry.error import SchemaRegistryError
from confluent_kafka.serialization import MessageField, SerializationContext
from positions import to_ilp

log = logging.getLogger("consume")

DEFAULT_REGISTRY = "http://127.0.0.1:18081"
DEFAULT_TOPIC = "bus-positions"
DEFAULT_GROUP = "bus-positions-shadow-sink"
DEFAULT_TABLE = "bus_positions_stream"
REGISTRY_TIMEOUT_S = 5
QUESTDB_TIMEOUT_S = 10

# The live table's columns and types, in its own order (SHOW CREATE TABLE bus_positions), so
# the shadow is a like-for-like copy. test_consume.py holds it to the contract.
SHADOW_COLUMNS = (
    ("bus_id", "SYMBOL"),
    ("lat", "FLOAT"),
    ("lon", "FLOAT"),
    ("bearing", "FLOAT"),
    ("timestamp", "TIMESTAMP"),
    ("line", "SYMBOL"),
    ("operator", "SYMBOL"),
    ("direction", "SYMBOL"),
    ("journey_ref", "SYMBOL"),
    ("origin_aimed_dep", "LONG"),
    ("published_line", "SYMBOL"),
    ("origin_ref", "SYMBOL"),
    ("origin_name", "SYMBOL"),
    ("dest_ref", "SYMBOL"),
    ("dest_name", "SYMBOL"),
    ("block_ref", "SYMBOL"),
    ("dest_aimed_arr", "LONG"),
    ("recorded_at", "LONG"),
)
# Stricter than the live table's (bus_id, timestamp): bus ids repeat across operators.
DEDUP_KEYS = ("timestamp", "operator", "bus_id")


def shadow_ddl(table):
    """The CREATE TABLE for a shadow table.

    Pre-created rather than left to ILP auto-create, which would make a table without dedup
    and with inferred (DOUBLE, not FLOAT) column types (research #90).

    Args:
        table: Table name.

    Returns:
        The idempotent DDL statement.
    """
    columns = ", ".join(f"{name} {kind}" for name, kind in SHADOW_COLUMNS)
    return (
        f"CREATE TABLE IF NOT EXISTS {table} ({columns}) timestamp(timestamp) "
        f"PARTITION BY DAY WAL DEDUP UPSERT KEYS({', '.join(DEDUP_KEYS)});"
    )


def is_transient(exc):
    """Whether a failure is worth retrying unchanged: the sink or the registry is away.

    Args:
        exc: The exception a decode or a write raised.

    Returns:
        True for connection errors, timeouts and HTTP 5xx from QuestDB or the registry;
        False for anything else, which a retry would only repeat.
    """
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, httpx2.TransportError)):
        return True
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code >= 500
    if isinstance(exc, SchemaRegistryError):
        return exc.http_status_code >= 500
    return False


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _epoch_ms(stamp):
    """Avro timestamp-millis decodes to a datetime; the column holds epoch milliseconds."""
    return (stamp - _EPOCH) // timedelta(milliseconds=1)


@dataclass
class QuestSink:
    """Writes rows to one QuestDB table over ILP/HTTP.

    Attributes:
        url: QuestDB HTTP base URL.
        table: Table name.
    """

    url: str
    table: str

    def ensure_table(self):
        """Create the table if it does not exist.

        Raises:
            requests.RequestException: QuestDB refused the DDL or could not be reached.
        """
        r = requests.get(
            f"{self.url}/exec", params={"query": shadow_ddl(self.table)}, timeout=QUESTDB_TIMEOUT_S
        )
        r.raise_for_status()

    def write(self, rows):
        """Write rows in one ILP request, each stamped with its own record time.

        Args:
            rows: Position report rows; recorded_at (epoch ms) becomes the designated
                timestamp, so a replayed row lands on the same key and is deduplicated.

        Raises:
            requests.RequestException: QuestDB rejected the batch or could not be reached.
        """
        body = "".join(
            to_ilp(row, self.table, ts_ns=row["recorded_at"] * 1_000_000) + "\n" for row in rows
        )
        r = requests.post(f"{self.url}/write", data=body.encode(), timeout=QUESTDB_TIMEOUT_S)
        r.raise_for_status()


class ShadowConsumer:
    """Poll, decode, write one batch to the sink, commit; drivable in-process for tests."""

    def __init__(
        self,
        consumer,
        deserialise,
        sink,
        topic=DEFAULT_TOPIC,
        *,
        batch_size=500,
        poll_timeout_s=1.0,
        backoff_s=1.0,
        backoff_cap_s=30.0,
    ):
        """Wire a Kafka consumer, a value deserialiser and a sink together.

        Args:
            consumer: A confluent_kafka Consumer with enable.auto.commit off; not yet
                subscribed (prepare() subscribes it).
            deserialise: Value deserialiser, called as deserialise(bytes, SerializationContext).
            sink: Where rows go, e.g. a QuestSink (ensure_table() and write(rows)).
            topic: Topic to consume.
            batch_size: Most records per poll, and so per sink write.
            poll_timeout_s: Seconds one poll waits for records.
            backoff_s: First retry delay after a transient failure; doubles per retry.
            backoff_cap_s: Largest retry delay.
        """
        self._consumer = consumer
        self._deserialise = deserialise
        self.sink = sink
        self.topic = topic
        self._batch_size = batch_size
        self._poll_timeout_s = poll_timeout_s
        self._backoff_s = backoff_s
        self._backoff_cap_s = backoff_cap_s

    @classmethod
    def from_env(cls, environ=None, **kwargs):
        """Build the consumer the environment describes.

        Args:
            environ: Mapping to read instead of os.environ (tests).
            **kwargs: Passed on to the constructor (batch size, poll timeout, backoff).

        Returns:
            A ShadowConsumer, not yet prepared.
        """
        env = os.environ if environ is None else environ
        registry = SchemaRegistryClient(
            {
                "url": env.get("SCHEMA_REGISTRY_URL", DEFAULT_REGISTRY),
                "timeout": REGISTRY_TIMEOUT_S,
            }
        )
        consumer = Consumer(
            {
                "bootstrap.servers": env["KAFKA_BOOTSTRAP"],
                "group.id": env.get("STREAM_GROUP", DEFAULT_GROUP),
                # Offsets are committed by hand, only after the sink has the batch.
                "enable.auto.commit": False,
                "auto.offset.reset": "earliest",
            }
        )
        sink = QuestSink(env["QUESTDB_URL"].rstrip("/"), env.get("STREAM_TABLE", DEFAULT_TABLE))
        topic = env.get("STREAM_TOPIC", DEFAULT_TOPIC)
        return cls(consumer, AvroDeserializer(registry), sink, topic, **kwargs)

    def prepare(self, stop=None):
        """Create the shadow table (retrying while QuestDB is away), then subscribe.

        Nothing is consumed until the table exists with its dedup keys: rows written to an
        auto-created table would never be deduplicated.

        Args:
            stop: Event that abandons the wait when set.

        Returns:
            True once subscribed, False when stopped first.
        """
        stop = stop or threading.Event()
        if not self._retrying(self.sink.ensure_table, "shadow table DDL", stop):
            return False
        self._consumer.subscribe([self.topic])
        return True

    def run(self, stop=None, max_idle_polls=None):
        """Consume until stopped, or until max_idle_polls empty polls in a row.

        A stop finishes the batch in hand first, unless that batch is waiting on a transient
        failure, in which case it is left uncommitted for the next run.

        Args:
            stop: Event that ends the loop when set.
            max_idle_polls: Return after this many consecutive empty polls once partitions
                are assigned (tests); None runs until stopped.

        Returns:
            How many records were written to the sink and committed.
        """
        stop = stop or threading.Event()
        written = idle = 0
        while not stop.is_set():
            batch = self._consumer.consume(self._batch_size, self._poll_timeout_s)
            records = [m for m in batch if self._usable(m)]
            if not records:
                idle += 1 if self._consumer.assignment() else 0
                if max_idle_polls is not None and idle >= max_idle_polls:
                    break
                continue
            idle = 0
            if not self._retrying(lambda: self.sink.write(self._decode(records)), "write", stop):
                break
            self._commit(records)
            written += len(records)
        return written

    def close(self):
        """Leave the group and close the consumer; offsets are never committed here."""
        self._consumer.close()

    def _retrying(self, action, what, stop):
        """Run action until it succeeds, backing off on transient failures; False if stopped."""
        delay = self._backoff_s
        while True:
            try:
                action()
                return True
            except Exception as exc:
                if not is_transient(exc):
                    raise
                log.warning(
                    "Shadow %s failed (%s: %s); retrying in %.1fs, nothing committed",
                    what,
                    exc.__class__.__name__,
                    exc,
                    delay,
                )
            if stop.wait(delay):
                return False
            delay = min(delay * 2, self._backoff_cap_s)

    def _usable(self, msg):
        err = msg.error()
        if err is None:
            return True
        if err.fatal():
            raise KafkaException(err)
        log.warning("Stream consumer: %s", err)
        return False

    def _decode(self, records):
        rows = []
        for msg in records:
            row = dict(
                self._deserialise(
                    msg.value(), SerializationContext(msg.topic(), MessageField.VALUE)
                )
            )
            row["recorded_at"] = _epoch_ms(row["recorded_at"])
            rows.append(row)
        return rows

    def _commit(self, records):
        last = {}
        for msg in records:
            last[(msg.topic(), msg.partition())] = msg.offset()
        offsets = [TopicPartition(t, p, o + 1) for (t, p), o in last.items()]
        try:
            self._consumer.commit(offsets=offsets, asynchronous=False)
        except KafkaException as exc:
            # E.g. the group rebalanced while a long outage held the batch. The batch is in
            # the sink already; it will be consumed again and deduplicated there.
            log.warning("Stream commit failed, batch will be replayed: %s", exc)


def main():
    """Run the shadow sink until SIGTERM or SIGINT."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    stop = threading.Event()

    def handle_signal(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    shadow = ShadowConsumer.from_env()
    try:
        if shadow.prepare(stop):
            log.info("Shadow sink consuming %s into %s", shadow.topic, shadow.sink.table)
            shadow.run(stop)
    finally:
        shadow.close()


if __name__ == "__main__":
    main()
