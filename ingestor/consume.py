"""The stream's shadow sink: consume Position reports and write them to bus_positions_stream.

The ghost-stream-consumer process (ADR-0012). At-least-once: a batch's offsets are committed
only after QuestDB has accepted the batch, and a replayed batch is harmless because the
shadow table deduplicates on (timestamp, operator, bus_id), stamped by shadow_stamp_us (the
publish second plus the offset): unique, forward-moving and the same on replay, so writes only
append. The report's own time (SIRI RecordedAtTime), often hours old, stays in recorded_at.
A transient failure (QuestDB or the registry unreachable) retries the same batch with backoff
and commits nothing. A record that can never be processed (bytes that will not decode, a
schema id the registry never issued, a value QuestDB refuses) becomes a dead letter
(ingestor/deadletter.py), durably recorded before the offset is committed past it, so one
poison pill never jams the stream. Anything else crashes the process, and the restart policy
brings it back at the last committed offset.

Environment:
    KAFKA_BOOTSTRAP: Broker bootstrap servers (required).
    SCHEMA_REGISTRY_URL: Schema registry base URL (default: the loopback host port).
    QUESTDB_URL: QuestDB HTTP base URL (required).
    STREAM_TOPIC: Topic to consume (default bus-positions).
    STREAM_GROUP: Consumer group (default bus-positions-shadow-sink).
    STREAM_TABLE: Shadow table (default bus_positions_stream).
    STREAM_DLQ_TOPIC, STREAM_DLQ_TABLE: see ingestor/deadletter.py.
"""

import logging
import os
import signal
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import deadletter
import httpx2
import requests
from confluent_kafka import Consumer, KafkaException, Producer, TopicPartition
from confluent_kafka.schema_registry import SchemaRegistryClient
from confluent_kafka.schema_registry.avro import AvroDeserializer
from confluent_kafka.schema_registry.error import SchemaRegistryError
from confluent_kafka.serialization import MessageField, SerializationContext
from positions import to_ilp
from questdb_http import ensure_table
from stream import DEFAULT_REGISTRY, DEFAULT_TOPIC, REGISTRY_TIMEOUT_S, quiet_http_logs

log = logging.getLogger("consume")

DEFAULT_GROUP = "bus-positions-shadow-sink"
DEFAULT_TABLE = "bus_positions_stream"
QUESTDB_TIMEOUT_S = 10
# The DLQ producer gives up on a record after 10 s, inside the dead letters' flush wait, so
# an undeliverable dead letter is reported (and the batch retried) rather than left queued.
DLQ_PRODUCER_CONF = {"message.timeout.ms": 10000}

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
# The archiver only moves bus_positions, so the shadow bounds itself on the SSD. It only
# exists to compare recent hours, and it grows ~2.5 GB a day (one row per poll; roughly
# half that since ADR-0014 writes each report once), so it
# keeps 1 day (with DAY partitions, up to two partitions: today and yesterday).
SHADOW_TTL = "1 DAY"


def shadow_ddl(table):
    """The CREATE TABLE for a shadow table, its TTL included.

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
        f"PARTITION BY DAY TTL {SHADOW_TTL} WAL DEDUP UPSERT KEYS({', '.join(DEDUP_KEYS)});"
    )


# classify() verdict: not the record's fault, so retry the same batch and commit nothing.
TRANSIENT = "transient"
# The registry's error code for "schema (by id) not found": the only registry answer that is
# the record's fault. Every other registry error, other 404s included, is ours.
SCHEMA_NOT_FOUND = 40403


def classify(exc):
    """What a failure to decode or write a record means: retry, or which dead letter.

    The one place the consumer decides between waiting and setting a record aside. Anything
    that is the sink's or the registry's doing (unreachable, 5xx, or a misconfiguration
    such as a wrong URL or credentials) is transient, so a good record is never
    dead-lettered for our own fault. What remains is the record's own: QuestDB's 400,
    a schema id the registry has never issued, or bytes that will not decode.

    Args:
        exc: The exception a decode or a sink write raised.

    Returns:
        TRANSIENT, or the dead-letter reason code (deadletter.SINK_REJECTED,
        deadletter.UNKNOWN_SCHEMA_ID or deadletter.CORRUPT_BYTES).
    """
    transient = (
        requests.ConnectionError,
        requests.Timeout,
        httpx2.TransportError,
        deadletter.DeadLettersNotRecorded,
    )
    if isinstance(exc, transient):
        return TRANSIENT
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        return deadletter.SINK_REJECTED if status == 400 else TRANSIENT
    if isinstance(exc, SchemaRegistryError):
        return deadletter.UNKNOWN_SCHEMA_ID if exc.error_code == SCHEMA_NOT_FOUND else TRANSIENT
    if isinstance(exc, requests.RequestException):
        return TRANSIENT
    # Decoding is a function of the bytes alone once the registry has answered: whatever
    # else it raises (bad framing, a truncated or garbled body) is the record's fault.
    return deadletter.CORRUPT_BYTES


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def shadow_stamp_us(published_ms, offset):
    """The shadow table's designated timestamp: the publish second, the offset as micros.

    A WAL dedup table only appends when each batch starts after the last one ended. Kafka
    timestamps are milliseconds and ~13 records share each one, so stamping with them made
    every batch rewrite the partition tail (637x write amplification, 2026-11-30). The offset
    is unique, rises with the publish time and is the same on replay, so the stamp moves
    forward and a replay still overwrites its own row. Sub-second precision is given up:
    the report's own time is in recorded_at.

    Args:
        published_ms: The Kafka record's timestamp (epoch ms).
        offset: The record's offset on its (single) partition.

    Returns:
        Epoch microseconds.
    """
    # ponytail: steps back once per million offsets (~45 min), one tail rewrite each time;
    # a wider offset field needs a nanosecond designated timestamp.
    return published_ms // 1000 * 1_000_000 + offset % 1_000_000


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
        """Create the table if it does not exist, and hold it to its TTL.

        Raises:
            requests.RequestException: QuestDB refused the DDL or could not be reached.
        """
        ensure_table(self.url, shadow_ddl(self.table), self.table, SHADOW_TTL, QUESTDB_TIMEOUT_S)

    def write(self, rows):
        """Write rows in one ILP request, each stamped with its shadow stamp.

        Args:
            rows: Position report rows; stamp_us (shadow_stamp_us) becomes the designated
                timestamp, so a replayed row lands on the same key and is deduplicated.

        Raises:
            requests.RequestException: QuestDB rejected the batch or could not be reached.
        """
        body = "".join(
            to_ilp(row, self.table, ts_ns=row["stamp_us"] * 1000) + "\n" for row in rows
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
        dead_letters,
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
            dead_letters: Consume-stage deadletter.DeadLetters, for records that can never
                be processed.
            topic: Topic to consume.
            batch_size: Most records per poll, and so per sink write.
            poll_timeout_s: Seconds one poll waits for records.
            backoff_s: First retry delay after a transient failure; doubles per retry.
            backoff_cap_s: Largest retry delay.
        """
        self._consumer = consumer
        self._deserialise = deserialise
        self.sink = sink
        self.dead_letters = dead_letters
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
        bootstrap = env["KAFKA_BOOTSTRAP"]
        registry = SchemaRegistryClient(
            {
                "url": env.get("SCHEMA_REGISTRY_URL", DEFAULT_REGISTRY),
                "timeout": REGISTRY_TIMEOUT_S,
            }
        )
        consumer = Consumer(
            {
                "bootstrap.servers": bootstrap,
                "group.id": env.get("STREAM_GROUP", DEFAULT_GROUP),
                # Offsets are committed by hand, only after the sink has the batch.
                "enable.auto.commit": False,
                "auto.offset.reset": "earliest",
            }
        )
        sink = QuestSink(env["QUESTDB_URL"].rstrip("/"), env.get("STREAM_TABLE", DEFAULT_TABLE))
        dlq = Producer({"bootstrap.servers": bootstrap, **DLQ_PRODUCER_CONF})
        dead_letters = deadletter.DeadLetters.from_env(deadletter.CONSUME, dlq, env)
        topic = env.get("STREAM_TOPIC", DEFAULT_TOPIC)
        return cls(consumer, AvroDeserializer(registry), sink, dead_letters, topic, **kwargs)

    def prepare(self, stop=None):
        """Create the shadow and dead-letter tables (retrying while QuestDB is away); subscribe.

        Nothing is consumed until the tables exist as declared: rows written to an
        auto-created shadow table would never be deduplicated.

        Args:
            stop: Event that abandons the wait when set.

        Returns:
            True once subscribed, False when stopped first.
        """
        stop = stop or threading.Event()
        for ensure, what in (
            (self.sink.ensure_table, "shadow table DDL"),
            (self.dead_letters.ensure_table, "dead-letter table DDL"),
        ):
            if not self._retrying(ensure, what, stop)[0]:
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
            How many records were written to the sink and committed (dead letters not
            included).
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
            done, landed = self._retrying(lambda: self._process(records), "write", stop)
            if not done:
                break
            self._commit(records)
            written += landed
        return written

    def close(self):
        """Leave the group and close the consumer; offsets are never committed here."""
        self._consumer.close()

    def _retrying(self, action, what, stop):
        """Run action until it succeeds, backing off on transient failures.

        Returns (True, its result), or (False, None) when stopped first.
        """
        delay = self._backoff_s
        while True:
            try:
                return True, action()
            except Exception as exc:
                if classify(exc) != TRANSIENT:
                    raise
                log.warning(
                    "Shadow %s failed (%s: %s); retrying in %.1fs, nothing committed",
                    what,
                    exc.__class__.__name__,
                    exc,
                    delay,
                )
            if stop.wait(delay):
                return False, None
            delay = min(delay * 2, self._backoff_cap_s)

    def _usable(self, msg):
        err = msg.error()
        if err is None:
            return True
        if err.fatal():
            raise KafkaException(err)
        log.warning("Stream consumer: %s", err)
        return False

    def _process(self, records):
        """Decode and write one batch, dead-lettering what can never be processed.

        Raises on anything transient, so the whole batch is retried and nothing committed.
        Returns how many records landed in the sink.
        """
        decoded, letters = [], []
        for msg in records:
            try:
                decoded.append((msg, self._decode(msg)))
            except Exception as exc:
                letters.append(self._dead_letter(msg, exc))
        landed = self._write(decoded, letters)
        self.dead_letters.record(letters)
        if letters:
            reasons = Counter(letter.reason for letter in letters)
            log.warning(
                "Stream consumer: %d dead letters (%s), committing past them",
                len(letters),
                ", ".join(f"{reason} {n}" for reason, n in sorted(reasons.items())),
            )
        return landed

    def _write(self, decoded, letters):
        """Write the decoded rows; if QuestDB refuses the batch, find the records it refuses.

        An ILP request is accepted or rejected whole, so a refused batch is retried one record
        per request: the good ones land, each refused one becomes a dead letter.
        """
        if not decoded:
            return 0
        try:
            self.sink.write([row for _, row in decoded])
            return len(decoded)
        except Exception as exc:
            if classify(exc) == TRANSIENT:
                raise
        landed = 0
        for msg, row in decoded:
            try:
                self.sink.write([row])
                landed += 1
            except Exception as exc:
                letters.append(self._dead_letter(msg, exc))
        return landed

    @staticmethod
    def _dead_letter(msg, exc):
        """The dead letter for a record that failed, or exc re-raised when it is transient."""
        reason = classify(exc)
        if reason == TRANSIENT:
            raise exc
        return deadletter.DeadLetter.consumed(msg, reason, exc)

    def _decode(self, msg):
        row = dict(
            self._deserialise(msg.value(), SerializationContext(msg.topic(), MessageField.VALUE))
        )
        row["recorded_at"] = _epoch_ms(row["recorded_at"])
        row["stamp_us"] = shadow_stamp_us(msg.timestamp()[1], msg.offset())
        return row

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
    quiet_http_logs()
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
