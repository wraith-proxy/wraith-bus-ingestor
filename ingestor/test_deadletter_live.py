"""Seam B: dead letters at both stages, live, on throwaway names (fixtures in conftest.py).

A record that can never be processed lands in the DLQ topic, with Kafka Connect style
headers, and in the dead-letter table; the stream moves on past it.
"""

import json

import pytest
import requests

pytest.importorskip("confluent_kafka", reason="the `stream` extra is not installed")
import consume  # noqa: E402
from confluent_kafka import Producer  # noqa: E402
from conftest import KAFKA, activity, feed  # noqa: E402
from stream import Publisher  # noqa: E402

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
    "origin_name": "Cambridge",
    "dest_ref": None,
    "dest_name": "Oxford",
    "block_ref": None,
    "origin_aimed_dep": 1795942800000,
    "dest_aimed_arr": None,
    "recorded_at": 1795947330000,
}
GARBAGE = b"\xde\xad\xbe\xef not avro at all"
# Confluent framing (magic byte 0, then a 4-byte schema id) naming an id never issued.
UNKNOWN_SCHEMA = b"\x00" + (2**31 - 1).to_bytes(4, "big") + b"\x02\x04T1"


def _produce_raw(topic, records):
    producer = Producer({"bootstrap.servers": KAFKA})
    for key, value in records:
        producer.produce(topic, key=key, value=value)
    assert producer.flush(10) == 0


def _publish(env, rows):
    publisher = Publisher.from_env(env)
    stats = publisher.publish(rows)
    assert publisher.close(timeout=10) == 0, "every record should be delivered"
    return stats


def _consume_until_idle(env, sink=None):
    shadow = consume.ShadowConsumer.from_env(env)
    if sink is not None:
        shadow.sink = sink(shadow.sink)
    try:
        assert shadow.prepare()
        return shadow.run(max_idle_polls=3)
    finally:
        shadow.close()


def _headers(msg):
    return {name: value.decode() for name, value in msg.headers()}


def _dead_letter_rows(live, table, n):
    live.wait(lambda: live.wal_settled(table, 1), what="the dead letters to apply")
    rows = live.sql(
        "select stage, reason, operator, bus_id, topic, kafka_partition, kafka_offset, detail "
        f"from '{table}' order by kafka_offset"
    )["dataset"]
    assert len(rows) == n
    return rows


def test_undecodable_records_are_dead_lettered_and_the_next_good_record_still_lands(live, names):
    _produce_raw(names.topic, [(b"GARB:G1", GARBAGE), (b"OPX:U1", UNKNOWN_SCHEMA)])
    _publish(names.env, [ROW])

    assert _consume_until_idle(names.env) == 1

    live.wait(lambda: live.wal_settled(names.table, 1), what="the good record to apply")
    assert live.sql(f"select bus_id, operator from '{names.table}'")["dataset"] == [["T1", "TEST"]]
    assert live.committed(names.group, names.topic) == 3, "committed past both dead letters"

    garbage, unknown = live.read_topic(names.dlq_topic, expect=2)
    assert (garbage.key(), garbage.value()) == (b"GARB:G1", GARBAGE)
    assert (unknown.key(), unknown.value()) == (b"OPX:U1", UNKNOWN_SCHEMA)
    headers = _headers(garbage)
    assert headers["__connect.errors.topic"] == names.topic
    assert headers["__connect.errors.partition"] == "0"
    assert headers["__connect.errors.offset"] == "0"
    assert headers["__connect.errors.stage"] == "consume"
    assert headers["__connect.errors.reason"] == "corrupt_bytes"
    assert headers["__connect.errors.exception.class.name"]
    assert headers["__connect.errors.exception.message"]
    assert _headers(unknown)["__connect.errors.reason"] == "unknown_schema_id"
    assert _headers(unknown)["__connect.errors.offset"] == "1"

    first, second = _dead_letter_rows(live, names.dlq_table, 2)
    assert first[:7] == ["consume", "corrupt_bytes", "GARB", "G1", names.topic, 0, 0]
    assert second[:7] == ["consume", "unknown_schema_id", "OPX", "U1", names.topic, 0, 1]
    assert first[7], "the detail says what went wrong"


class RefusingSink:
    """The real QuestDB sink, except that QuestDB "refuses" any batch holding bus REJECT."""

    def __init__(self, sink):
        self._sink = sink
        self.url = sink.url
        self.table = sink.table

    def ensure_table(self):
        self._sink.ensure_table()

    def write(self, rows):
        if any(row["bus_id"] == "REJECT" for row in rows):
            response = requests.Response()
            response.status_code = 400
            response._content = b'{"code":"invalid","message":"cast error"}'
            raise requests.HTTPError("400 Client Error", response=response)
        self._sink.write(rows)


def test_a_record_questdb_refuses_is_dead_lettered_and_the_rest_of_its_batch_lands(live, names):
    _publish(names.env, [ROW, dict(ROW, bus_id="REJECT"), dict(ROW, bus_id="T2")])

    assert _consume_until_idle(names.env, sink=RefusingSink) == 2

    live.wait(lambda: live.wal_settled(names.table, 1), what="the good records to apply")
    landed = live.sql(f"select bus_id from '{names.table}' order by bus_id")["dataset"]
    assert landed == [["T1"], ["T2"]]
    assert live.committed(names.group, names.topic) == 3
    (row,) = _dead_letter_rows(live, names.dlq_table, 1)
    assert row[:7] == ["consume", "sink_rejected", "TEST", "REJECT", names.topic, 0, 1]
    assert "cast error" in row[7], "the detail carries QuestDB's own message"
    (msg,) = live.read_topic(names.dlq_topic, expect=1)
    assert msg.key() == b"TEST:REJECT"


def test_a_row_the_stream_cannot_serialise_is_a_produce_stage_dead_letter(live, names, poll):
    publisher = Publisher.from_env(names.env)
    body = feed(activity(bus_id="NOTIME", recorded_at=None), activity(bus_id="T1"))

    ok, posts = poll(body, publisher)

    assert ok is True
    (direct,) = posts
    assert [line.split(",")[1] for line in direct.splitlines()] == ["bus_id=NOTIME", "bus_id=T1"]
    assert publisher.close(timeout=10) == 0
    (published,) = live.read_topic(names.topic, expect=1)
    assert published.key() == b"TEST:T1"

    (msg,) = live.read_topic(names.dlq_topic, expect=1)
    assert msg.key() == b"TEST:NOTIME"
    assert json.loads(msg.value())["bus_id"] == "NOTIME"
    assert json.loads(msg.value())["recorded_at"] is None
    headers = _headers(msg)
    assert headers["__connect.errors.stage"] == "produce"
    assert headers["__connect.errors.reason"] == "serialise_failed"
    assert headers["__connect.errors.topic"] == names.topic
    assert (headers["__connect.errors.partition"], headers["__connect.errors.offset"]) == ("", "")

    live.wait(lambda: live.wal_settled(names.dlq_table, 1), what="the dead letter to apply")
    (row,) = live.sql(
        "select stage, reason, operator, bus_id, topic, kafka_partition, kafka_offset "
        f"from '{names.dlq_table}'"
    )["dataset"]
    assert row == ["produce", "serialise_failed", "TEST", "NOTIME", names.topic, None, None]
