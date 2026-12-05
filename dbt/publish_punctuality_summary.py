"""Publish per-Line and system punctuality and ETA model-fit summaries into QuestDB.

Run by build.sh right after the marts are published (mv'd to
wraith_bus_ingestor.duckdb), so this reads the same file the API now
serves -- one authoritative snapshot, not the scratch build warehouse.

QuestDB rather than the duckdb marts themselves, same reason as
publish_run_results.py: duckdb has no wire protocol Grafana can reach.
Punctuality is shipped, not computed: each row of the line_punctuality_summary
mart, where dbt has already taken one Line's on-time count, median and p90
over its own journeys, becomes one line_punctuality_summary row in QuestDB,
tagged with its operator and line and otherwise unchanged; the one row of the
system_punctuality_summary mart, taken by dbt over every journey at once,
becomes one untagged system_punctuality_summary row. The ETA model fit is
shipped the same way: the one row of the eta_model_summary mart, where dbt has
averaged r2 and speed and counted the weak fits over the real per-Operator-Line
models, becomes one eta_model_summary row. This module does no arithmetic.

Usage: publish_punctuality_summary.py [marts_path]. The marts file defaults to
wraith_bus_ingestor.duckdb beside this script. Environment: QUESTDB_HTTP
(default http://localhost:9001). Exit code: always 0.

This module must never write to the duckdb marts (it opens them read-only) and
must never fail a build: every error degrades to a warning.
"""

import os
import sys
import urllib.request
from datetime import UTC, datetime

QUESTDB_HTTP = os.environ.get("QUESTDB_HTTP", "http://localhost:9001")
QUESTDB_ILP_URL = QUESTDB_HTTP.rstrip("/") + "/write"

DEFAULT_MARTS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "wraith_bus_ingestor.duckdb"
)

def esc_tag(val):
    """Escape a value for use as an ILP tag.

    Args:
        val: The tag value; converted with str().

    Returns:
        The value with spaces, commas and equals signs replaced by underscores.
    """
    return str(val).replace(" ", "_").replace(",", "_").replace("=", "_")


def _rows(con, table):
    """Read every row of a mart as a dict keyed by column name."""
    cursor = con.execute(f"select * from {table}")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _punctuality_fields(row):
    """Format one punctuality row's figures, unchanged, as ILP fields."""
    return (
        f"n_journeys={int(row['n_journeys'])}i,"
        f"on_time_journeys={int(row['on_time_journeys'])}i,"
        f"median_delay_s={float(row['median_delay_s'])},"
        f"p90_delay_s={float(row['p90_delay_s'])}"
    )


def _eta_fields(row):
    """Format the eta_model_summary row's figures, unchanged, as ILP fields."""
    return (
        f"avg_r2={float(row['avg_r2'])},"
        f"pct_weak_fit={float(row['pct_weak_fit'])},"
        f"avg_speed_kmh={float(row['avg_speed_kmh'])},"
        f"n_models={int(row['n_models'])}i"
    )


def build_lines(con):
    """Turn the duckdb marts into ILP lines.

    Reads and formats only; publish() does the POST, so this runs against any
    duckdb connection, live or a fixture, with no QuestDB.

    Args:
        con: An open duckdb connection with the line_punctuality_summary,
            system_punctuality_summary and eta_model_summary marts.

    Returns:
        ILP lines: one line_punctuality_summary line per Line (operator, line),
        one system_punctuality_summary line (none when the mart is empty), then
        one eta_model_summary line (none when there is no model).
    """
    ts = int(datetime.now(UTC).timestamp() * 1_000_000_000)
    lines = []

    line_summary_rows = _rows(con, "line_punctuality_summary")
    for row in line_summary_rows:
        tags = f"operator={esc_tag(row['operator'])},line={esc_tag(row['line'])}"
        lines.append(f"line_punctuality_summary,{tags} {_punctuality_fields(row)} {ts}")

    system_summary_rows = _rows(con, "system_punctuality_summary")
    for row in system_summary_rows:
        lines.append(f"system_punctuality_summary {_punctuality_fields(row)} {ts}")

    for row in _rows(con, "eta_model_summary"):
        if not row["n_models"]:
            continue  # no model, so the mart's figures are NULL: nothing to ship
        lines.append(f"eta_model_summary {_eta_fields(row)} {ts}")
    return lines


def publish(marts_path):
    """Read the marts read-only and POST the summaries to QuestDB.

    Args:
        marts_path: Path to the published duckdb marts file.

    Returns:
        A (line_count, http_status) tuple.

    Raises:
        duckdb.Error: If the marts file cannot be opened or queried.
        urllib.error.URLError: If QuestDB is unreachable or rejects the write.
    """
    import duckdb

    con = duckdb.connect(marts_path, read_only=True)
    try:
        lines = build_lines(con)
    finally:
        con.close()
    body = ("\n".join(lines) + "\n").encode()
    req = urllib.request.Request(QUESTDB_ILP_URL, data=body, method="POST")
    with urllib.request.urlopen(req, timeout=10) as response:
        return len(lines), response.status


def main():
    """Publish the summaries for argv[1], or the default marts file.

    Always exits 0; a failure is reported as a warning on stderr.
    """
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MARTS
    # Same rule as publish_run_results.py: a dashboard missing a datapoint is
    # a much smaller problem than a nightly build dying because a metrics
    # sink was unreachable, so every failure here degrades to a warning.
    try:
        count, status = publish(path)
        print(f"published {count} lines to {QUESTDB_ILP_URL} (questdb {status})")
    except Exception as exc:
        print(f"WARNING: could not publish punctuality summary: {exc}", file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
