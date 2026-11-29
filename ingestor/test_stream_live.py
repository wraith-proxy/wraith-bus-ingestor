"""Seam B: Publisher -> Redpanda -> ShadowConsumer -> QuestDB, live, on throwaway names.

Each test gets its own topic, subject, consumer group and shadow table (uuid suffix), all
removed afterwards. Skips cleanly when the broker, the registry or QuestDB does not answer,
or when the `stream` extra is not installed. Hosts come from KAFKA_BOOTSTRAP,
SCHEMA_REGISTRY_URL and QUESTDB_TEST_URL (defaults: the loopback host ports).
"""

import functools
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

ck = pytest.importorskip("confluent_kafka", reason="the `stream` extra is not installed")
import consume  # noqa: E402
import schema_gate  # noqa: E402
from confluent_kafka import ConsumerGroupTopicPartitions, TopicPartition  # noqa: E402
from confluent_kafka.admin import AdminClient, NewTopic  # noqa: E402
from stream import Publisher  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
AVSC = ROOT / "contracts" / "bus-positions.avsc"
KAFKA = os.environ.get("KAFKA_BOOTSTRAP", "127.0.0.1:19092")
REGISTRY = os.environ.get("SCHEMA_REGISTRY_URL", "http://127.0.0.1:18081").rstrip("/")
QUESTDB = os.environ.get("QUESTDB_TEST_URL", "http://127.0.0.1:9001").rstrip("/")
CLOSED_PORT = "http://127.0.0.1:9"

ROW = {
    "bus_id": "T1",
    "line": "X5",
    "lat": 52.25,
    "lon": 0.125,
    "bearing": 90.0,
    "operator": "TEST",
    "direction": "outbound",
    "journey_ref": "J1",
    "published_line": "X5",
    "origin_ref": None,
    "origin_name": 'St "Mary\'s", North',
    "dest_ref": None,
    "dest_name": "Oxford",
    "block_ref": None,
    "origin_aimed_dep": 1795942800000,
    "dest_aimed_arr": None,
    "recorded_at": 1795947330000,
}


@functools.cache
def _admin():
    # One client for the module: an AdminClient's futures never resolve once it is freed.
    return AdminClient({"bootstrap.servers": KAFKA, "socket.timeout.ms": 2000})


@pytest.fixture(scope="module")
def live():
    try:
        _admin().list_topics(timeout=2)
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


@pytest.fixture
def names(live):
    hex8 = uuid.uuid4().hex[:8]
    n = SimpleNamespace(
        topic=f"test-bus-positions-{hex8}",
        group=f"test-bus-positions-shadow-sink-{hex8}",
        table=f"bus_positions_stream_test_{hex8}",
    )
    n.subject = f"{n.topic}-value"
    admin = _admin()
    # Topics are declared, never auto-created (stream_setup.sh turns auto-create off).
    admin.create_topics([NewTopic(n.topic, num_partitions=1, replication_factor=1)])[
        n.topic
    ].result(10)
    assert schema_gate.gate(REGISTRY, n.subject, AVSC.read_text()).compatible
    n.env = {
        "KAFKA_BOOTSTRAP": KAFKA,
        "SCHEMA_REGISTRY_URL": REGISTRY,
        "QUESTDB_URL": QUESTDB,
        "STREAM_TOPIC": n.topic,
        "STREAM_GROUP": n.group,
        "STREAM_TABLE": n.table,
    }
    yield n
    for future in admin.delete_consumer_groups([n.group], request_timeout=10).values():
        try:
            future.result(10)
        except ck.KafkaException:
            pass  # the group never committed, so there is nothing to delete
    admin.delete_topics([n.topic])[n.topic].result(10)
    requests.delete(f"{REGISTRY}/subjects/{n.subject}", timeout=5)
    requests.delete(f"{REGISTRY}/subjects/{n.subject}", params={"permanent": "true"}, timeout=5)
    _sql(f"DROP TABLE IF EXISTS '{n.table}'")


def _sql(query):
    r = requests.get(f"{QUESTDB}/exec", params={"query": query}, timeout=10)
    r.raise_for_status()
    return r.json()


def _rows(table):
    return _sql(
        f"select cast(timestamp as long) ts, bus_id, operator, recorded_at from '{table}'"
    )["dataset"]


def _wal_settled(table, min_txn):
    """True once QuestDB has applied every WAL transaction and at least min_txn of them."""
    for name, _suspended, writer, sequencer in _sql(
        f"select name, suspended, writerTxn, sequencerTxn from wal_tables() where name = '{table}'"
    )["dataset"]:
        return writer == sequencer >= min_txn
    return False


def _sequencer_txn(table):
    return _sql(f"select sequencerTxn from wal_tables() where name = '{table}'")["dataset"][0][0]


def _wait(predicate, timeout=20.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.25)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


def _committed(group, topic):
    """The group's committed offset on partition 0, or None when it has none."""
    request = ConsumerGroupTopicPartitions(group, [TopicPartition(topic, 0)])
    result = _admin().list_consumer_group_offsets([request])[group].result(10)
    offset = result.topic_partitions[0].offset
    return offset if offset >= 0 else None


def _publish(env, rows):
    publisher = Publisher.from_env(env)
    stats = publisher.publish(rows)
    assert publisher.close(timeout=10) == 0, "every record should be delivered"
    return stats


def _consume_until_idle(env):
    sink = consume.ShadowConsumer.from_env(env)
    try:
        sink.prepare()
        return sink.run(max_idle_polls=3)
    finally:
        sink.close()


def test_published_position_report_lands_in_the_shadow_table_exactly_once(names):
    stats = _publish(names.env, [ROW])
    assert (stats.queued, stats.invalid, stats.dropped) == (1, 0, 0)

    assert _consume_until_idle(names.env) == 1

    _wait(lambda: _wal_settled(names.table, 1), what="the shadow write to apply")
    # The designated timestamp is the record time (micros), not the receive time.
    assert _rows(names.table) == [[ROW["recorded_at"] * 1000, "T1", "TEST", ROW["recorded_at"]]]
    assert _committed(names.group, names.topic) == 1


def test_reconsuming_from_earliest_leaves_the_row_count_unchanged(names):
    _publish(names.env, [ROW])
    assert _consume_until_idle(names.env) == 1
    _wait(lambda: _wal_settled(names.table, 1), what="the first write to apply")
    before = _sequencer_txn(names.table)

    request = ConsumerGroupTopicPartitions(names.group, [TopicPartition(names.topic, 0, 0)])
    _admin().alter_consumer_group_offsets([request])[names.group].result(10)
    assert _committed(names.group, names.topic) == 0

    assert _consume_until_idle(names.env) == 1, "the record should be consumed a second time"
    _wait(lambda: _wal_settled(names.table, before + 1), what="the replayed write to apply")
    assert len(_rows(names.table)) == 1
    assert _committed(names.group, names.topic) == 1


def test_sink_unreachable_commits_nothing_and_the_record_lands_once_it_is_back(names, caplog):
    _publish(names.env, [ROW])
    shadow = consume.ShadowConsumer.from_env(names.env, backoff_s=0.2, backoff_cap_s=1.0)
    shadow.prepare()
    shadow.sink.url = CLOSED_PORT
    stop = threading.Event()
    caplog.set_level(logging.WARNING, logger="consume")
    worker = threading.Thread(target=shadow.run, kwargs={"stop": stop}, daemon=True)
    worker.start()
    try:
        _wait(
            lambda: sum("retrying" in r.getMessage() for r in caplog.records) >= 3,
            what="three retries against the unreachable sink",
        )
        assert _committed(names.group, names.topic) is None

        shadow.sink.url = QUESTDB
        _wait(lambda: _committed(names.group, names.topic) == 1, what="the commit")
        _wait(lambda: _wal_settled(names.table, 1), what="the write to apply")
        assert len(_rows(names.table)) == 1
    finally:
        stop.set()
        worker.join(15)
        shadow.close()
    assert not worker.is_alive()


def test_without_kafka_bootstrap_the_publisher_is_a_logged_no_op(caplog):
    caplog.set_level(logging.INFO, logger="stream")
    publisher = Publisher.from_env({})

    assert not publisher.enabled
    assert publisher.publish([ROW]).queued == 0
    assert publisher.close() == 0
    assert any("disabled" in r.getMessage() for r in caplog.records)


def test_unreachable_registry_drops_the_batch_without_raising(caplog):
    env = {"KAFKA_BOOTSTRAP": KAFKA, "SCHEMA_REGISTRY_URL": CLOSED_PORT, "STREAM_TOPIC": "unused"}
    publisher = Publisher.from_env(env)
    caplog.set_level(logging.WARNING, logger="stream")

    stats = publisher.publish([ROW, ROW, ROW])

    assert (stats.queued, stats.invalid, stats.dropped) == (0, 0, 3)
    ours = [r for r in caplog.records if r.name == "stream"]
    assert len(ours) == 1, "one aggregated line per cycle, never one per record"
    assert publisher.close(timeout=1) == 0


def test_a_row_without_record_time_is_counted_invalid_and_the_rest_still_publish(names):
    publisher = Publisher.from_env(names.env)

    stats = publisher.publish([dict(ROW, recorded_at=None), ROW])

    assert (stats.queued, stats.invalid, stats.dropped) == (1, 1, 0)
    assert publisher.close(timeout=10) == 0
