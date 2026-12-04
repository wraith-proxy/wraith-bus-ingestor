# Ingestor

<a id="consume"></a>

## consume

The stream's shadow sink: consume Position reports and write them to bus_positions_stream.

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

<a id="consume.shadow_ddl"></a>

### shadow\_ddl

```python
def shadow_ddl(table)
```

The CREATE TABLE for a shadow table, its TTL included.

Pre-created rather than left to ILP auto-create, which would make a table without dedup
and with inferred (DOUBLE, not FLOAT) column types (research `90`).

**Arguments**:

- `table` - Table name.
  

**Returns**:

  The idempotent DDL statement.

<a id="consume.classify"></a>

### classify

```python
def classify(exc)
```

What a failure to decode or write a record means: retry, or which dead letter.

The one place the consumer decides between waiting and setting a record aside. Anything
that is the sink's or the registry's doing (unreachable, 5xx, or a misconfiguration
such as a wrong URL or credentials) is transient, so a good record is never
dead-lettered for our own fault. What remains is the record's own: QuestDB's 400,
a schema id the registry has never issued, or bytes that will not decode.

**Arguments**:

- `exc` - The exception a decode or a sink write raised.
  

**Returns**:

  TRANSIENT, or the dead-letter reason code (deadletter.SINK_REJECTED,
  deadletter.UNKNOWN_SCHEMA_ID or deadletter.CORRUPT_BYTES).

<a id="consume.shadow_stamp_us"></a>

### shadow\_stamp\_us

```python
def shadow_stamp_us(published_ms, offset)
```

The shadow table's designated timestamp: the publish second, the offset as micros.

A WAL dedup table only appends when each batch starts after the last one ended. Kafka
timestamps are milliseconds and ~13 records share each one, so stamping with them made
every batch rewrite the partition tail (637x write amplification, 2026-11-30). The offset
is unique, rises with the publish time and is the same on replay, so the stamp moves
forward and a replay still overwrites its own row. Sub-second precision is given up:
the report's own time is in recorded_at.

**Arguments**:

- `published_ms` - The Kafka record's timestamp (epoch ms).
- `offset` - The record's offset on its (single) partition.
  

**Returns**:

  Epoch microseconds.

<a id="consume.QuestSink"></a>

### QuestSink

```python
@dataclass
class QuestSink()
```

Writes rows to one QuestDB table over ILP/HTTP.

**Attributes**:

- `url` - QuestDB HTTP base URL.
- `table` - Table name.

<a id="consume.QuestSink.ensure_table"></a>

#### ensure\_table

```python
def ensure_table()
```

Create the table if it does not exist, and hold it to its TTL.

**Raises**:

- `requests.RequestException` - QuestDB refused the DDL or could not be reached.

<a id="consume.QuestSink.write"></a>

#### write

```python
def write(rows)
```

Write rows in one ILP request, each stamped with its shadow stamp.

**Arguments**:

- `rows` - Position report rows; stamp_us (shadow_stamp_us) becomes the designated
  timestamp, so a replayed row lands on the same key and is deduplicated.
  

**Raises**:

- `requests.RequestException` - QuestDB rejected the batch or could not be reached.

<a id="consume.ShadowConsumer"></a>

### ShadowConsumer

```python
class ShadowConsumer()
```

Poll, decode, write one batch to the sink, commit; drivable in-process for tests.

<a id="consume.ShadowConsumer.__init__"></a>

#### \_\_init\_\_

```python
def __init__(consumer,
             deserialise,
             sink,
             dead_letters,
             topic=DEFAULT_TOPIC,
             *,
             batch_size=500,
             poll_timeout_s=1.0,
             backoff_s=1.0,
             backoff_cap_s=30.0)
```

Wire a Kafka consumer, a value deserialiser and a sink together.

**Arguments**:

- `consumer` - A confluent_kafka Consumer with enable.auto.commit off; not yet
  subscribed (prepare() subscribes it).
- `deserialise` - Value deserialiser, called as deserialise(bytes, SerializationContext).
- `sink` - Where rows go, e.g. a QuestSink (ensure_table() and write(rows)).
- `dead_letters` - Consume-stage deadletter.DeadLetters, for records that can never
  be processed.
- `topic` - Topic to consume.
- `batch_size` - Most records per poll, and so per sink write.
- `poll_timeout_s` - Seconds one poll waits for records.
- `backoff_s` - First retry delay after a transient failure; doubles per retry.
- `backoff_cap_s` - Largest retry delay.

<a id="consume.ShadowConsumer.from_env"></a>

#### from\_env

```python
@classmethod
def from_env(cls, environ=None, **kwargs)
```

Build the consumer the environment describes.

**Arguments**:

- `environ` - Mapping to read instead of os.environ (tests).
- `**kwargs` - Passed on to the constructor (batch size, poll timeout, backoff).
  

**Returns**:

  A ShadowConsumer, not yet prepared.

<a id="consume.ShadowConsumer.prepare"></a>

#### prepare

```python
def prepare(stop=None)
```

Create the shadow and dead-letter tables (retrying while QuestDB is away); subscribe.

Nothing is consumed until the tables exist as declared: rows written to an
auto-created shadow table would never be deduplicated.

**Arguments**:

- `stop` - Event that abandons the wait when set.
  

**Returns**:

  True once subscribed, False when stopped first.

<a id="consume.ShadowConsumer.run"></a>

#### run

```python
def run(stop=None, max_idle_polls=None)
```

Consume until stopped, or until max_idle_polls empty polls in a row.

A stop finishes the batch in hand first, unless that batch is waiting on a transient
failure, in which case it is left uncommitted for the next run.

**Arguments**:

- `stop` - Event that ends the loop when set.
- `max_idle_polls` - Return after this many consecutive empty polls once partitions
  are assigned (tests); None runs until stopped.
  

**Returns**:

  How many records were written to the sink and committed (dead letters not
  included).

<a id="consume.ShadowConsumer.close"></a>

#### close

```python
def close()
```

Leave the group and close the consumer; offsets are never committed here.

<a id="consume.main"></a>

### main

```python
def main()
```

Run the shadow sink until SIGTERM or SIGINT.

<a id="deadletter"></a>

## deadletter

Dead letters: records the stream can never process, set aside with the reason they failed.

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

<a id="deadletter.dead_letter_ddl"></a>

### dead\_letter\_ddl

```python
def dead_letter_ddl(table)
```

The CREATE TABLE for a dead-letter table, thirty-day TTL included.

Pre-created rather than left to ILP auto-create, which would infer other column types
and set no TTL.

**Arguments**:

- `table` - Table name.
  

**Returns**:

  The idempotent DDL statement.

<a id="deadletter.DeadLettersNotRecorded"></a>

### DeadLettersNotRecorded

```python
class DeadLettersNotRecorded(Exception)
```

The broker did not confirm every DLQ record in time; nothing may be committed.

<a id="deadletter.DeadLetter"></a>

### DeadLetter

```python
@dataclass(frozen=True)
class DeadLetter()
```

One record set aside, and why.

**Attributes**:

- `reason` - Reason code, e.g. CORRUPT_BYTES.
- `error` - The exception that made the record unprocessable.
- `value` - The original value: raw Kafka bytes, or the row as JSON at the produce stage.
- `key` - The original key, or None.
- `operator` - Operator code, when known.
- `bus_id` - Bus id, when known.
- `topic` - The topic the record was on, or was bound for.
- `partition` - Its partition (consume stage only).
- `offset` - Its offset (consume stage only).

<a id="deadletter.DeadLetter.produced"></a>

#### produced

```python
@classmethod
def produced(cls, row, topic, reason, error)
```

A dead letter for a row that could not be published.

**Arguments**:

- `row` - The Position report row.
- `topic` - The topic it was bound for.
- `reason` - Reason code.
- `error` - What went wrong.
  

**Returns**:

  The DeadLetter, its value the row as UTF-8 JSON.

<a id="deadletter.DeadLetter.consumed"></a>

#### consumed

```python
@classmethod
def consumed(cls, msg, reason, error)
```

A dead letter for a consumed record, its operator and bus id read from the key.

**Arguments**:

- `msg` - The confluent_kafka Message.
- `reason` - Reason code.
- `error` - What went wrong.
  

**Returns**:

  The DeadLetter, its value the original bytes.

<a id="deadletter.DeadLetters"></a>

### DeadLetters

```python
class DeadLetters()
```

Records dead letters to the DLQ topic and the dead-letter table, for one stage.

<a id="deadletter.DeadLetters.__init__"></a>

#### \_\_init\_\_

```python
def __init__(stage,
             producer,
             questdb_url,
             *,
             topic=DEFAULT_TOPIC,
             table=DEFAULT_TABLE,
             flush_timeout_s=FLUSH_TIMEOUT_S)
```

Wire the two sinks for one stage.

**Arguments**:

- `stage` - PRODUCE (best effort) or CONSUME (durable).
- `producer` - A confluent_kafka Producer for the DLQ topic.
- `questdb_url` - QuestDB HTTP base URL.
- `topic` - DLQ topic.
- `table` - Dead-letter table.
- `flush_timeout_s` - Consume stage: seconds to wait for the broker's confirmation.

<a id="deadletter.DeadLetters.from_env"></a>

#### from\_env

```python
@classmethod
def from_env(cls, stage, producer, environ=None)
```

Build the dead letters the environment describes.

**Arguments**:

- `stage` - PRODUCE or CONSUME.
- `producer` - A confluent_kafka Producer for the DLQ topic.
- `environ` - Mapping to read instead of os.environ (tests).
  

**Returns**:

  A DeadLetters; its table is created by ensure_table() or on first use.

<a id="deadletter.DeadLetters.ensure_table"></a>

#### ensure\_table

```python
def ensure_table()
```

Create the dead-letter table if missing, and hold it to its TTL; once per process.

Only a success is remembered: after a failure the next call (or dead letter) tries
again.

**Raises**:

- `requests.RequestException` - QuestDB refused the DDL or could not be reached.

<a id="deadletter.DeadLetters.record"></a>

#### record

```python
def record(letters)
```

Write dead letters to the DLQ topic and the dead-letter table.

Produce stage: best effort; never raises, never waits for the broker, waits at most
2 s per QuestDB call, and a failure is logged. Consume stage: returns only once the
broker has confirmed every DLQ record and QuestDB has accepted the rows.

**Arguments**:

- `letters` - DeadLetters to record.
  

**Raises**:

- `DeadLettersNotRecorded` - Consume stage: the broker did not confirm in time.
- `requests.RequestException` - Consume stage: QuestDB refused or was unreachable.

<a id="ingest"></a>

## ingest

Poll the BODS SIRI-VM feed and write vehicle positions to QuestDB over ILP/HTTP.

This is the long-running ghost-ingestor process. It only appends rows to
bus_positions; it must never read back from, alter or delete anything in
QuestDB, and it must never log the BODS API key.

After each QuestDB post the same rows are handed to the stream publisher
(ingestor/stream.py, ADR-0012), so publishing can never fail or reorder the
QuestDB write; in the worst case (registry or QuestDB hung) it adds a few
seconds to a poll. It is a no-op when KAFKA_BOOTSTRAP is unset. A row the
stream cannot serialise becomes a produce-stage dead letter
(ingestor/deadletter.py); the direct write is unaffected.

Each Position report is written once (ADR-0014): a vehicle (operator plus bus
id) still carrying the recorded_at it had in the previous poll is a repeat and
is dropped before both the QuestDB write and the publish. The last-seen state
is the previous feed only, held in main(), so a restart needs no persisted
state and no read from QuestDB. A vehicle that leaves the feed and returns with
the same recorded_at is written again.

Environment:
    BODS_API_KEY: BODS API key (required).
    QUESTDB_URL: QuestDB HTTP base URL (required).
    KAFKA_BOOTSTRAP, SCHEMA_REGISTRY_URL, STREAM_TOPIC: see ingestor/stream.py.
    STREAM_DLQ_TOPIC, STREAM_DLQ_TABLE: see ingestor/deadletter.py.

<a id="ingest.Redacting"></a>

### Redacting

```python
class Redacting(logging.Formatter)
```

Formats as usual, then masks the BODS key wherever it appears.

The key rides in the feed URL, and a failed fetch's traceback quotes that URL (`132`).
Masked by value on the whole formatted line, so no library's way of printing the URL
can get around it.

<a id="ingest.Redacting.format"></a>

#### format

```python
def format(record)
```

The usual line, traceback included, with every copy of the key as `***`.

<a id="ingest.fresh"></a>

### fresh

```python
def fresh(rows, seen)
```

Split a poll's rows into new reports, dropping repeats of the previous poll.

**Arguments**:

- `rows` - This poll's Position report rows.
- `seen` - The previous poll's state: record key to recorded_at.
  

**Returns**:

  (new rows, number of repeats dropped, this poll's state). The state covers every
  vehicle in this feed that carries a recorded_at; a row without one is always new.

<a id="ingest.ingest"></a>

### ingest

```python
def ingest(publisher, seen)
```

Poll the feed once, writing only the reports new since the previous poll.

**Arguments**:

- `publisher` - Stream publisher (stream.Publisher), handed the new rows only
  after the QuestDB post, so it can never fail or reorder that write
  (at worst it adds a few seconds to the poll).
- `seen` - The last-seen state the previous call returned ({} on the first poll).
  

**Returns**:

  (succeeded, state for the next poll). succeeded is True on success (an empty or
  unchanged feed still counts), False on a failure that should count toward the
  backoff in main(). The state advances only when the new rows reached QuestDB
  (or there were none), so a failed post is retried on the next poll.

<a id="ingest.main"></a>

### main

```python
def main()
```

Run the poll loop until SIGTERM or SIGINT, backing off on failures.

<a id="positions"></a>

## positions

Position reports: one SIRI VehicleActivity as a row, and a row as one ILP line.

A row is a plain dict holding exactly what lands in the bus_positions columns, with None for
an absent value. Both writers use it: the ingestor's direct write to bus_positions and the
stream consumer's write to the shadow table (ADR-0012), so the two can only differ in the
table name and the timestamp. The stream's record key and every ILP line the ingestor
image writes (dead letters included) are built here too, so there is one escaping rule set.
Pure: no environment reads, no I/O.

<a id="positions.clean"></a>

### clean

```python
def clean(sym)
```

Make a value safe as an ILP symbol, or return the placeholder.

**Arguments**:

- `sym` - Raw symbol, possibly None or empty.
  

**Returns**:

  The symbol with line breaks, spaces and commas replaced by underscores, or
  "UKN" when it is empty.

<a id="positions.esc_tag"></a>

### esc\_tag

```python
def esc_tag(val)
```

ILP tag values cannot carry line breaks, spaces, commas or equals signs unescaped.

**Arguments**:

- `val` - Tag value to escape.
  

**Returns**:

  The value with those characters replaced by underscores.

<a id="positions.esc_str"></a>

### esc\_str

```python
def esc_str(val)
```

ILP string field values are double-quoted; escape quotes and backslashes.

**Arguments**:

- `val` - String value to escape.
  

**Returns**:

  The escaped value, with each line break replaced by a space.

<a id="positions.text"></a>

### text

```python
def text(el, path)
```

Return the stripped text of a SIRI child element.

**Arguments**:

- `el` - Parent XML element.
- `path` - ElementTree path relative to ``el``, using the siri namespace.
  

**Returns**:

  The stripped text, or None when the element or its text is missing.

<a id="positions.epoch_ms"></a>

### epoch\_ms

```python
def epoch_ms(stamp)
```

SIRI timestamps are ISO8601, usually with a +00:00 offset.

**Arguments**:

- `stamp` - ISO8601 timestamp string, or None.
  

**Returns**:

  Milliseconds since the epoch, or None when empty or unparseable.

<a id="positions.from_activity"></a>

### from\_activity

```python
def from_activity(v)
```

One Position report row per VehicleActivity.

**Arguments**:

- `v` - A siri VehicleActivity XML element.
  

**Returns**:

  The row: bus_id and line as cleaned symbols, operator and direction as escaped
  tags, lat/lon/bearing as floats (bearing 0.0 when missing), the string fields raw,
  and the three times as epoch milliseconds. Absent optional values are None.
  

**Raises**:

- `TypeError` - Latitude or longitude is missing or has no text.
- `ValueError` - Latitude or longitude is not a number.

<a id="positions.ilp_line"></a>

### ilp\_line

```python
def ilp_line(table, tags, fields, ts_ns=None)
```

One ILP line from its parts; a None value leaves its tag or field out.

**Arguments**:

- `table` - The measurement (table) to write to.
- `tags` - (name, value) pairs, written as given: each value must already be safe as an
  ILP tag (clean or esc_tag).
- `fields` - (name, value) pairs, written by type: a str quoted (esc_str), an int with
  ILP's integer suffix, a float as Python prints it.
- `ts_ns` - Designated timestamp in nanoseconds, or None to let QuestDB stamp the row
  with its receive time.
  

**Returns**:

  The ILP line, without a trailing newline.
  

**Raises**:

- `TypeError` - A field value is none of str, int or float.

<a id="positions.to_ilp"></a>

### to\_ilp

```python
def to_ilp(row, table="bus_positions", ts_ns=None)
```

One ILP line for a row.

**Arguments**:

- `row` - A Position report row, as from_activity returns it.
- `table` - The measurement (table) to write to.
- `ts_ns` - Designated timestamp in nanoseconds, or None to let QuestDB stamp the row
  with its receive time (what the ingestor's direct write has always done).
  

**Returns**:

  The ILP line, without a trailing newline.

<a id="positions.record_key"></a>

### record\_key

```python
def record_key(row)
```

The stream's record key for a row: operator and bus id (bus ids repeat across operators).

**Arguments**:

- `row` - A Position report row.
  

**Returns**:

  "operator:bus_id", the operator empty when unknown.

<a id="positions.parse_record_key"></a>

### parse\_record\_key

```python
def parse_record_key(key)
```

Operator and bus id back from a record key's bytes, whatever those bytes are.

**Arguments**:

- `key` - The key as consumed, or None. Not necessarily one record_key made: a garbage
  record's key is arbitrary bytes.
  

**Returns**:

  (operator, bus_id), each None when absent or empty.

<a id="questdb_http"></a>

## questdb\_http

QuestDB's HTTP API as the stream's writers use it: tables declared up front, with a TTL.

Both stream tables (the shadow table in consume.py, the dead-letter table in deadletter.py)
are pre-created rather than left to ILP auto-create, which would infer other column types,
skip dedup and set no TTL. The archiver only moves bus_positions, so a TTL is what bounds
these tables on the SSD.

<a id="questdb_http.ensure_table"></a>

### ensure\_table

```python
def ensure_table(url, ddl, table, ttl, timeout_s)
```

Create a table if missing, and hold it to its TTL.

The ALTER is idempotent and covers a table created before its DDL carried the TTL.

**Arguments**:

- `url` - QuestDB HTTP base URL, without a trailing slash.
- `ddl` - The table's idempotent CREATE TABLE IF NOT EXISTS statement.
- `table` - Table name.
- `ttl` - TTL as QuestDB takes it, e.g. "3 DAYS".
- `timeout_s` - Seconds per request.
  

**Raises**:

- `requests.RequestException` - QuestDB refused the DDL or could not be reached.

<a id="stream"></a>

## stream

Publish Position reports to the stream, beside the ingestor's direct QuestDB write.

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

<a id="stream.quiet_http_logs"></a>

### quiet\_http\_logs

```python
def quiet_http_logs()
```

Hold the HTTP client loggers to WARNING: the registry client logs every request at INFO.

Called once by each entry point (ingest.py, consume.py) after it configures logging.

<a id="stream.PublishStats"></a>

### PublishStats

```python
@dataclass(frozen=True)
class PublishStats()
```

What one publish() call did with its rows.

**Attributes**:

- `queued` - Records handed to the producer for delivery.
- `invalid` - Rows that could not be serialised because of their own values, set
  aside as produce-stage dead letters.
- `dropped` - Rows given up on because the registry or the producer queue was not
  available (broker or registry trouble, not the row's fault).
- `delivery_failed` - Earlier records reported undeliverable since the previous call.

<a id="stream.Publisher"></a>

### Publisher

```python
class Publisher()
```

Publishes Position report rows to one topic; disabled when built without a producer.

Build it with Publisher.from_env(). A disabled publisher accepts rows and does nothing.

<a id="stream.Publisher.__init__"></a>

#### \_\_init\_\_

```python
def __init__(producer=None,
             serialise=None,
             topic=DEFAULT_TOPIC,
             dead_letters=None)
```

Wrap a producer and a value serialiser, or neither for a disabled publisher.

**Arguments**:

- `producer` - A confluent_kafka Producer, or None to disable publishing.
- `serialise` - Value serialiser for the topic, called as serialise(row) -> bytes.
- `topic` - Topic to publish to.
- `dead_letters` - Produce-stage deadletter.DeadLetters (required with a producer).

<a id="stream.Publisher.from_env"></a>

#### from\_env

```python
@classmethod
def from_env(cls, environ=None)
```

Build the publisher the environment describes.

**Arguments**:

- `environ` - Mapping to read instead of os.environ (tests).
  

**Returns**:

  A Publisher, disabled (and logged as such once) when KAFKA_BOOTSTRAP is unset.

<a id="stream.Publisher.enabled"></a>

#### enabled

```python
@property
def enabled()
```

Whether rows are actually published.

<a id="stream.Publisher.publish"></a>

#### publish

```python
def publish(rows)
```

Queue one record per row; never raises, never waits for delivery.

A hung registry or QuestDB costs at most a few seconds (see the module docstring).
Problems are logged as one line per call with counts, never one line per record.

**Arguments**:

- `rows` - Position report rows (positions.from_activity), recorded_at required.
  

**Returns**:

  The PublishStats for this call.

<a id="stream.Publisher.close"></a>

#### close

```python
def close(timeout=5.0)
```

Flush outstanding records, waiting at most `timeout` seconds (shutdown only).

**Arguments**:

- `timeout` - Seconds to wait for delivery.
  

**Returns**:

  The number of records not delivered, still queued or failed since the last
  publish() (0 when everything was delivered).

