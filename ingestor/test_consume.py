"""Seam A: the shadow table's DDL and the consumer's transient/permanent split, no services."""

import re
from pathlib import Path

import pytest
import requests
import yaml

pytest.importorskip("confluent_kafka", reason="the `stream` extra is not installed")
import consume  # noqa: E402
import httpx2  # noqa: E402
from confluent_kafka.schema_registry.error import SchemaRegistryError  # noqa: E402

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


def test_shadow_ddl_is_an_idempotent_wal_dedup_table_on_record_time():
    ddl = consume.shadow_ddl("t")

    assert ddl.startswith("CREATE TABLE IF NOT EXISTS t (bus_id SYMBOL, lat FLOAT,")
    assert ddl.endswith(
        "timestamp(timestamp) PARTITION BY DAY WAL DEDUP UPSERT KEYS(timestamp, operator, bus_id);"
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
        httpx2.ConnectError("registry refused"),
        SchemaRegistryError(500, 50001, "backend down"),
    ],
)
def test_sink_or_registry_away_is_transient(exc):
    assert consume.is_transient(exc)


@pytest.mark.parametrize(
    "exc",
    [
        _http_error(400),
        SchemaRegistryError(404, 40403, "schema not found"),
        ValueError("corrupt record"),
        KeyError("recorded_at"),
    ],
)
def test_anything_a_retry_would_only_repeat_is_permanent(exc):
    assert not consume.is_transient(exc)
