"""Position reports: one SIRI VehicleActivity as a row, and a row as one ILP line.

A row is a plain dict holding exactly what lands in the bus_positions columns, with None for
an absent value. Both writers use it: the ingestor's direct write to bus_positions and the
stream consumer's write to the shadow table (ADR-0012), so the two can only differ in the
table name and the timestamp. The stream's record key and every ILP line the ingestor
image writes (dead letters included) are built here too, so there is one escaping rule set.
Pure: no environment reads, no I/O.
"""

from datetime import datetime

NS = {"siri": "http://www.siri.org.uk/siri"}


def _one_line(val):
    """A line break would end the ILP line, and QuestDB rejects the whole batch (#107)."""
    return val.replace("\r", " ").replace("\n", " ")


def clean(sym):
    """Make a value safe as an ILP symbol, or return the placeholder.

    Args:
        sym: Raw symbol, possibly None or empty.

    Returns:
        The symbol with line breaks, spaces and commas replaced by underscores, or
        "UKN" when it is empty.
    """
    return _one_line(sym).replace(" ", "_").replace(",", "_") if sym else "UKN"


def esc_tag(val):
    """ILP tag values cannot carry line breaks, spaces, commas or equals signs unescaped.

    Args:
        val: Tag value to escape.

    Returns:
        The value with those characters replaced by underscores.
    """
    return _one_line(val).replace(" ", "_").replace(",", "_").replace("=", "_")


def esc_str(val):
    """ILP string field values are double-quoted; escape quotes and backslashes.

    Args:
        val: String value to escape.

    Returns:
        The escaped value, with each line break replaced by a space.
    """
    return _one_line(val).replace("\\", "\\\\").replace('"', '\\"')


def text(el, path):
    """Return the stripped text of a SIRI child element.

    Args:
        el: Parent XML element.
        path: ElementTree path relative to ``el``, using the siri namespace.

    Returns:
        The stripped text, or None when the element or its text is missing.
    """
    node = el.find(path, NS)
    return node.text.strip() if node is not None and node.text else None


def epoch_ms(stamp):
    """SIRI timestamps are ISO8601, usually with a +00:00 offset.

    Args:
        stamp: ISO8601 timestamp string, or None.

    Returns:
        Milliseconds since the epoch, or None when empty or unparseable.
    """
    if not stamp:
        return None
    try:
        return int(datetime.fromisoformat(stamp).timestamp() * 1000)
    except ValueError:
        return None


# Optional SYMBOL columns, written as ILP tags when present. Tags are indexed SYMBOLs in
# QuestDB, so only low-cardinality values go here.
TAG_FIELDS = (
    ("operator", ".//siri:OperatorRef"),
    ("direction", ".//siri:DirectionRef"),
)
# SIRI element -> ILP string field. Tags and numerics are handled separately
# because ILP needs a different syntax for each.
STRING_FIELDS = (
    ("journey_ref", ".//siri:FramedVehicleJourneyRef/siri:DatedVehicleJourneyRef"),
    ("published_line", ".//siri:PublishedLineName"),
    ("origin_ref", ".//siri:OriginRef"),
    ("origin_name", ".//siri:OriginName"),
    ("dest_ref", ".//siri:DestinationRef"),
    ("dest_name", ".//siri:DestinationName"),
    ("block_ref", ".//siri:BlockRef"),
)
TIME_FIELDS = (
    ("origin_aimed_dep", ".//siri:OriginAimedDepartureTime"),
    ("dest_aimed_arr", ".//siri:DestinationAimedArrivalTime"),
    ("recorded_at", "./siri:RecordedAtTime"),
)


def from_activity(v):
    """One Position report row per VehicleActivity.

    Args:
        v: A siri VehicleActivity XML element.

    Returns:
        The row: bus_id and line as cleaned symbols, operator and direction as escaped
        tags, lat/lon/bearing as floats (bearing 0.0 when missing), the string fields raw,
        and the three times as epoch milliseconds. Absent optional values are None.

    Raises:
        TypeError: Latitude or longitude is missing or has no text.
        ValueError: Latitude or longitude is not a number.
    """
    row = {
        "bus_id": clean(text(v, ".//siri:VehicleRef")),
        "line": clean(text(v, ".//siri:LineRef")),
        "lat": float(text(v, ".//siri:Latitude")),
        "lon": float(text(v, ".//siri:Longitude")),
    }
    bearing = text(v, ".//siri:Bearing")
    row["bearing"] = float(bearing) if bearing else 0.0
    for name, path in TAG_FIELDS:
        val = text(v, path)
        row[name] = esc_tag(val) if val else None
    for name, path in STRING_FIELDS:
        row[name] = text(v, path) or None
    for name, path in TIME_FIELDS:
        row[name] = epoch_ms(text(v, path))
    return row


def _ilp_field(name, value):
    if isinstance(value, str):
        return f'{name}="{esc_str(value)}"'
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{name}={value}i"
    if isinstance(value, float):
        return f"{name}={value}"
    raise TypeError(f"no ILP field type for {name}={value!r}")


def ilp_line(table, tags, fields, ts_ns=None):
    """One ILP line from its parts; a None value leaves its tag or field out.

    Args:
        table: The measurement (table) to write to.
        tags: (name, value) pairs, written as given: each value must already be safe as an
            ILP tag (clean or esc_tag).
        fields: (name, value) pairs, written by type: a str quoted (esc_str), an int with
            ILP's integer suffix, a float as Python prints it.
        ts_ns: Designated timestamp in nanoseconds, or None to let QuestDB stamp the row
            with its receive time.

    Returns:
        The ILP line, without a trailing newline.

    Raises:
        TypeError: A field value is none of str, int or float.
    """
    tag_part = "".join(f",{name}={value}" for name, value in tags if value is not None)
    field_part = ",".join(_ilp_field(name, value) for name, value in fields if value is not None)
    line = f"{table}{tag_part} {field_part}"
    return line if ts_ns is None else f"{line} {ts_ns}"


def to_ilp(row, table="bus_positions", ts_ns=None):
    """One ILP line for a row.

    Args:
        row: A Position report row, as from_activity returns it.
        table: The measurement (table) to write to.
        ts_ns: Designated timestamp in nanoseconds, or None to let QuestDB stamp the row
            with its receive time (what the ingestor's direct write has always done).

    Returns:
        The ILP line, without a trailing newline.
    """
    tags = [("bus_id", row["bus_id"]), ("line", row["line"])]
    tags += [(name, esc_tag(row[name])) for name, _ in TAG_FIELDS if row[name]]
    fields = [("lat", row["lat"]), ("lon", row["lon"]), ("bearing", row["bearing"])]
    fields += [(name, row[name]) for name, _ in STRING_FIELDS if row[name]]
    fields += [(name, row[name]) for name, _ in TIME_FIELDS]
    return ilp_line(table, tags, fields, ts_ns)


def record_key(row):
    """The stream's record key for a row: operator and bus id (bus ids repeat across operators).

    Args:
        row: A Position report row.

    Returns:
        "operator:bus_id", the operator empty when unknown.
    """
    return f"{row['operator'] or ''}:{row['bus_id']}"


def parse_record_key(key):
    """Operator and bus id back from a record key's bytes, whatever those bytes are.

    Args:
        key: The key as consumed, or None. Not necessarily one record_key made: a garbage
            record's key is arbitrary bytes.

    Returns:
        (operator, bus_id), each None when absent or empty.
    """
    if not key:
        return None, None
    operator, _, bus_id = key.decode("utf-8", "replace").partition(":")
    return operator or None, bus_id or None
