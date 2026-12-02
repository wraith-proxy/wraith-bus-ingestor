"""Ingestor test fixtures: one poll with HTTP faked, and the live stream on throwaway names.

`poll` imports ingest.py with BODS and QuestDB replaced at its HTTP boundary (its requests
module), so a poll never reaches the feed or the live bus_positions table. Successive calls
within one test carry the last-seen state forward, as main() does.

`live` skips cleanly when any of the three does not answer or the `stream` extra is not
installed. `names` gives each test its own topic, DLQ topic, subject, consumer group, shadow
table and dead-letter table (uuid suffix), all created explicitly (topics are declared,
never auto-created) and all removed afterwards. Every live test builds its clients from
`names.env`, which names every stream variable, so no default (a production name) is ever
reached. Hosts come from KAFKA_BOOTSTRAP, SCHEMA_REGISTRY_URL and QUESTDB_TEST_URL
(defaults: the loopback host ports).
"""

import functools
import importlib
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

KAFKA = os.environ.get("KAFKA_BOOTSTRAP", "127.0.0.1:19092")
REGISTRY = os.environ.get("SCHEMA_REGISTRY_URL", "http://127.0.0.1:18081").rstrip("/")
QUESTDB = os.environ.get("QUESTDB_TEST_URL", "http://127.0.0.1:9001").rstrip("/")
AVSC = Path(__file__).resolve().parent.parent / "contracts" / "bus-positions.avsc"


def feed(*activities):
    """A SIRI-VM document holding the given VehicleActivity XML snippets."""
    return (
        '<Siri xmlns="http://www.siri.org.uk/siri"><ServiceDelivery><VehicleMonitoringDelivery>'
        + "".join(activities)
        + "</VehicleMonitoringDelivery></ServiceDelivery></Siri>"
    ).encode()


def activity(bus_id="T1", operator="TEST", recorded_at="2026-11-29T10:15:30+00:00"):
    """One VehicleActivity; recorded_at=None leaves out RecordedAtTime."""
    stamp = f"<RecordedAtTime>{recorded_at}</RecordedAtTime>" if recorded_at else ""
    return (
        f"<VehicleActivity>{stamp}<MonitoredVehicleJourney><LineRef>X5</LineRef>"
        f"<OperatorRef>{operator}</OperatorRef><VehicleLocation><Longitude>0.125</Longitude>"
        f"<Latitude>52.25</Latitude></VehicleLocation><VehicleRef>{bus_id}</VehicleRef>"
        "</MonitoredVehicleJourney></VehicleActivity>"
    )


class FakeHttp:
    """Stands in for the requests module as ingest.py uses it: one feed, captured posts."""

    def __init__(self, body, post_status=204):
        """Serve body as the feed; answer every QuestDB post with post_status."""
        self.body = body
        self.post_status = post_status
        self.posts = []

    def get(self, url, timeout):
        """The feed fetch: always 200 with the body."""
        return SimpleNamespace(status_code=200, content=self.body)

    def post(self, url, data, timeout):
        """The QuestDB write: captured, never sent."""
        self.posts.append(data)
        return SimpleNamespace(status_code=self.post_status, ok=200 <= self.post_status < 300)


@pytest.fixture
def poll(monkeypatch):
    """A function running one ingest() over a feed body: (result, posted ILP bodies).

    Each call is the next poll: it starts from the last-seen state the previous call returned.
    """
    monkeypatch.setenv("BODS_API_KEY", "not-a-key")
    monkeypatch.setenv("QUESTDB_URL", "http://questdb.invalid")
    ingest = importlib.import_module("ingest")
    state = {"seen": {}}

    def run(body, publisher, post_status=204):
        http = FakeHttp(body, post_status)
        monkeypatch.setattr(ingest, "requests", http)
        ok, state["seen"] = ingest.ingest(publisher, state["seen"])
        return ok, http.posts

    return run


class Live:
    """Helpers over the live services, for assertions and setup."""

    @functools.cached_property
    def admin(self):
        """One AdminClient for the session: its futures never resolve once it is freed."""
        from confluent_kafka.admin import AdminClient

        return AdminClient({"bootstrap.servers": KAFKA, "socket.timeout.ms": 2000})

    def sql(self, query):
        """Run a QuestDB query, returning its JSON."""
        r = requests.get(f"{QUESTDB}/exec", params={"query": query}, timeout=10)
        r.raise_for_status()
        return r.json()

    def wal_settled(self, table, min_txn):
        """True once QuestDB has applied every WAL transaction and at least min_txn."""
        for _name, _suspended, writer, sequencer in self.sql(
            "select name, suspended, writerTxn, sequencerTxn from wal_tables() "
            f"where name = '{table}'"
        )["dataset"]:
            return writer == sequencer >= min_txn
        return False

    def sequencer_txn(self, table):
        """The table's latest WAL transaction number."""
        return self.sql(f"select sequencerTxn from wal_tables() where name = '{table}'")[
            "dataset"
        ][0][0]

    def wait(self, predicate, timeout=20.0, what="condition"):
        """Poll predicate until true, failing the test after timeout seconds."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.25)
        pytest.fail(f"timed out after {timeout}s waiting for {what}")

    def committed(self, group, topic):
        """The group's committed offset on partition 0, or None when it has none."""
        from confluent_kafka import ConsumerGroupTopicPartitions, TopicPartition

        request = ConsumerGroupTopicPartitions(group, [TopicPartition(topic, 0)])
        result = self.admin.list_consumer_group_offsets([request])[group].result(10)
        offset = result.topic_partitions[0].offset
        return offset if offset >= 0 else None

    def read_topic(self, topic, expect, timeout=20.0):
        """Read the first `expect` records of a topic, without a consumer group commit."""
        from confluent_kafka import Consumer, TopicPartition

        consumer = Consumer(
            {
                "bootstrap.servers": KAFKA,
                "group.id": f"test-reader-{uuid.uuid4().hex[:8]}",
                "enable.auto.commit": False,
            }
        )
        consumer.assign([TopicPartition(topic, 0, 0)])
        records, deadline = [], time.monotonic() + timeout
        try:
            while len(records) < expect and time.monotonic() < deadline:
                msg = consumer.poll(0.5)
                if msg is not None and msg.error() is None:
                    records.append(msg)
        finally:
            consumer.close()
        return records


@pytest.fixture(scope="session")
def live():
    """The live services' helpers; skips when any of them does not answer."""
    ck = pytest.importorskip("confluent_kafka", reason="the `stream` extra is not installed")
    helper = Live()
    try:
        helper.admin.list_topics(timeout=2)
    except ck.KafkaException as exc:
        pytest.skip(f"kafka unreachable at {KAFKA}: {exc}")
    for name, url in (
        ("schema registry", f"{REGISTRY}/subjects"),
        ("questdb", f"{QUESTDB}/exec?query=select%201"),
    ):
        try:
            requests.get(url, timeout=2)
        except requests.RequestException as exc:
            pytest.skip(f"{name} unreachable at {url}: {exc.__class__.__name__}")
    return helper


@pytest.fixture
def names(live):
    """Throwaway stream names, created for one test and removed after it."""
    import schema_gate
    from confluent_kafka import KafkaException
    from confluent_kafka.admin import NewTopic

    hex8 = uuid.uuid4().hex[:8]
    n = SimpleNamespace(
        topic=f"test-bus-positions-{hex8}",
        dlq_topic=f"test-bus-positions-dlq-{hex8}",
        group=f"test-bus-positions-shadow-sink-{hex8}",
        table=f"bus_positions_stream_test_{hex8}",
        dlq_table=f"stream_dead_letters_test_{hex8}",
    )
    n.subject = f"{n.topic}-value"
    topics = (n.topic, n.dlq_topic)
    created = live.admin.create_topics(
        [NewTopic(t, num_partitions=1, replication_factor=1) for t in topics]
    )
    for future in created.values():
        future.result(10)
    assert schema_gate.gate(REGISTRY, n.subject, AVSC.read_text()).compatible
    n.env = {
        "KAFKA_BOOTSTRAP": KAFKA,
        "SCHEMA_REGISTRY_URL": REGISTRY,
        "QUESTDB_URL": QUESTDB,
        "STREAM_TOPIC": n.topic,
        "STREAM_GROUP": n.group,
        "STREAM_TABLE": n.table,
        "STREAM_DLQ_TOPIC": n.dlq_topic,
        "STREAM_DLQ_TABLE": n.dlq_table,
    }
    yield n
    for future in live.admin.delete_consumer_groups([n.group], request_timeout=10).values():
        try:
            future.result(10)
        except KafkaException:
            pass  # the group never committed, so there is nothing to delete
    for future in live.admin.delete_topics(list(topics)).values():
        future.result(10)
    requests.delete(f"{REGISTRY}/subjects/{n.subject}", timeout=5)
    requests.delete(f"{REGISTRY}/subjects/{n.subject}", params={"permanent": "true"}, timeout=5)
    for table in (n.table, n.dlq_table):
        live.sql(f"DROP TABLE IF EXISTS '{table}'")
