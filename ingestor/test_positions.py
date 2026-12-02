"""Seam A: one SIRI VehicleActivity -> one Position report row -> one ILP line.

The expected lines are pinned literals, taken from ingest.build_line as it stood before the
row/line split (#103): the bus_positions write path must stay byte-identical.
"""

import xml.etree.ElementTree as ET

import pytest
from positions import NS, from_activity, ilp_line, parse_record_key, record_key, to_ilp

SIRI = "http://www.siri.org.uk/siri"


def activity(body):
    """Parse one VehicleActivity element written without namespace prefixes."""
    return ET.fromstring(f'<VehicleActivity xmlns="{SIRI}">{body}</VehicleActivity>')


FULL = activity(
    """
    <RecordedAtTime>2026-11-29T10:15:30+00:00</RecordedAtTime>
    <MonitoredVehicleJourney>
      <LineRef>X5</LineRef>
      <DirectionRef>outbound</DirectionRef>
      <FramedVehicleJourneyRef><DatedVehicleJourneyRef>1234</DatedVehicleJourneyRef>
      </FramedVehicleJourneyRef>
      <PublishedLineName>X5</PublishedLineName>
      <OperatorRef>SCCM</OperatorRef>
      <OriginRef>0500CCITY</OriginRef>
      <OriginName>Cambridge Bus Station</OriginName>
      <DestinationRef>0590PSP</DestinationRef>
      <DestinationName>Oxford</DestinationName>
      <OriginAimedDepartureTime>2026-11-29T09:00:00+00:00</OriginAimedDepartureTime>
      <DestinationAimedArrivalTime>2026-11-29T12:30:00+00:00</DestinationAimedArrivalTime>
      <VehicleLocation><Longitude>0.1218</Longitude><Latitude>52.2053</Latitude>
      </VehicleLocation>
      <Bearing>270.0</Bearing>
      <BlockRef>B7</BlockRef>
      <VehicleRef>19642</VehicleRef>
    </MonitoredVehicleJourney>
    """
)

MINIMAL = activity(
    """
    <MonitoredVehicleJourney>
      <LineRef>1</LineRef>
      <VehicleLocation><Longitude>-1.5</Longitude><Latitude>53</Latitude></VehicleLocation>
      <VehicleRef>A1</VehicleRef>
    </MonitoredVehicleJourney>
    """
)

# Spaces, commas, equals, quotes and backslashes in every kind of value: symbols are
# cleaned, tags escaped, string fields quoted; an unparseable time is simply left out.
AWKWARD = activity(
    """
    <RecordedAtTime>not a time</RecordedAtTime>
    <MonitoredVehicleJourney>
      <LineRef>N 1,a</LineRef>
      <DirectionRef>in bound=1</DirectionRef>
      <OperatorRef>A B,C=D</OperatorRef>
      <OriginName>St "Mary's" \\ Gate, North</OriginName>
      <DestinationName>  padded  </DestinationName>
      <VehicleLocation><Longitude>-0.1</Longitude><Latitude>51.5</Latitude></VehicleLocation>
      <Bearing>  </Bearing>
      <VehicleRef>BUS 7,x</VehicleRef>
    </MonitoredVehicleJourney>
    """
)

PINNED = {
    "full": (
        FULL,
        "bus_positions,bus_id=19642,line=X5,operator=SCCM,direction=outbound "
        'lat=52.2053,lon=0.1218,bearing=270.0,journey_ref="1234",published_line="X5",'
        'origin_ref="0500CCITY",origin_name="Cambridge Bus Station",dest_ref="0590PSP",'
        'dest_name="Oxford",block_ref="B7",origin_aimed_dep=1795942800000i,'
        "dest_aimed_arr=1795955400000i,recorded_at=1795947330000i",
    ),
    "minimal": (MINIMAL, "bus_positions,bus_id=A1,line=1 lat=53.0,lon=-1.5,bearing=0.0"),
    "awkward": (
        AWKWARD,
        "bus_positions,bus_id=BUS_7_x,line=N_1_a,operator=A_B_C_D,direction=in_bound_1 "
        'lat=51.5,lon=-0.1,bearing=0.0,origin_name="St \\"Mary\'s\\" \\\\ Gate, North",'
        'dest_name="padded"',
    ),
}


@pytest.mark.parametrize("name", PINNED)
def test_ilp_line_is_byte_identical_to_the_old_build_line(name):
    v, line = PINNED[name]
    assert to_ilp(from_activity(v)) == line


def test_row_carries_every_column_with_none_for_absent_values():
    row = from_activity(MINIMAL)

    assert row == {
        "bus_id": "A1",
        "line": "1",
        "lat": 53.0,
        "lon": -1.5,
        "bearing": 0.0,
        "operator": None,
        "direction": None,
        "journey_ref": None,
        "published_line": None,
        "origin_ref": None,
        "origin_name": None,
        "dest_ref": None,
        "dest_name": None,
        "block_ref": None,
        "origin_aimed_dep": None,
        "dest_aimed_arr": None,
        "recorded_at": None,
    }


def test_row_holds_the_column_values_and_the_line_does_the_ilp_quoting():
    row = from_activity(AWKWARD)

    # Exactly what lands in the columns: symbols as cleaned/escaped for the tag, strings
    # raw (the quoting is ILP syntax, which QuestDB undoes), blank text treated as absent.
    assert row["bus_id"] == "BUS_7_x"
    assert row["operator"] == "A_B_C_D"
    assert row["origin_name"] == 'St "Mary\'s" \\ Gate, North'
    assert row["dest_name"] == "padded"
    assert row["bearing"] == 0.0
    assert row["recorded_at"] is None
    assert from_activity(FULL)["recorded_at"] == 1795947330000


def test_table_and_timestamp_are_the_callers_choice():
    line = to_ilp(from_activity(MINIMAL), table="shadow", ts_ns=1795947330000000000)

    assert line == "shadow,bus_id=A1,line=1 lat=53.0,lon=-1.5,bearing=0.0 1795947330000000000"


@pytest.mark.parametrize(
    "body, error",
    [
        ("<VehicleRef>A</VehicleRef><Latitude>x</Latitude><Longitude>1</Longitude>", ValueError),
        ("<VehicleRef>A</VehicleRef><Longitude>1</Longitude><LineRef>1</LineRef>", TypeError),
    ],
)
def test_unusable_activity_raises_the_errors_ingest_skips(body, error):
    v = activity(f"<MonitoredVehicleJourney>{body}</MonitoredVehicleJourney>")
    with pytest.raises(error):
        from_activity(v)


def test_missing_vehicle_ref_becomes_the_placeholder_as_before():
    v = activity(
        "<MonitoredVehicleJourney><LineRef>1</LineRef><Latitude>1</Latitude>"
        "<Longitude>2</Longitude></MonitoredVehicleJourney>"
    )
    assert from_activity(v)["bus_id"] == "UKN"


def test_namespace_map_is_the_siri_one():
    assert NS == {"siri": SIRI}


def test_a_null_bearing_from_the_stream_is_left_out_not_written_as_none():
    # The Avro schema allows a null bearing even though from_activity always sets one.
    row = dict(from_activity(MINIMAL), bearing=None)

    assert to_ilp(row) == "bus_positions,bus_id=A1,line=1 lat=53.0,lon=-1.5"


def test_ilp_line_quotes_strings_marks_integers_and_leaves_out_absent_values():
    line = ilp_line(
        "t",
        [("stage", "consume"), ("operator", None), ("topic", "bus-positions")],
        [("detail", 'say "hi" \\ bye'), ("kafka_offset", 7), ("lat", 52.25), ("gone", None)],
    )

    assert line == (
        't,stage=consume,topic=bus-positions detail="say \\"hi\\" \\\\ bye",'
        "kafka_offset=7i,lat=52.25"
    )


def test_ilp_line_ends_with_the_designated_timestamp_when_given():
    assert ilp_line("t", [("a", "x")], [("n", 1)], ts_ns=5) == "t,a=x n=1i 5"


def test_record_key_is_operator_and_bus_id_and_parses_back():
    assert record_key({"operator": "SCCM", "bus_id": "19622"}) == "SCCM:19622"
    assert record_key({"operator": None, "bus_id": "19622"}) == ":19622"
    assert parse_record_key(b"SCCM:19622") == ("SCCM", "19622")
    assert parse_record_key(b":19622") == (None, "19622")


@pytest.mark.parametrize(
    ("key", "parts"),
    [(None, (None, None)), (b"", (None, None)), (b"no-colon", ("no-colon", None))],
)
def test_a_key_from_outside_parses_without_raising(key, parts):
    assert parse_record_key(key) == parts


def test_a_line_break_in_a_symbol_tag_or_string_becomes_a_space_on_one_ilp_line():
    # #107: an unescaped line break splits the ILP line, and QuestDB rejects the whole batch.
    v = activity(
        "<MonitoredVehicleJourney><LineRef>X5</LineRef><OperatorRef>SC&#13;CM</OperatorRef>"
        "<OriginName>Cambridge&#13;&#10;Bus Station</OriginName><VehicleLocation>"
        "<Longitude>0.1218</Longitude><Latitude>52.2053</Latitude></VehicleLocation>"
        "<VehicleRef>19&#10;642</VehicleRef></MonitoredVehicleJourney>"
    )

    line = to_ilp(from_activity(v))

    assert "\n" not in line and "\r" not in line
    assert line.startswith("bus_positions,bus_id=19_642,line=X5,operator=SC_CM ")
    assert 'origin_name="Cambridge  Bus Station"' in line
