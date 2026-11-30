"""Compare the stream's shadow table with the live table, per hour of record time.

    python3 ops/stream_compare.py [--since ISO8601] [--hours 6] [--tolerance 0.005] [--questdb URL]

The two tables count differently, so the comparison is on what both can agree on. The
shadow's designated timestamp is the record time (SIRI RecordedAtTime), and a record the
feed repeats across polls collapses to one row there (dedup on timestamp, operator, bus_id).
The live table stamps each row with its receive time and keeps one row per poll. So per
hour of record time: live = distinct (operator, bus_id, recorded_at) in bus_positions,
shadow = rows in bus_positions_stream. The window is the last full hours ending 10 minutes
ago (late records have arrived).

When the stream started inside the window, pass its start as --since: only hours that start
at or after it are compared, so a partial first hour never counts. The start cannot be
inferred from the shadow's oldest record time (min(timestamp)): the feed keeps republishing
stale buses, whose record times predate the stream by hours or days, so that minimum lies
well before the real start and the partial hours after it would be compared and fail.

Exit 0 when every compared hour is within the tolerance (default 0.5 %), 1 otherwise (and
when there is no hour to compare yet), 2 when QuestDB cannot be queried. Read-only: this
module only runs SELECTs.

Environment:
    QUESTDB_HTTP: QuestDB HTTP base URL (default http://localhost:9001, the host port).
"""

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import requests

QUESTDB = os.environ.get("QUESTDB_HTTP", "http://localhost:9001")
LIVE_TABLE = "bus_positions"
SHADOW_TABLE = "bus_positions_stream"
TOLERANCE = 0.005
HOUR = timedelta(hours=1)
# How long a record may take to arrive: the window ends this far before now.
SETTLE = timedelta(minutes=10)
# The live table is partitioned by receive time, not record time; this bounds the scan to
# rows received within this slack of the hour they were recorded in (device clocks run a
# little fast or slow, and a bus that was offline reports late).
RECEIVE_SLACK = timedelta(hours=1)


@dataclass(frozen=True)
class HourResult:
    """One compared hour.

    Attributes:
        hour: Start of the hour of record time (UTC).
        live: Distinct Position reports in the live table.
        shadow: Rows in the shadow table.
        diff: (shadow - live) / live; 0 when both are 0, infinite when only live is 0.
        ok: Whether |diff| is within the tolerance.
    """

    hour: datetime
    live: int
    shadow: int
    diff: float
    ok: bool


@dataclass
class Comparison:
    """The verdict over a window.

    Attributes:
        hours: The compared hours, oldest first.
        tolerance: The relative tolerance applied.
        ok: True when at least one hour was compared and all are within tolerance.
    """

    hours: list = field(default_factory=list)
    tolerance: float = TOLERANCE

    @property
    def ok(self):
        """Whether there is evidence and all of it agrees."""
        return bool(self.hours) and all(h.ok for h in self.hours)


def _floor_hour(t):
    return t.replace(minute=0, second=0, microsecond=0)


def window(now, hours=6):
    """The last `hours` full hours of record time that have had time to settle.

    Args:
        now: Current time (aware, UTC).
        hours: Number of hours.

    Returns:
        (start, end) hour boundaries, end exclusive.
    """
    end = _floor_hour(now - SETTLE)
    return end - hours * HOUR, end


def parse_since(text):
    """The stream's start, from ISO 8601 text; read as UTC when it carries no offset.

    Args:
        text: E.g. "2026-11-29T09:30" or "2026-11-29T09:30:00+00:00".

    Returns:
        An aware datetime.
    """
    since = datetime.fromisoformat(text)
    return since if since.tzinfo else since.replace(tzinfo=UTC)


def compare(live, shadow, since=None, tolerance=TOLERANCE):
    """Compare per-hour counts, only for hours that start at or after `since`.

    Args:
        live: Hour start -> distinct live Position reports.
        shadow: Hour start -> shadow rows (an absent hour counts as 0).
        since: When the stream started (aware), or None to compare every hour given.
        tolerance: Largest allowed |shadow - live| / live.

    Returns:
        A Comparison.
    """
    result = Comparison(tolerance=tolerance)
    for hour in sorted(h for h in live if since is None or h >= since):
        n_live, n_shadow = live[hour], shadow.get(hour, 0)
        if n_live:
            diff = (n_shadow - n_live) / n_live
        else:
            diff = 0.0 if n_shadow == 0 else float("inf")
        result.hours.append(HourResult(hour, n_live, n_shadow, diff, abs(diff) <= tolerance))
    return result


def report(result):
    """Render a comparison as a table and a verdict line.

    Args:
        result: A Comparison.

    Returns:
        The text to print.
    """
    lines = [f"{'hour (UTC, record time)':<24} {'live':>10} {'shadow':>10} {'diff':>9}"]
    for h in result.hours:
        mark = "" if h.ok else "  OUT"
        lines.append(
            f"{h.hour:%Y-%m-%d %H:%M}{'':<8} {h.live:>10} {h.shadow:>10} {h.diff:>+9.3%}{mark}"
        )
    if not result.hours:
        lines.append("(no full hour of record time to compare: see --since)")
    verdict = "PASS" if result.ok else "FAIL"
    lines.append(f"compare: {verdict} (tolerance {result.tolerance:.2%}, {len(result.hours)} h)")
    return "\n".join(lines)


def _sql(questdb, query):
    r = requests.get(f"{questdb}/exec", params={"query": query}, timeout=120)
    r.raise_for_status()
    return r.json()["dataset"]


def _ms(t):
    return int(t.timestamp() * 1000)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def counts(questdb, start, end, shadow_table=SHADOW_TABLE):
    """Read the per-hour counts from QuestDB.

    One live query per hour, so QuestDB holds one hour's distinct set at a time.

    Args:
        questdb: QuestDB HTTP base URL.
        start: First hour (inclusive).
        end: Last hour (exclusive).
        shadow_table: Shadow table name.

    Returns:
        (live, shadow) as compare() takes them.
    """
    live, shadow = {}, {}
    hour = start
    while hour < end:
        nxt = hour + HOUR
        ((live[hour],),) = _sql(
            questdb,
            "select count() from (select distinct operator, bus_id, recorded_at "
            f"from {LIVE_TABLE} where timestamp >= '{_iso(hour - RECEIVE_SLACK)}' "
            f"and timestamp < '{_iso(nxt + RECEIVE_SLACK)}' "
            f"and recorded_at >= {_ms(hour)} and recorded_at < {_ms(nxt)})",
        )
        ((shadow[hour],),) = _sql(
            questdb,
            f"select count() from {shadow_table} "
            f"where timestamp >= '{_iso(hour)}' and timestamp < '{_iso(nxt)}'",
        )
        hour = nxt
    return live, shadow


def main(argv=None):
    """Print the shadow-vs-live table for the window and return the verdict.

    Args:
        argv: Command-line arguments (default sys.argv[1:]).

    Returns:
        0 when every compared hour is within tolerance, 1 otherwise, 2 on a query failure.
    """
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument(
        "--since",
        type=parse_since,
        help="when the stream started (ISO 8601, UTC unless an offset is given): "
        "only hours starting at or after it are compared",
    )
    ap.add_argument("--hours", type=int, default=6, help="hours to compare (default 6)")
    ap.add_argument("--tolerance", type=float, default=TOLERANCE, help="relative, 0.005 = 0.5%%")
    ap.add_argument("--questdb", default=QUESTDB, help="QuestDB HTTP base URL")
    ap.add_argument("--table", default=SHADOW_TABLE, help="shadow table")
    args = ap.parse_args(argv)
    start, end = window(datetime.now(UTC), args.hours)
    try:
        live, shadow = counts(args.questdb.rstrip("/"), start, end, args.table)
    except (requests.RequestException, KeyError, ValueError) as exc:
        print(f"compare: cannot query QuestDB: {exc.__class__.__name__}: {exc}")
        return 2
    result = compare(live, shadow, args.since, args.tolerance)
    print(report(result))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
