"""Seam B: Publisher -> Redpanda -> ShadowConsumer -> QuestDB, live, on throwaway names.

Fixtures (`live`, `names`) are in conftest.py: each test gets its own topics, subject,
consumer group and tables, all removed afterwards, and skips cleanly when a service does not
answer or the `stream` extra is not installed.
"""

import logging
import socket
import threading
import time

import pytest

pytest.importorskip("confluent_kafka", reason="the `stream` extra is not installed")
import consume  # noqa: E402
from confluent_kafka import ConsumerGroupTopicPartitions, TopicPartition  # noqa: E402
from stream import Publisher  # noqa: E402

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


def _rows(live, table):
    return live.sql(
        f"select cast(timestamp as long) ts, bus_id, operator, recorded_at from '{table}'"
    )["dataset"]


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


def test_published_position_report_lands_in_the_shadow_table_exactly_once(live, names):
    stats = _publish(names.env, [ROW])
    assert (stats.queued, stats.invalid, stats.dropped) == (1, 0, 0)

    assert _consume_until_idle(names.env) == 1

    live.wait(lambda: live.wal_settled(names.table, 1), what="the shadow write to apply")
    # The designated timestamp is the publish second plus the offset (micros), not the
    # record time.
    (msg,) = live.read_topic(names.topic, 1)
    stamp = consume.shadow_stamp_us(msg.timestamp()[1], msg.offset())
    assert _rows(live, names.table) == [[stamp, "T1", "TEST", ROW["recorded_at"]]]
    assert live.committed(names.group, names.topic) == 1


def test_reconsuming_from_earliest_leaves_the_row_count_unchanged(live, names):
    _publish(names.env, [ROW])
    assert _consume_until_idle(names.env) == 1
    live.wait(lambda: live.wal_settled(names.table, 1), what="the first write to apply")
    before = live.sequencer_txn(names.table)

    request = ConsumerGroupTopicPartitions(names.group, [TopicPartition(names.topic, 0, 0)])
    live.admin.alter_consumer_group_offsets([request])[names.group].result(10)
    assert live.committed(names.group, names.topic) == 0

    assert _consume_until_idle(names.env) == 1, "the record should be consumed a second time"
    live.wait(
        lambda: live.wal_settled(names.table, before + 1), what="the replayed write to apply"
    )
    assert len(_rows(live, names.table)) == 1
    assert live.committed(names.group, names.topic) == 1


def test_sink_unreachable_commits_nothing_and_the_record_lands_once_it_is_back(
    live, names, caplog
):
    _publish(names.env, [ROW])
    shadow = consume.ShadowConsumer.from_env(names.env, backoff_s=0.2, backoff_cap_s=1.0)
    shadow.prepare()
    shadow.sink.url = CLOSED_PORT
    stop = threading.Event()
    caplog.set_level(logging.WARNING, logger="consume")
    worker = threading.Thread(target=shadow.run, kwargs={"stop": stop}, daemon=True)
    worker.start()
    try:
        live.wait(
            lambda: sum("retrying" in r.getMessage() for r in caplog.records) >= 3,
            what="three retries against the unreachable sink",
        )
        assert live.committed(names.group, names.topic) is None

        shadow.sink.url = names.env["QUESTDB_URL"]
        live.wait(lambda: live.committed(names.group, names.topic) == 1, what="the commit")
        live.wait(lambda: live.wal_settled(names.table, 1), what="the write to apply")
        assert len(_rows(live, names.table)) == 1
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


@pytest.fixture
def silent_registry():
    """A registry URL whose port accepts connections and never answers (a hung registry)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


@pytest.mark.parametrize("registry", ["closed", "silent"])
def test_unreachable_registry_drops_the_batch_without_raising(names, caplog, registry, request):
    url = CLOSED_PORT if registry == "closed" else request.getfixturevalue("silent_registry")
    publisher = Publisher.from_env(dict(names.env, SCHEMA_REGISTRY_URL=url))
    caplog.set_level(logging.WARNING, logger="stream")

    started = time.monotonic()
    stats = publisher.publish([ROW, ROW, ROW])
    elapsed = time.monotonic() - started

    # The poll loop waits for this call: one bounded registry attempt, no retries.
    assert elapsed < 3.0, f"publish took {elapsed:.1f}s against a {registry} registry"
    assert (stats.queued, stats.invalid, stats.dropped) == (0, 0, 3)
    ours = [r for r in caplog.records if r.name == "stream"]
    assert len(ours) == 1, "one aggregated line per cycle, never one per record"
    assert publisher.close(timeout=1) == 0
