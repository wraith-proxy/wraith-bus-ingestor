"""The Line table and the Line-alias resolver (spec #145 slice A), over an in-memory timetable.

CI never runs the timetable refresh, so this is the only check before merge
that live spellings resolve to the right timetable Line.
"""

import importlib.util
from pathlib import Path

import duckdb
import pytest

GTFS_DIR = Path(__file__).resolve().parent.parent / "gtfs"
_SPEC = importlib.util.spec_from_file_location("build_alias", GTFS_DIR / "build_alias.py")
build_alias = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_alias)

# (operator, line, direction, first_atco, last_atco). NCTR 1 runs both ways, so
# its Line appears twice in the patterns but once in the Line table.
PATTERNS = [
    ("NCTR", "1", "outbound", "N1", "N2"),
    ("NCTR", "1", "inbound", "N2", "N1"),
    ("PERY", "B1", "outbound", "P1", "P2"),
    ("ABCD", "7", "outbound", "A1", "A2"),
]
AGENCIES = ["NCTR", "PERY", "ABCD", "BORD"]
# QuestDB rows: (operator, line, origin_ref, dest_ref, bus_id). Three BORD buses
# run PERY B1's termini (an accepted alias); three ABCD buses label line 7 'X7'
# (learned, but never reviewed).
LIVE = [("BORD", "B1", "P1", "P2", f"b{i}") for i in range(3)] + [
    ("ABCD", "X7", "A1", "A2", f"a{i}") for i in range(3)
]
REVIEW = (
    "live_operator,live_line,gtfs_operator,gtfs_line,decision,reason,reviewed_on\n"
    "BORD,B1,PERY,B1,accept,same company,2026-09-20\n"
)


def _timetable(patterns):
    con = duckdb.connect()
    con.execute(
        "create table gtfs_route_patterns(operator varchar, line varchar, direction varchar, "
        "first_atco varchar, last_atco varchar)"
    )
    con.executemany("insert into gtfs_route_patterns values (?, ?, ?, ?, ?)", patterns)
    con.execute("create table gtfs_agency(agency_noc varchar)")
    con.executemany("insert into gtfs_agency values (?)", [[a] for a in AGENCIES])
    return con


def _raw_feed(routes):
    """The raw feed tables patterns.sql reads: one live two-stop trip per (route_id, noc, name)."""
    con = duckdb.connect()
    con.execute("create table gtfs_calendar(service_id varchar, end_date varchar)")
    con.execute("insert into gtfs_calendar values ('s', '20991231')")
    con.execute(
        "create table gtfs_calendar_dates(service_id varchar, date varchar, "
        "exception_type varchar)"
    )
    con.execute("create table gtfs_agency(agency_id varchar, agency_noc varchar)")
    con.execute(
        "create table gtfs_routes(route_id varchar, agency_id varchar, route_short_name varchar)"
    )
    con.execute(
        "create table gtfs_trips(trip_id varchar, service_id varchar, route_id varchar, "
        "direction_id varchar)"
    )
    con.execute(
        "create table gtfs_stop_times(trip_id varchar, stop_id varchar, stop_sequence integer, "
        "arrival_time varchar, departure_time varchar)"
    )
    con.execute(
        "create table gtfs_stops(stop_id varchar, stop_name varchar, stop_lat varchar, "
        "stop_lon varchar)"
    )
    con.execute(
        'create table naptan_stops("ATCOCode" varchar, "CommonName" varchar, "Latitude" varchar, '
        '"Longitude" varchar, "LocalityName" varchar, "Town" varchar, '
        '"ParentLocalityName" varchar, "Status" varchar)'
    )
    for route, noc, name in routes:
        con.execute("insert into gtfs_agency values (?, ?)", [noc, noc])
        con.execute("insert into gtfs_routes values (?, ?, ?)", [route, noc, name])
        con.execute("insert into gtfs_trips values (?, 's', ?, '0')", [route, route])
        con.executemany(
            "insert into gtfs_stop_times values (?, ?, ?, ?, ?)",
            [
                [route, f"{route}a", 1, "08:00:00", "08:00:00"],
                [route, f"{route}b", 2, "08:10:00", "08:10:00"],
            ],
        )
    con.execute((GTFS_DIR / "patterns.sql").read_text()).fetchall()
    return con


@pytest.fixture
def refreshed(tmp_path, monkeypatch):
    """Run the alias stage then the resolver, as the refresh does, with QuestDB stubbed."""

    def run(patterns=PATTERNS, con=None):
        review = tmp_path / "alias_review.csv"
        review.write_text(REVIEW)
        monkeypatch.setattr(build_alias, "REVIEW_CSV", review)
        monkeypatch.setattr(build_alias, "_fetch", lambda _url: [list(r) for r in LIVE])
        con = con or _timetable(patterns)
        build_alias.build_alias(con, "http://questdb.invalid", None)
        build_alias.build_line_resolved(con)
        return con

    return run


def _resolve(con, live_operator, live_line):
    row = con.execute(
        "select operator, line from gtfs_line_resolved where live_operator = ? and live_line = ?",
        [live_operator, live_line],
    ).fetchone()
    return tuple(row) if row else None


def test_nctr_live_nt_prefix_resolves_to_the_timetable_line(refreshed):
    assert _resolve(refreshed(), "NCTR", "NT1") == ("NCTR", "1")


def test_a_line_the_timetable_publishes_as_nt1_stays_a_direct_match(refreshed):
    con = refreshed([*PATTERNS, ("NCTR", "NT1", "outbound", "N3", "N4")])
    assert _resolve(con, "NCTR", "NT1") == ("NCTR", "NT1")


def test_a_cross_operator_alias_resolves(refreshed):
    assert _resolve(refreshed(), "BORD", "B1") == ("PERY", "B1")


def test_an_unreviewed_learned_alias_is_excluded(refreshed):
    assert _resolve(refreshed(), "ABCD", "X7") is None


def test_identity_rows_and_the_line_table_are_the_distinct_lines_of_the_patterns(refreshed):
    con = refreshed()
    lines = {("NCTR", "1"), ("PERY", "B1"), ("ABCD", "7")}
    identity = con.execute(
        "select operator, line from gtfs_line_resolved "
        "where (live_operator, live_line) = (operator, line)"
    ).fetchall()
    assert sorted(identity) == sorted(lines)
    assert sorted(con.execute("select operator, line from gtfs_lines").fetchall()) == sorted(lines)


def test_a_direct_match_beats_an_alias():
    """The fallback carry does not re-check direct matches, so the resolver must."""
    con = _timetable(PATTERNS)
    con.execute(build_alias.DDL)
    con.execute(
        "insert into gtfs_line_alias values ('PERY', 'B1', 'ABCD', '7', 4, 1.0, 'learned')"
    )
    build_alias.build_line_resolved(con)
    assert _resolve(con, "PERY", "B1") == ("PERY", "B1")


def test_a_route_named_star_never_reaches_the_resolver(refreshed):
    """'*' is the marts' fallback marker, so a timetable route named '*' is no Line.

    NCTR's prefix rule would otherwise also spell it NT*.
    """
    con = refreshed(con=_raw_feed([("r1", "NCTR", "1"), ("r2", "NCTR", " * ")]))
    rows = con.execute("select * from gtfs_line_resolved").fetchall()
    assert ("NCTR", "NT1", "NCTR", "1") in rows
    assert [row for row in rows if any("*" in value for value in row)] == []


@pytest.fixture
def fetch(tmp_path, monkeypatch):
    """gtfs/fetch.py, imported with throwaway paths (it reads them at import)."""
    monkeypatch.setenv("GTFS_DB_PATH", str(tmp_path / "gtfs.duckdb"))
    monkeypatch.setenv("GTFS_WORK_DIR", str(tmp_path / "work"))
    spec = importlib.util.spec_from_file_location("fetch", GTFS_DIR / "fetch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolved_with_empty_alias():
    con = _timetable(PATTERNS)
    con.execute(build_alias.DDL)
    build_alias.build_line_resolved(con)
    return con


def test_verification_passes_an_empty_alias_table(fetch):
    assert fetch.verify_lines(_resolved_with_empty_alias()) == []


@pytest.mark.parametrize(
    ("breakage", "complaint"),
    [
        ("drop table gtfs_lines", "gtfs_lines does not exist"),
        ("drop table gtfs_line_resolved", "gtfs_line_resolved does not exist"),
        ("insert into gtfs_lines values ('PERY', 'B1')", "twice in gtfs_lines"),
        (
            "insert into gtfs_line_resolved values ('BORD', 'B1', 'PERY', 'B1'), "
            "('BORD', 'B1', 'ABCD', '7')",
            "twice in gtfs_line_resolved",
        ),
        ("delete from gtfs_line_resolved where operator = 'ABCD'", "identity rows"),
        (
            "insert into gtfs_line_resolved values ('BORD', 'B1', 'PERY', 'B9')",
            "not in gtfs_lines",
        ),
    ],
)
def test_verification_fails_each_broken_invariant(fetch, breakage, complaint):
    con = _resolved_with_empty_alias()
    con.execute(breakage)
    problems = fetch.verify_lines(con)
    assert any(complaint in p for p in problems), problems


def test_a_fallback_refresh_whose_alias_target_left_the_feed_still_verifies(
    fetch, tmp_path, monkeypatch
):
    """Story 20: a degraded alias stage never blocks the refresh.

    The previous DB carries an accepted alias to PERY B1, which the new feed no
    longer publishes.
    """
    previous = tmp_path / "previous.duckdb"
    with duckdb.connect(str(previous)) as prev:
        prev.execute(build_alias.DDL)
        prev.execute(
            "insert into gtfs_line_alias values ('BORD', 'B1', 'PERY', 'B1', 4, 1.0, 'learned')"
        )
    (tmp_path / "alias_review.csv").write_text(REVIEW)
    monkeypatch.setattr(fetch, "HERE", tmp_path)
    con = _timetable([p for p in PATTERNS if p[0] != "PERY"])
    fetch.alias_fallback(con, str(previous))
    build_alias.build_line_resolved(con)
    assert _resolve(con, "BORD", "B1") is None
    assert fetch.verify_lines(con) == []
