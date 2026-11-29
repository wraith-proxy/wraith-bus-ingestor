"""QuestDB's HTTP API as the stream's writers use it: tables declared up front, with a TTL.

Both stream tables (the shadow table in consume.py, the dead-letter table in deadletter.py)
are pre-created rather than left to ILP auto-create, which would infer other column types,
skip dedup and set no TTL. The archiver only moves bus_positions, so a TTL is what bounds
these tables on the SSD.
"""

import requests


def ensure_table(url, ddl, table, ttl, timeout_s):
    """Create a table if missing, and hold it to its TTL.

    The ALTER is idempotent and covers a table created before its DDL carried the TTL.

    Args:
        url: QuestDB HTTP base URL, without a trailing slash.
        ddl: The table's idempotent CREATE TABLE IF NOT EXISTS statement.
        table: Table name.
        ttl: TTL as QuestDB takes it, e.g. "3 DAYS".
        timeout_s: Seconds per request.

    Raises:
        requests.RequestException: QuestDB refused the DDL or could not be reached.
    """
    for query in (ddl, f"ALTER TABLE {table} SET TTL {ttl};"):
        r = requests.get(f"{url}/exec", params={"query": query}, timeout=timeout_s)
        r.raise_for_status()
