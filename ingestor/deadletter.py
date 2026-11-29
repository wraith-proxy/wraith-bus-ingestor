"""Dead letters: records the stream can never process, set aside with the reason they failed.

Both stages of the streaming side channel (ADR-0012) use this one module. A dead letter goes
to two places:

- the DLQ topic (bus-positions-dlq), keyed like the original, carrying the original value
  (the raw Kafka bytes at the consume stage; at the produce stage, where no Avro bytes
  exist, the row as UTF-8 JSON) and headers modelled on Kafka Connect's error headers
  (`__connect.errors.*`), kept for a later redrive;
- a row in the QuestDB table stream_dead_letters, for the Grafana panel and the alert.

How hard it tries depends on the stage. At the produce stage the ingestor's poll loop is
waiting: writing is best effort, never raises and never waits for the broker, the table is
created once per process, and each QuestDB call gives up after 2 s, so a dead letter costs
a poll a few seconds at worst. At the consume stage the offset is committed past a dead
letter only once it is durably recorded, so a failure to record raises and the consumer
retries the batch. That makes dead letters at least once on the DLQ topic: a transient
table failure after the topic flush retries the batch, so the topic can carry duplicates;
the table side is a plain append.

Environment (read by DeadLetters.from_env):
    STREAM_DLQ_TOPIC: DLQ topic (default bus-positions-dlq).
    STREAM_DLQ_TABLE: Dead-letter table (default stream_dead_letters).
    QUESTDB_URL: QuestDB HTTP base URL (required).
"""

import json
import logging
import os
import re
from dataclasses import dataclass

import requests
from positions import esc_tag, ilp_line, parse_record_key, record_key
from questdb_http import ensure_table

log = logging.getLogger("deadletter")

PRODUCE = "produce"
CONSUME = "consume"

# Reason codes: short and stable, because the panel and any later redrive group on them.
SERIALISE_FAILED = "serialise_failed"
CORRUPT_BYTES = "corrupt_bytes"
UNKNOWN_SCHEMA_ID = "unknown_schema_id"
SINK_REJECTED = "sink_rejected"

DEFAULT_TOPIC = "bus-positions-dlq"
DEFAULT_TABLE = "stream_dead_letters"
# The archiver only moves bus_positions, so this table bounds itself on the SSD: thirty
# days, the same as the DLQ topic's retention.
TTL = "30 DAYS"
DETAIL_MAX = 500
# Seconds per QuestDB request. Short at the produce stage, where the poll loop waits.
QUESTDB_TIMEOUT_S = {PRODUCE: 2, CONSUME: 5}
# Consume stage: how long to wait for the broker to confirm the DLQ records.
FLUSH_TIMEOUT_S = 10.0

COLUMNS = (
    ("timestamp", "TIMESTAMP"),
    ("stage", "SYMBOL"),
    ("reason", "SYMBOL"),
    ("detail", "VARCHAR"),
    ("operator", "SYMBOL"),
    ("bus_id", "SYMBOL"),
    ("topic", "SYMBOL"),
    ("kafka_partition", "INT"),
    ("kafka_offset", "LONG"),
)

HEADER = "__connect.errors."


def dead_letter_ddl(table):
    """The CREATE TABLE for a dead-letter table, thirty-day TTL included.

    Pre-created rather than left to ILP auto-create, which would infer other column types
    and set no TTL.

    Args:
        table: Table name.

    Returns:
        The idempotent DDL statement.
    """
    columns = ", ".join(f"{name} {kind}" for name, kind in COLUMNS)
    return (
        f"CREATE TABLE IF NOT EXISTS {table} ({columns}) timestamp(timestamp) "
        f"PARTITION BY DAY TTL {TTL} WAL;"
    )


class DeadLettersNotRecorded(Exception):
    """The broker did not confirm every DLQ record in time; nothing may be committed."""


@dataclass(frozen=True)
class DeadLetter:
    """One record set aside, and why.

    Attributes:
        reason: Reason code, e.g. CORRUPT_BYTES.
        error: The exception that made the record unprocessable.
        value: The original value: raw Kafka bytes, or the row as JSON at the produce stage.
        key: The original key, or None.
        operator: Operator code, when known.
        bus_id: Bus id, when known.
        topic: The topic the record was on, or was bound for.
        partition: Its partition (consume stage only).
        offset: Its offset (consume stage only).
    """

    reason: str
    error: BaseException
    value: bytes | None
    key: bytes | None
    operator: str | None
    bus_id: str | None
    topic: str
    partition: int | None = None
    offset: int | None = None

    @classmethod
    def produced(cls, row, topic, reason, error):
        """A dead letter for a row that could not be published.

        Args:
            row: The Position report row.
            topic: The topic it was bound for.
            reason: Reason code.
            error: What went wrong.

        Returns:
            The DeadLetter, its value the row as UTF-8 JSON.
        """
        return cls(
            reason,
            error,
            json.dumps(row, default=str).encode(),
            record_key(row).encode(),
            row["operator"],
            row["bus_id"],
            topic,
        )

    @classmethod
    def consumed(cls, msg, reason, error):
        """A dead letter for a consumed record, its operator and bus id read from the key.

        Args:
            msg: The confluent_kafka Message.
            reason: Reason code.
            error: What went wrong.

        Returns:
            The DeadLetter, its value the original bytes.
        """
        key = msg.key()
        operator, bus_id = parse_record_key(key)
        return cls(
            reason,
            error,
            msg.value(),
            key,
            operator,
            bus_id,
            msg.topic(),
            msg.partition(),
            msg.offset(),
        )


def _detail(error):
    text = f"{error.__class__.__name__}: {error}"
    response = getattr(error, "response", None)
    if isinstance(error, requests.HTTPError) and response is not None and response.text:
        text += f": {response.text}"
    return text[:DETAIL_MAX]


# Free text from outside (a garbage record's key, an exception message) is made safe here,
# before the line is built with positions' shared escaping: a newline would end the ILP row
# early, and a backslash in a tag would escape the separator after it. QuestDB would refuse
# the whole write, and at the consume stage that would jam the stream.


def _symbol(value):
    """A tag value from outside text: one word, bounded length, None when empty."""
    return esc_tag(re.sub(r"[\s\\]", " ", str(value)))[:100] if value else None


def _one_line(text):
    """A string field value from outside text: one line."""
    return re.sub(r"[\r\n]", " ", text)


class DeadLetters:
    """Records dead letters to the DLQ topic and the dead-letter table, for one stage."""

    def __init__(
        self,
        stage,
        producer,
        questdb_url,
        *,
        topic=DEFAULT_TOPIC,
        table=DEFAULT_TABLE,
        flush_timeout_s=FLUSH_TIMEOUT_S,
    ):
        """Wire the two sinks for one stage.

        Args:
            stage: PRODUCE (best effort) or CONSUME (durable).
            producer: A confluent_kafka Producer for the DLQ topic.
            questdb_url: QuestDB HTTP base URL.
            topic: DLQ topic.
            table: Dead-letter table.
            flush_timeout_s: Consume stage: seconds to wait for the broker's confirmation.
        """
        if stage not in (PRODUCE, CONSUME):
            raise ValueError(f"unknown stage {stage!r}")
        self.stage = stage
        self.topic = topic
        self.table = table
        self._producer = producer
        self._url = questdb_url.rstrip("/")
        self._flush_timeout_s = flush_timeout_s
        self._timeout_s = QUESTDB_TIMEOUT_S[stage]
        self._table_ready = False
        self._undelivered = 0

    @classmethod
    def from_env(cls, stage, producer, environ=None):
        """Build the dead letters the environment describes.

        Args:
            stage: PRODUCE or CONSUME.
            producer: A confluent_kafka Producer for the DLQ topic.
            environ: Mapping to read instead of os.environ (tests).

        Returns:
            A DeadLetters; its table is created by ensure_table() or on first use.
        """
        env = os.environ if environ is None else environ
        return cls(
            stage,
            producer,
            env["QUESTDB_URL"],
            topic=env.get("STREAM_DLQ_TOPIC", DEFAULT_TOPIC),
            table=env.get("STREAM_DLQ_TABLE", DEFAULT_TABLE),
        )

    def ensure_table(self):
        """Create the dead-letter table if missing, and hold it to its TTL; once per process.

        Only a success is remembered: after a failure the next call (or dead letter) tries
        again.

        Raises:
            requests.RequestException: QuestDB refused the DDL or could not be reached.
        """
        if self._table_ready:
            return
        ensure_table(self._url, dead_letter_ddl(self.table), self.table, TTL, self._timeout_s)
        self._table_ready = True

    def record(self, letters):
        """Write dead letters to the DLQ topic and the dead-letter table.

        Produce stage: best effort; never raises, never waits for the broker, waits at most
        2 s per QuestDB call, and a failure is logged. Consume stage: returns only once the
        broker has confirmed every DLQ record and QuestDB has accepted the rows.

        Args:
            letters: DeadLetters to record.

        Raises:
            DeadLettersNotRecorded: Consume stage: the broker did not confirm in time.
            requests.RequestException: Consume stage: QuestDB refused or was unreachable.
        """
        letters = list(letters)
        if not letters:
            return
        if self.stage == PRODUCE:
            try:
                self._write(letters)
            except Exception as exc:
                log.warning(
                    "%d produce-stage dead letters not recorded (%s: %s)",
                    len(letters),
                    exc.__class__.__name__,
                    exc,
                )
            return
        self._write(letters)

    def _write(self, letters):
        for letter in letters:
            self._producer.produce(
                self.topic,
                key=letter.key,
                value=letter.value,
                headers=self._headers(letter),
                on_delivery=self._on_delivery,
            )
        if self.stage == CONSUME:
            remaining = self._producer.flush(self._flush_timeout_s)
            undelivered, self._undelivered = remaining + self._undelivered, 0
            if undelivered:
                raise DeadLettersNotRecorded(
                    f"{undelivered} of {len(letters)} DLQ records not confirmed by the broker"
                )
        else:
            self._producer.poll(0)
        self.ensure_table()
        body = "".join(self._ilp(letter) + "\n" for letter in letters)
        r = requests.post(f"{self._url}/write", data=body.encode(), timeout=self._timeout_s)
        r.raise_for_status()

    def _headers(self, letter):
        error = letter.error
        cls = error.__class__
        return [
            (f"{HEADER}topic", letter.topic),
            (f"{HEADER}partition", "" if letter.partition is None else str(letter.partition)),
            (f"{HEADER}offset", "" if letter.offset is None else str(letter.offset)),
            (f"{HEADER}exception.class.name", f"{cls.__module__}.{cls.__qualname__}"),
            (f"{HEADER}exception.message", str(error)[:DETAIL_MAX]),
            (f"{HEADER}stage", self.stage),
            (f"{HEADER}reason", letter.reason),
        ]

    def _ilp(self, letter):
        tags = [
            ("stage", self.stage),
            ("reason", letter.reason),
            ("operator", _symbol(letter.operator)),
            ("bus_id", _symbol(letter.bus_id)),
            ("topic", _symbol(letter.topic)),
        ]
        fields = [
            ("detail", _one_line(_detail(letter.error))),
            ("kafka_partition", letter.partition),
            ("kafka_offset", letter.offset),
        ]
        return ilp_line(self.table, tags, fields)

    def _on_delivery(self, err, msg):
        if err is not None:
            self._undelivered += 1
            log.warning("DLQ record undelivered: %s", err)
