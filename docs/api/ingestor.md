# Ingestor

<a id="consume"></a>

## consume

The stream's shadow sink: consume Position reports and write them to bus_positions_stream.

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

<a id="consume.shadow_ddl"></a>

### shadow\_ddl

```python
def shadow_ddl(table)
```

The CREATE TABLE for a shadow table.

Pre-created rather than left to ILP auto-create, which would make a table without dedup
and with inferred (DOUBLE, not FLOAT) column types (research `90`).

**Arguments**:

- `table` - Table name.
  

**Returns**:

  The idempotent DDL statement.

<a id="consume.is_transient"></a>

### is\_transient

```python
def is_transient(exc)
```

Whether a failure is worth retrying unchanged: the sink or the registry is away.

**Arguments**:

- `exc` - The exception a decode or a write raised.
  

**Returns**:

  True for connection errors, timeouts and HTTP 5xx from QuestDB or the registry;
  False for anything else, which a retry would only repeat.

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

Create the table if it does not exist.

**Raises**:

- `requests.RequestException` - QuestDB refused the DDL or could not be reached.

<a id="consume.QuestSink.write"></a>

#### write

```python
def write(rows)
```

Write rows in one ILP request, each stamped with its own record time.

**Arguments**:

- `rows` - Position report rows; recorded_at (epoch ms) becomes the designated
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

Create the shadow table (retrying while QuestDB is away), then subscribe.

Nothing is consumed until the table exists with its dedup keys: rows written to an
auto-created table would never be deduplicated.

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

  How many records were written to the sink and committed.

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

<a id="ingest"></a>

## ingest

Poll the BODS SIRI-VM feed and write vehicle positions to QuestDB over ILP/HTTP.

This is the long-running ghost-ingestor process. It only appends rows to
bus_positions; it must never read back from, alter or delete anything in
QuestDB, and it must never log the BODS API key.

After each QuestDB post the same rows are handed to the stream publisher
(ingestor/stream.py, ADR-0012), which never raises or blocks, and is a no-op
when KAFKA_BOOTSTRAP is unset.

Environment:
    BODS_API_KEY: BODS API key (required).
    QUESTDB_URL: QuestDB HTTP base URL (required).
    KAFKA_BOOTSTRAP, SCHEMA_REGISTRY_URL, STREAM_TOPIC: see ingestor/stream.py.

<a id="ingest.ingest"></a>

### ingest

```python
def ingest(publisher)
```

Poll the feed once and return whether it succeeded.

Returns True on success (an empty feed still counts), False on a
failure that should count toward the backoff in main().

**Arguments**:

- `publisher` - Stream publisher (stream.Publisher), handed the rows only
  after the QuestDB post, so it can never delay that write.
  

**Returns**:

  True when the poll succeeded, False when it failed.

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
table name and the timestamp. Pure: no environment reads, no I/O.

<a id="positions.clean"></a>

### clean

```python
def clean(sym)
```

Make a value safe as an ILP symbol, or return the placeholder.

**Arguments**:

- `sym` - Raw symbol, possibly None or empty.
  

**Returns**:

  The symbol with spaces and commas replaced by underscores, or "UKN"
  when it is empty.

<a id="positions.esc_tag"></a>

### esc\_tag

```python
def esc_tag(val)
```

ILP tag values cannot carry spaces, commas or equals signs unescaped.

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

  The escaped value.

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

<a id="stream"></a>

## stream

Publish Position reports to the stream, beside the ingestor's direct QuestDB write.

The streaming side channel (ADR-0012) is additive: bus_positions stays the system of record,
so nothing here may slow or break that write. Publishing happens after the QuestDB post,
never raises, never blocks on the broker (records are queued in librdkafka and delivered in
the background) and, when KAFKA_BOOTSTRAP is unset, does nothing at all.

Records are Avro, serialised against the schema already registered for the topic's subject
(ops/schema_gate.py registers it; this client never does), keyed by operator and bus id.

Environment:
    KAFKA_BOOTSTRAP: Broker bootstrap servers; unset disables publishing.
    SCHEMA_REGISTRY_URL: Schema registry base URL (default: the loopback host port).
    STREAM_TOPIC: Topic to publish to (default bus-positions).

<a id="stream.PublishStats"></a>

### PublishStats

```python
@dataclass(frozen=True)
class PublishStats()
```

What one publish() call did with its rows.

**Attributes**:

- `queued` - Records handed to the producer for delivery.
- `invalid` - Rows that could not be serialised because of their own values.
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
def __init__(producer=None, serialise=None, topic=DEFAULT_TOPIC)
```

Wrap a producer and a value serialiser, or neither for a disabled publisher.

**Arguments**:

- `producer` - A confluent_kafka Producer, or None to disable publishing.
- `serialise` - Value serialiser, called as serialise(row, SerializationContext).
- `topic` - Topic to publish to.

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

