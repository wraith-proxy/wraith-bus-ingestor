"""ops/dedup_key.sh against a real QuestDB, on a throwaway table (never bus_positions).

A table made with the old key (bus_id, timestamp): --check changes nothing, a real run
moves it to (timestamp, bus_id, operator) and two buses sharing a bus_id and timestamp then
both survive, and a rerun is a no-op. Skips when QUESTDB_TEST_URL (default the loopback
host port) does not answer.
"""

import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import requests

SCRIPT = Path(__file__).resolve().parent / "dedup_key.sh"
QUESTDB = os.environ.get("QUESTDB_TEST_URL", "http://127.0.0.1:9001").rstrip("/")


def sql(query):
    """Run one statement; return its dataset (None for DDL)."""
    body = requests.get(f"{QUESTDB}/exec", params={"query": query}, timeout=30).json()
    assert "error" not in body, body
    return body.get("dataset")


@pytest.fixture
def table():
    """A WAL table with the live table's old key, dropped afterwards."""
    try:
        requests.get(f"{QUESTDB}/exec", params={"query": "SELECT 1"}, timeout=3)
    except requests.RequestException:
        pytest.skip(f"no QuestDB at {QUESTDB}")
    name = f"dedup_key_test_{uuid.uuid4().hex[:12]}"
    sql(
        f"CREATE TABLE {name} (bus_id SYMBOL, operator SYMBOL, lat FLOAT, timestamp TIMESTAMP) "
        "timestamp(timestamp) PARTITION BY DAY WAL DEDUP UPSERT KEYS(bus_id, timestamp)"
    )
    yield name
    sql(f"DROP TABLE IF EXISTS {name}")


def run(tmp_path, *args):
    """The script on the test QuestDB; (exit code, output)."""
    env = {**os.environ, "QUESTDB_HTTP_URL": QUESTDB, "LOG_ROOT": str(tmp_path)}
    done = subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120
    )
    return done.returncode, done.stdout + done.stderr


def keys(name):
    """The table's upsert key columns, sorted."""
    rows = sql(f"SELECT \"column\" FROM table_columns('{name}') WHERE upsertKey")
    return sorted(r[0] for r in rows)


def test_check_then_apply_then_rerun(table, tmp_path):
    rc, out = run(tmp_path, "--check", "--table", table)
    assert rc == 0, out
    assert "a real run sets" in out
    assert keys(table) == ["bus_id", "timestamp"]

    rc, out = run(tmp_path, "--table", table)
    assert rc == 0, out
    assert keys(table) == ["bus_id", "operator", "timestamp"]

    rc, out = run(tmp_path, "--table", table)
    assert rc == 0, out
    assert "nothing to do" in out


def test_two_operators_sharing_a_bus_id_and_timestamp_both_survive(table, tmp_path):
    assert run(tmp_path, "--table", table)[0] == 0
    t = "2026-12-02T10:00:00.000000Z"
    sql(f"INSERT INTO {table} VALUES ('7', 'A', 1.0, '{t}'), ('7', 'B', 2.0, '{t}')")
    sql(f"INSERT INTO {table} VALUES ('7', 'B', 3.0, '{t}')")  # same key as B's: an upsert
    want = [["A", 1.0], ["B", 3.0]]
    deadline = time.monotonic() + 30
    while (rows := sql(f"SELECT operator, lat FROM {table} ORDER BY operator")) != want:
        assert time.monotonic() < deadline, rows
        time.sleep(0.5)


def test_missing_table_fails_and_bad_args_are_usage_errors(tmp_path):
    try:
        requests.get(f"{QUESTDB}/exec", params={"query": "SELECT 1"}, timeout=3)
    except requests.RequestException:
        pytest.skip(f"no QuestDB at {QUESTDB}")
    rc, out = run(tmp_path, "--table", f"no_such_{uuid.uuid4().hex[:8]}")
    assert rc == 1 and "does not exist" in out, out
    assert run(tmp_path, "--bogus")[0] == 2
    assert run(tmp_path, "--table", "x; DROP TABLE bus_positions")[0] == 2
