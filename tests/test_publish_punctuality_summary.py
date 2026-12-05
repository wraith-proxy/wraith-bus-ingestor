"""dbt/publish_punctuality_summary.py ships the punctuality marts' rows to QuestDB unchanged."""

import importlib.util
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "publish_punctuality_summary", ROOT / "dbt" / "publish_punctuality_summary.py"
)
publisher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publisher)


def _marts(system_rows):
    con = duckdb.connect()
    # Columns deliberately not in the publisher's order: rows are read by name.
    con.execute(
        "create table line_punctuality_summary (p90_delay_s double, median_delay_s double,"
        " on_time_journeys bigint, n_journeys bigint, line varchar, operator varchar)"
    )
    con.execute("insert into line_punctuality_summary values (300.0, 60.0, 4, 5, '7 A', 'OP,C')")
    con.execute(
        "create table system_punctuality_summary (p90_delay_s double, median_delay_s double,"
        " on_time_journeys bigint, n_journeys bigint)"
    )
    for row in system_rows:
        con.execute("insert into system_punctuality_summary values (?, ?, ?, ?)", row)
    con.execute("create table eta_models (r2 double, mean_speed_kmh double)")
    con.execute("insert into eta_models values (0.4, 20.0), (0.8, 30.0)")
    return con


def _strip_ts(line):
    return line.rsplit(" ", 1)[0]


def test_build_lines_ships_each_punctuality_row_unchanged():
    lines = [_strip_ts(x) for x in publisher.build_lines(_marts([(420.0, 90.0, 7, 10)]))]
    assert lines == [
        "line_punctuality_summary,operator=OP_C,line=7_A "
        "n_journeys=5i,on_time_journeys=4i,median_delay_s=60.0,p90_delay_s=300.0",
        "system_punctuality_summary "
        "n_journeys=10i,on_time_journeys=7i,median_delay_s=90.0,p90_delay_s=420.0",
        "eta_model_summary avg_r2=0.6000000000000001,pct_weak_fit=50.0,"
        "avg_speed_kmh=25.0,n_models=2i",
    ]


def test_empty_system_mart_publishes_no_system_line():
    lines = publisher.build_lines(_marts([]))
    assert not any(x.startswith("system_punctuality_summary") for x in lines)
