"""Seam A: the shadow table's DDL and the consumer's failure classification, no services."""

import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import yaml

pytest.importorskip("confluent_kafka", reason="the `stream` extra is not installed")
import consume  # noqa: E402
import deadletter  # noqa: E402
import httpx2  # noqa: E402
from confluent_kafka.schema_registry.error import SchemaRegistryError  # noqa: E402
from confluent_kafka.serialization import SerializationError  # noqa: E402

CONTRACT = Path(__file__).resolve().parent.parent / "contracts" / "bus-positions.odcs.yaml"


def _contract_columns():
    contract = yaml.safe_load(CONTRACT.read_text())
    (table,) = [o for o in contract["schema"] if o["name"] == "bus_positions"]
    return {p["name"]: p["physicalType"] for p in table["properties"]}


def test_shadow_ddl_columns_are_exactly_the_contracts():
    ddl = consume.shadow_ddl("bus_positions_stream")
    body = re.search(r"\((.*?)\) timestamp\(timestamp\)", ddl).group(1)
    columns = dict(part.split(" ") for part in body.split(", "))

    assert columns == _contract_columns()


def test_shadow_ddl_is_an_idempotent_wal_dedup_table_on_publish_time():
    ddl = consume.shadow_ddl("t")

    assert ddl.startswith("CREATE TABLE IF NOT EXISTS t (bus_id SYMBOL, lat FLOAT,")
    assert ddl.endswith(
        "timestamp(timestamp) PARTITION BY DAY TTL 3 DAYS WAL "
        "DEDUP UPSERT KEYS(timestamp, operator, bus_id);"
    )


def test_shadow_rows_are_stamped_with_publish_second_and_offset_so_writes_only_append(
    monkeypatch,
):
    # Reports arrive hours old: stamped with record time, every batch merged into the middle
    # of the day's partition (675x write amplification, disk saturated, 2026-11-30). Stamped
    # with the Kafka millisecond, ~13 records tie on each and every batch still rewrote the
    # partition tail (637x). The offset makes each stamp unique and forward-moving.
    published_ms, offset = 1795947400123, 24_242_821
    recorded = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    row = dict.fromkeys(name for name, _ in consume.SHADOW_COLUMNS)
    row |= {"bus_id": "T1", "line": "X5", "operator": "TEST", "lat": 52.0, "lon": 0.1}
    row |= {"bearing": 0.0, "recorded_at": recorded}
    msg = SimpleNamespace(
        value=lambda: b"",
        topic=lambda: "t",
        timestamp=lambda: (1, published_ms),
        offset=lambda: offset,
    )
    bodies = []
    ok = SimpleNamespace(raise_for_status=lambda: None)
    monkeypatch.setattr(consume.requests, "post", lambda *a, **k: bodies.append(k["data"]) or ok)
    shadow = consume.ShadowConsumer(
        None,
        lambda value, ctx: row,
        consume.QuestSink("http://q", "t"),
        SimpleNamespace(record=lambda letters: None),
    )

    assert shadow._process([msg]) == 1

    line = bodies[0].decode().strip()
    assert line.endswith(" 1795947400242821000"), "second 1795947400, micros 242821"
    assert f"recorded_at={int(recorded.timestamp() * 1000)}i" in line


def test_shadow_stamp_moves_forward_within_a_second_and_steps_back_only_at_the_wrap():
    stamps = [consume.shadow_stamp_us(5_000, o) for o in (998_998, 998_999, 999_999)]
    assert stamps == sorted(stamps) == [5_998_998, 5_998_999, 5_999_999]
    assert consume.shadow_stamp_us(5_999, 1_000_000) == 5_000_000


def test_dead_letter_ddl_is_an_idempotent_wal_table_bounded_to_thirty_days():
    assert deadletter.dead_letter_ddl("dl") == (
        "CREATE TABLE IF NOT EXISTS dl (timestamp TIMESTAMP, stage SYMBOL, reason SYMBOL, "
        "detail VARCHAR, operator SYMBOL, bus_id SYMBOL, topic SYMBOL, kafka_partition INT, "
        "kafka_offset LONG) timestamp(timestamp) PARTITION BY DAY TTL 30 DAYS WAL;"
    )


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


@pytest.mark.parametrize(
    "exc",
    [
        requests.ConnectionError("refused"),
        requests.Timeout("slow"),
        _http_error(503),
        # Not QuestDB refusing a record: a wrong URL or auth is ours to fix, so retry loudly
        # rather than dead-letter good records.
        _http_error(404),
        httpx2.ConnectError("registry refused"),
        SchemaRegistryError(500, 50001, "backend down"),
        SchemaRegistryError(401, 40101, "unauthorized"),
        # Other 404s say the registry is misconfigured or missing a subject (ours to fix),
        # not that the record names a schema that was never issued.
        SchemaRegistryError(404, 40401, "Subject 'bus-positions-value' not found."),
        SchemaRegistryError(404, 40402, "Version 7 not found."),
        SchemaRegistryError(404, -1, "404 page not found"),
        deadletter.DeadLettersNotRecorded("1 dead letter undelivered"),
    ],
)
def test_sink_or_registry_away_is_transient(exc):
    assert consume.classify(exc) == consume.TRANSIENT


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (SerializationError("Invalid magic byte"), "corrupt_bytes"),
        (EOFError("truncated body"), "corrupt_bytes"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "corrupt_bytes"),
        (TypeError("'NoneType' object is not iterable"), "corrupt_bytes"),
        (SchemaRegistryError(404, 40403, "Schema 999999 not found"), "unknown_schema_id"),
        (_http_error(400), "sink_rejected"),
    ],
)
def test_a_record_that_can_never_be_processed_gets_its_dead_letter_reason(exc, reason):
    assert consume.classify(exc) == reason
