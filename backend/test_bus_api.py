"""Plain-assert tests for the pure bus logic. Run: python test_bus_api.py

No pytest, no fixtures. Intended to run inside the api container, where flask
and duckdb are installed:  docker compose exec api python test_bus_api.py
"""

import json
import urllib.parse
from datetime import UTC, datetime

import app

import gtfs


def _inject_stops(stops):
    """Stand in for NaPTAN: the positions predict() will find for these ATCO
    codes. Freezes the reader's mtime check so nothing reloads or clears them."""
    gtfs._state.update(mtime=None, checked=float('inf'))
    gtfs._clear()
    gtfs._stops.update(stops)


def test_haversine():
    # Same point.
    assert app.haversine_km(53.4, -2.2, 53.4, -2.2) == 0.0

    # One degree of latitude is ~111.19 km anywhere on the globe.
    d = app.haversine_km(53.0, -2.0, 54.0, -2.0)
    assert 111.0 < d < 111.4, d

    # Manchester Piccadilly -> Stockport is about 9 km.
    d = app.haversine_km(53.4774, -2.2309, 53.4084, -2.1494)
    assert 8.5 < d < 9.5, d

    # Symmetric, and longitude degrees shrink with latitude.
    a = app.haversine_km(53.4774, -2.2309, 53.4084, -2.1494)
    b = app.haversine_km(53.4084, -2.1494, 53.4774, -2.2309)
    assert abs(a - b) < 1e-9
    assert app.haversine_km(53.0, -2.0, 53.0, -1.0) < 111.0

    # 100 m stop radius: ~0.001 degrees of latitude is ~111 m.
    assert app.haversine_km(53.0, -2.0, 53.001, -2.0) > app.STOP_RADIUS_KM


def test_rag_boundaries():
    # UK PTI window: 1 min early to 5 min late inclusive is on time.
    assert app.classify_status(-61) == 'early'
    assert app.classify_status(-60) == 'on_time'
    assert app.classify_status(0) == 'on_time'
    assert app.classify_status(300) == 'on_time'
    assert app.classify_status(301) == 'late'
    assert app.classify_status(None) == 'unknown'
    # Well outside in both directions.
    assert app.classify_status(-3600) == 'early'
    assert app.classify_status(3600) == 'late'


def test_model_fallback_chain():
    """The 9-rung grain walk: five rungs on the bus's own Line, then three
    Operator-wide rungs, then global. The ladder falls back within the
    Operator and never across: no rung pools Lines across Operators."""
    def row(tag):
        return {'slope_s_per_km': 1.0, 'intercept_s': 0.0, 'r2': 0.5, 'n_obs': 10, 'tag': tag}
    full = {
        ('BEVC', '88', 'inbound', 'weekday', 'am_peak'): row('exact'),
        ('BEVC', '88', 'inbound', 'weekday', '*'): row('dir_day'),
        ('BEVC', '88', 'inbound', '*', 'am_peak'): row('dir_band'),
        ('BEVC', '88', 'inbound', '*', '*'): row('dir'),
        ('BEVC', '88', '*', '*', '*'): row('line'),
        ('BEVC', '*', '*', 'weekday', 'am_peak'): row('op_day_band'),
        ('BEVC', '*', '*', '*', 'am_peak'): row('op_band'),
        ('BEVC', '*', '*', '*', '*'): row('op'),
        ('*', '*', '*', '*', '*'): row('global'),
    }

    def pick(models, operator='BEVC', line='88'):
        return app.pick_model(models, operator, line, 'inbound', 'weekday', 'am_peak')

    for key, source, tag in (
        (('BEVC', '88', 'inbound', 'weekday', 'am_peak'),
         'operator+line+direction+day+hour_band', 'exact'),
        (('BEVC', '88', 'inbound', 'weekday', '*'), 'operator+line+direction+day', 'dir_day'),
        (('BEVC', '88', 'inbound', '*', 'am_peak'),
         'operator+line+direction+hour_band', 'dir_band'),
        (('BEVC', '88', 'inbound', '*', '*'), 'operator+line+direction', 'dir'),
        (('BEVC', '88', '*', '*', '*'), 'operator+line', 'line'),
        (('BEVC', '*', '*', 'weekday', 'am_peak'), 'operator+day+hour_band', 'op_day_band'),
        (('BEVC', '*', '*', '*', 'am_peak'), 'operator+hour_band', 'op_band'),
        (('BEVC', '*', '*', '*', '*'), 'operator', 'op'),
        (('*', '*', '*', '*', '*'), 'global', 'global'),
    ):
        m = pick(full)
        assert m['source'] == source and m['tag'] == tag, (m, source)
        del full[key]          # strip the rung we just matched, walk to the next
    assert pick(full) is None  # nothing left -> no model, not an exception

    # A Line with no model of its own (the ANEA case) lands on its Operator's
    # wide rows, finest first, never on another Operator's rows.
    wide = {
        ('ANEA', '*', '*', 'weekday', 'am_peak'): row('anea_day_band'),
        ('ANEA', '*', '*', '*', 'am_peak'): row('anea_band'),
        ('ANEA', '*', '*', '*', '*'): row('anea'),
        ('BEVC', '*', '*', '*', '*'): row('bevc'),
        ('*', '*', '*', '*', '*'): row('global'),
    }
    m = pick(wide, 'ANEA', '88')
    assert m['source'] == 'operator+day+hour_band' and m['tag'] == 'anea_day_band'
    del wide[('ANEA', '*', '*', 'weekday', 'am_peak')]
    assert pick(wide, 'ANEA', '88')['source'] == 'operator+hour_band'
    del wide[('ANEA', '*', '*', '*', 'am_peak')]
    assert pick(wide, 'ANEA', '88')['source'] == 'operator'
    # An Operator with no rows at all goes to global, not to another Operator.
    assert pick(wide, 'NOPE', '88')['source'] == 'global'

    # A missing Operator matches no operator rung: straight to global.
    for missing in (None, ''):
        assert pick(wide, missing, '88')['tag'] == 'global'

    # Stale pooled ('*', line, ...) rows are never consulted.
    stale = {
        ('*', '88', 'inbound', 'weekday', 'am_peak'): row('stale_exact'),
        ('*', '88', '*', '*', '*'): row('stale_line'),
        ('*', '*', '*', '*', '*'): row('global'),
    }
    for operator in ('BEVC', None, ''):
        assert pick(stale, operator)['tag'] == 'global', operator

    # A day miss alone must not cost the hour_band grain.
    dayless = {('BEVC', '88', 'inbound', 'weekday', 'am_peak'): row('weekday_only'),
               ('BEVC', '88', 'inbound', '*', 'am_peak'): row('any_day'),
               ('BEVC', '88', '*', '*', '*'): row('line')}
    m = app.pick_model(dayless, 'BEVC', '88', 'inbound', 'sat', 'am_peak')
    assert m['source'] == 'operator+line+direction+hour_band' and m['tag'] == 'any_day'

    # Direction mismatch or absence falls through to the direction-agnostic rung.
    mismatched = {('BEVC', '88', 'outbound', 'weekday', 'am_peak'): row('marts_dir'),
                  ('BEVC', '88', '*', '*', '*'): row('line')}
    assert pick(mismatched)['tag'] == 'line'
    assert app.pick_model(mismatched, 'BEVC', '88', None, 'weekday', 'am_peak')['tag'] == 'line'

    # The picker never mutates the marts it was handed.
    glob = {('*', '*', '*', '*', '*'): row('global')}
    assert app.pick_model(glob, 'BEVC', '999', 'outbound', 'sun', 'night')['source'] == 'global'
    assert 'source' not in glob[('*', '*', '*', '*', '*')]


def test_marts_age_and_staleness():
    assert app.marts_age_hours({'built_at': None}) is None
    assert app.marts_age_hours({'built_at': 'rubbish'}) is None
    recent = app.iso_from_epoch_s(app.time.time() - 3600)
    age = app.marts_age_hours({'built_at': recent})
    assert 0.9 < age < 1.1, age
    old = app.iso_from_epoch_s(app.time.time() - 10 * 24 * 3600)
    assert app.marts_age_hours({'built_at': old}) > app.STALE_AFTER_HOURS


def test_query_normalisation():
    assert app.normalise_query('WILMSLOW') == 'WILMSLOW'
    assert app.normalise_query('  wilmslow  ') == 'WILMSLOW'
    assert app.normalise_query('Stockport, Cheshire') == 'STOCKPORT CHESHIRE'
    assert app.normalise_query("Stoke-on-Trent") == 'STOKE ON TRENT'
    assert app.normalise_query('newton   le   willows') == 'NEWTON LE WILLOWS'
    assert app.normalise_query("St. Helen's") == 'ST HELEN S'
    assert app.normalise_query('A6 corridor') == 'A6 CORRIDOR'
    assert app.normalise_query('') == ''
    assert app.normalise_query(None) == ''
    assert app.normalise_query('!!!') == ''


def test_hour_band():
    def band(h):
        return app.hour_band(datetime(2026, 9, 12, h, 0, tzinfo=UTC))
    assert band(3) == 'night'
    assert band(7) == 'am_peak'
    assert band(12) == 'inter'
    assert band(17) == 'pm_peak'
    assert band(20) == 'evening'
    assert band(23) == 'night'


def test_local_time_grain_under_bst_and_gmt():
    """hour_band and day_type MUST come from Europe/London, not UTC.

    Every one of these timestamps is chosen so that UTC gives the wrong answer
    during BST and the same answer during GMT -- so the assertions fail if the
    clock is ever read as UTC again, and the GMT half proves the offset is not
    simply hardcoded to +1."""
    assert str(app.local_zone()) == 'Europe/London', (
        'Europe/London did not load: the image needs the tzdata package')

    # --- BST (UTC+1) -----------------------------------------------------
    # 2026-07-03 23:30 UTC is Saturday 00:30 local. On UTC this files under
    # Friday, i.e. 'weekday' -- the exact bug the amendment calls out.
    d = app.local_dt(1783121400)
    assert d.hour == 0 and d.utcoffset().total_seconds() == 3600
    assert app.day_type(d) == 'sat'
    assert app.hour_band(d) == 'night'

    # 05:30 UTC is 06:30 local: 'am_peak' locally, 'night' on UTC.
    d = app.local_dt(1783143000)
    assert d.hour == 6
    assert app.hour_band(d) == 'am_peak'
    assert app.hour_band(datetime.fromtimestamp(1783143000, tz=UTC)) == 'night'

    # Sunday 23:30 UTC is Monday 00:30 local -> 'weekday', not 'sun'.
    d = app.local_dt(1783294200)
    assert app.day_type(d) == 'weekday'

    # --- GMT (UTC+0, January) -------------------------------------------
    # Same clock times in winter: local == UTC, so the buckets must not shift.
    d = app.local_dt(1768001400)          # 2026-01-09 23:30 local, a Friday
    assert d.hour == 23 and d.utcoffset().total_seconds() == 0
    assert app.day_type(d) == 'weekday'
    assert app.hour_band(d) == 'night'

    d = app.local_dt(1768023000)          # 2026-01-10 05:30 local, a Saturday
    assert d.hour == 5
    assert app.day_type(d) == 'sat'
    assert app.hour_band(d) == 'night'    # 05:30 really is night in winter

    d = app.local_dt(1768174200)          # 2026-01-11 23:30 local, a Sunday
    assert app.day_type(d) == 'sun'

    # Bank holidays are deliberately not modelled: they file as 'weekday'.
    boxing_day = app.local_dt(datetime(2026, 12, 28, 12, 0,
                                       tzinfo=UTC).timestamp())
    assert app.day_type(boxing_day) == 'weekday'


def test_display_name():
    assert app.display_name('Stockport_Interchange') == 'Stockport Interchange'
    assert app.display_name('Manchester Piccadilly') == 'Manchester Piccadilly'
    assert app.display_name(None) is None
    assert app.display_name('') is None


def test_time_helpers():
    assert app.iso_from_millis(0) == '1970-01-01T00:00:00Z'
    assert app.iso_from_millis(None) is None
    assert app.iso_from_millis('not-a-number') is None
    assert app.iso_from_epoch_s(None) is None
    assert app.epoch_from_qdb_timestamp('1970-01-01T00:00:00.000000Z') == 0.0
    assert app.epoch_from_qdb_timestamp(None) is None
    assert app.epoch_from_qdb_timestamp('rubbish') is None


def test_openapi_spec_covers_every_route_with_no_duplicate_schema_names():
    """flask-smorest/apispec setup, not a route's own logic: every real route
    must appear in the generated spec (this is the entire point of using
    decorator-generated docs instead of a hand-maintained file -- it cannot
    silently drift), and apispec must not have silently renamed a schema
    (schemas.ApiErrorSchema colliding with flask-smorest's own built-in
    'Error' schema did exactly this once, 2026-09-24 -- see app.py's own
    comment on why it isn't named ErrorSchema)."""
    with app.app.test_request_context():
        spec = app.api.spec.to_dict()
    real_routes = {r.rule for r in app.app.url_map.iter_rules()
                  if r.rule.startswith(('/bus', '/route', '/search', '/model-info', '/metrics'))}
    spec_paths = {p.replace('{bus_id}', '<bus_id>') for p in spec['paths']}
    assert real_routes == spec_paths
    # apispec appends a digit (Error1, Error2, ...) to a name it can't tell
    # apart from an existing one -- never legitimate for a hand-named schema.
    schema_names = list(spec['components']['schemas'])
    assert not any(n[-1].isdigit() for n in schema_names), schema_names


def test_bus_id_whitelist():
    for good in ('ABC-1', 'SCMN_1234', 'bus.42', 'a:b'):
        assert app.BUS_ID_RE.match(good), good
    for bad in ("x' OR '1'='1", 'a b', "o'brien", 'a;drop', '', 'x' * 65, 'a%27'):
        assert not app.BUS_ID_RE.match(bad), bad


def test_predict_guards():
    """Absurd distances and journey remainders must degrade to 'unknown'."""
    marts = dict(app.EMPTY_MARTS)
    marts['eta'] = {('*', '*', '*', '*', '*'): {'slope_s_per_km': 120.0, 'intercept_s': 60.0,
                                                'r2': 0.4, 'n_obs': 99}}
    # Destination stop 200 km away -> beyond MAX_REMAINING_KM.
    _inject_stops({'FAR': {'atco': 'FAR', 'name': 'Far', 'locality': 'X',
                                     'lat': 55.3, 'lon': -2.2, 'seq': 1}})
    now = 1_757_600_000.0
    row = {'line': '88', 'direction': 'inbound', 'lat': 53.4, 'lon': -2.2,
           'dest_ref': 'FAR', 'dest_aimed_arr': int(now * 1000)}
    frag, model, pred = app.predict(row, marts, now)
    assert frag['status'] == 'unknown' and frag['delay_s'] is None
    assert frag['remaining_km'] > app.MAX_REMAINING_KM
    assert model is not None  # a model matched; the guard rejected the distance
    # The regression was rejected, but dest_aimed_arr is a live timetable
    # value -- every bus should still get an ETA where one is honestly
    # available, so it falls back to the bare timetable.
    assert frag['eta_iso'] is not None and frag['eta_source'] == 'timetable_raw'

    # 50 km out at 120 s/km = 6000 s + 60 s -> over the 4 hour rail? No: 6060 s.
    _inject_stops({'NEAR': {'atco': 'NEAR', 'name': 'Near', 'locality': 'X',
                                      'lat': 53.85, 'lon': -2.2, 'seq': 1}})
    row['dest_ref'] = 'NEAR'
    # Give it an origin too, so schedule adherence -- not the regression -- can
    # produce the delay. Still sitting at the origin with half the journey's
    # scheduled time already spent, so: late. (Not the WHOLE scheduled time:
    # that now trips the implausible-delay rail, which is its own test.)
    gtfs._stops['ORIG'] = {'atco': 'ORIG', 'name': 'Orig', 'locality': 'X',
                                     'lat': 53.4, 'lon': -2.2, 'seq': 0}
    row['origin_ref'] = 'ORIG'
    row['origin_aimed_dep'] = int((now - 1200) * 1000)
    row['dest_aimed_arr'] = int((now + 1200) * 1000)
    frag, _m, pred = app.predict(row, marts, now)
    assert frag['eta_iso'] is not None
    assert frag['delay_s'] > 0 and frag['status'] == 'late'
    assert frag['delay_source'] == 'progress_distance'
    assert pred > now

    # Same distance, a slope that pushes the remainder past 4 hours: the
    # regression is rejected, but adherence still answers, so the status stands.
    marts['eta'][('*', '*', '*', '*', '*')]['slope_s_per_km'] = 400.0
    frag, _m, _p = app.predict(row, marts, now)
    assert frag['status'] == 'late' and frag['delay_source'] == 'progress_distance'
    # Drop the timetable and the regression alone cannot colour the map.
    frag, _m, _p = app.predict(dict(row, origin_aimed_dep=None), marts, now)
    assert frag['status'] == 'unknown' and frag['delay_s'] is None

    # No marts at all -> no model, no regression, no delay -- but row still
    # carries a live dest_aimed_arr, so the bare-timetable fallback still
    # gives an ETA. Only a row with genuinely nothing (see below) gets None.
    _inject_stops({})                      # and no NaPTAN positions either
    frag, model, pred = app.predict(row, dict(app.EMPTY_MARTS), now)
    assert frag['remaining_km'] is None and frag['delay_s'] is None
    assert frag['delay_source'] is None and frag['status'] == 'unknown'
    assert frag['eta_iso'] is not None and frag['eta_source'] == 'timetable_raw'
    assert model is None and pred is not None

    # Truly nothing to go on: no marts, no timetable, no prior cached ETA.
    bare = dict(row, dest_aimed_arr=None)
    frag, model, pred = app.predict(bare, dict(app.EMPTY_MARTS), now)
    assert frag == {'remaining_km': None, 'eta_iso': None, 'eta_source': None,
                    'delay_s': None, 'delay_source': None, 'status': 'unknown'}
    assert model is None and pred is None


def test_predict_uses_a_pinned_trip_ahead_of_the_regression():
    """ROADMAP.md 1.13.0 / ADR-0008 Phase 2: a vehicle whose journey pins to a
    GTFS trip uses that trip's own scheduled arrival instead of the
    regression, even when a model would otherwise have matched -- and even
    when the live feed itself gave no dest_aimed_arr at all (gtfs.gtfs.py's
    own test found a real live bus in exactly that state)."""
    now = 1_757_600_000.0
    marts = dict(app.EMPTY_MARTS)
    marts['eta'] = {('*', '*', '*', '*', '*'): {'slope_s_per_km': 120.0, 'intercept_s': 60.0,
                                                'r2': 0.4, 'n_obs': 99}}
    _inject_stops({'NEAR': {'atco': 'NEAR', 'name': 'Near', 'locality': 'X',
                            'lat': 53.85, 'lon': -2.2, 'seq': 1}})
    row = {'line': '88', 'direction': 'inbound', 'operator': 'OP1',
           'lat': 53.4, 'lon': -2.2, 'origin_ref': 'ORIG', 'dest_ref': 'NEAR',
           'origin_aimed_dep': int(now * 1000), 'dest_aimed_arr': None}
    key = (row['operator'], row['line'], row['origin_ref'], row['origin_aimed_dep'])
    pinned_arrival = now + 900   # 15 minutes from the pinned trip's own schedule
    gtfs._pins[key] = {'trip_id': 'T1', 'anchor_epoch_s': pinned_arrival - 300,
                       'stops': [{'atco': 'ORIG', 'seq': 1, 'arr_secs': 0, 'dep_secs': 0},
                                 {'atco': 'NEAR', 'seq': 2, 'arr_secs': 300, 'dep_secs': 300}]}
    try:
        frag, model, pred = app.predict(row, marts, now)
        assert model is not None                          # regression matched...
        assert frag['eta_source'] == 'timetable_pinned'    # ...but the pin wins
        assert pred == pinned_arrival
        assert frag['eta_iso'] == app.iso_from_epoch_s(pinned_arrival)

        # An unpinned bus (no key in gtfs._pins) is completely unaffected --
        # purely additive, exactly as ADR-0008 requires.
        other = dict(row, origin_ref='ELSEWHERE')
        frag2, _m, _p = app.predict(other, marts, now)
        assert frag2['eta_source'] == 'regression'
    finally:
        gtfs._pins.pop(key, None)


def test_stale_aimed_time_never_predicts_the_past():
    """2026-09-25: live buses were showing predicted arrivals up to 34
    minutes in the past (eta_source timetable_raw) -- a bus running behind
    schedule with no computable delay has an aimed arrival that is itself
    already in the past (that's what 'late' means), but 'no delay applied,
    since we have none' must not mean displaying an already-passed instant
    as a live prediction. Same floor applies to timetable_delay and
    pinned_eta; this test is the timetable_raw case, which is what was
    actually observed live."""
    now = 1789200000.0
    marts = dict(app.EMPTY_MARTS)
    # Far from the destination (no ARRIVED_KM short-circuit), no stops known
    # (no progress-delay method can rate it), aimed arrival 30 minutes ago.
    row = {'line': '88', 'direction': 'outbound', 'lat': 53.0, 'lon': -3.0,
           'dest_ref': None, 'dest_aimed_arr': (now - 1800) * 1000}
    frag, _m, pred = app.predict(row, marts, now)
    assert frag['eta_source'] == 'timetable_raw'
    assert pred == now and frag['eta_iso'] == app.iso_from_epoch_s(now)


def test_eta_falls_back_to_last_known():
    """A bus with no regression match, no timetable and no schedule this tick
    still shows the ETA it last actually had, rather than going blank."""
    now = 1789200000.0
    marts = dict(app.EMPTY_MARTS)
    row = {'line': '88', 'direction': 'outbound', 'lat': 53.5, 'lon': -2.2,
           'bus_id': 'TEST-LAST-KNOWN', 'dest_aimed_arr': (now + 300) * 1000}

    # First tick: only the bare timetable is available, but that's enough to
    # seed the cache.
    frag, _m, _p = app.predict(row, marts, now)
    assert frag['eta_source'] == 'timetable_raw'
    first_eta = frag['eta_iso']

    # Next tick: the timetable value has gone stale (feed republishing an old
    # schedule) and there's nothing else to go on -- fall back to what was
    # last actually computed for this bus_id.
    stale = dict(row, dest_aimed_arr=None)
    frag, _m, _p = app.predict(stale, marts, now + 60)
    assert frag['eta_source'] == 'last_known'
    assert frag['eta_iso'] == first_eta


def test_marts_missing_is_not_fatal():
    """A path that is a directory (what Docker makes of a bind mount to a file
    that does not exist yet) must not blow up."""
    got = app._load_marts('/')
    assert got['ok'] is False and got['n_models'] == 0 and got['eta'] == {}
    got = app._load_marts('/no/such/marts.duckdb')
    assert got['ok'] is False and got['built_at'] is None


def test_find_last_stop_and_sequence():
    stops = [
        {'atco': 'A', 'name': 'Alpha', 'locality': 'L', 'lat': 53.400, 'lon': -2.200, 'seq': 1},
        {'atco': 'B', 'name': 'Bravo', 'locality': 'L', 'lat': 53.410, 'lon': -2.200, 'seq': 2},
        {'atco': 'C', 'name': 'Char', 'locality': 'L', 'lat': 53.420, 'lon': -2.200, 'seq': 3},
    ]
    pings = [  # newest first, as QuestDB returns them
        {'lat': 53.4150, 'lon': -2.2000, 'timestamp': '2026-09-12T10:05:00.000000Z'},
        {'lat': 53.4100, 'lon': -2.2001, 'timestamp': '2026-09-12T10:00:00.000000Z'},
        {'lat': 53.4000, 'lon': -2.2000, 'timestamp': '2026-09-12T09:55:00.000000Z'},
    ]
    stop, ts = app.find_last_stop(pings, stops)
    # The newest ping is mid-block (>100 m from anything); the next one is at B.
    assert stop['atco'] == 'B' and ts == '2026-09-12T10:00:00.000000Z'

    later = [s for s in stops if s['seq'] > stop['seq']]
    assert min(later, key=lambda s: s['seq'])['atco'] == 'C'

    # Nothing within 100 m anywhere.
    assert app.find_last_stop([{'lat': 0.0, 'lon': 0.0, 'timestamp': 'x'}], stops) == (None, None)
    assert app.find_last_stop([], stops) == (None, None)



def test_schedule_staleness_guard():
    """The feed republishes a parked vehicle's last journey, so an aimed time
    from yesterday must not be read as a 24-hour delay."""
    now = 1789200000.0
    fresh = app.schedule_epoch_s((now + 600) * 1000, now,
                                 app.MAX_SCHEDULE_AGE_S, app.MAX_SCHEDULE_AHEAD_S)
    assert fresh == now + 600
    # Just inside and just outside the staleness rail.
    assert app.schedule_epoch_s((now - app.MAX_SCHEDULE_AGE_S + 60) * 1000, now,
                                app.MAX_SCHEDULE_AGE_S, app.MAX_SCHEDULE_AHEAD_S) is not None
    assert app.schedule_epoch_s((now - app.MAX_SCHEDULE_AGE_S - 60) * 1000, now,
                                app.MAX_SCHEDULE_AGE_S, app.MAX_SCHEDULE_AHEAD_S) is None
    # Yesterday's schedule -- the case that dominated the live late count.
    assert app.schedule_epoch_s((now - 86400) * 1000, now,
                                app.MAX_SCHEDULE_AGE_S, app.MAX_SCHEDULE_AHEAD_S) is None
    # Absurdly far ahead, and junk.
    assert app.schedule_epoch_s((now + 86400) * 1000, now,
                                app.MAX_SCHEDULE_AGE_S, app.MAX_SCHEDULE_AHEAD_S) is None
    assert app.schedule_epoch_s(None, now, 1, 1) is None
    assert app.schedule_epoch_s('nonsense', now, 1, 1) is None


def _route_stops():
    """One route of three stops, the shape gtfs.route_for hands progress_delay."""
    a = {'atco': 'A', 'name': 'Alpha', 'locality': 'Ashton', 'lat': 53.500,
         'lon': -2.200, 'seq': 1, 'secs_from_origin': 300.0}
    m = {'atco': 'M', 'name': 'Mid', 'locality': 'Ashton', 'lat': 53.505,
         'lon': -2.200, 'seq': 2, 'secs_from_origin': 450.0}
    b = {'atco': 'B', 'name': 'Bravo', 'locality': 'Ashton', 'lat': 53.510,
         'lon': -2.200, 'seq': 3, 'secs_from_origin': 600.0}
    return [a, m, b], a, m, b


def test_nearest_stop():
    stops, a, _m, _b = _route_stops()
    got, km = app.nearest_stop(stops, 53.5001, -2.2001)
    assert got is a and km is not None and km < 0.05
    # Beyond the match radius -> no stop rather than a wrong one.
    assert app.nearest_stop(stops, 53.9, -2.2) == (None, None)
    # No stops, missing coordinates and stops without coordinates are survivable.
    assert app.nearest_stop([], 53.5, -2.2) == (None, None)
    assert app.nearest_stop(stops, None, None) == (None, None)
    assert app.nearest_stop([{'atco': 'X', 'lat': None, 'lon': None}], 53.5, -2.2) == (None, None)


def test_progress_delay():
    """Delay is the observed route shape stretched onto this journey's own
    timetable, so the origin/destination anchors cancel."""
    stops, a, m, b = _route_stops()
    now = 1789200000.0
    # Route shape: origin A at 300 s, mid M at 450 s, destination B at 600 s,
    # so the span is 300 s and M sits at fraction 0.5.
    # Timetable: depart now-600, arrive now+600 -> 1200 s scheduled.
    base = {'line': '88', 'direction': 'outbound',
            'origin_ref': 'A', 'dest_ref': 'B',
            'origin_aimed_dep': (now - 600) * 1000,
            'dest_aimed_arr': (now + 600) * 1000}

    # Sitting at the origin: fraction 0, so expected elapsed 0 but 600 s gone.
    row = dict(base)
    delay, stop = app.progress_delay(row, stops, now, 53.5001, -2.2001)
    assert stop['atco'] == 'A' and delay == 600
    assert app.classify_status(delay) == 'late'

    # Halfway along at the halfway point of the timetable: bang on time.
    delay, stop = app.progress_delay(row, stops, now, 53.5051, -2.2001)
    assert stop['atco'] == 'M' and delay == 0
    assert app.classify_status(delay) == 'on_time'

    # At the destination the journey is over: no honest reading is possible, so
    # None rather than a delay that keeps growing while the bus sits there.
    delay, stop = app.progress_delay(row, stops, now, 53.5101, -2.2001)
    assert stop['atco'] == 'B' and delay is None
    assert app.classify_status(delay) == 'unknown'

    # The anchor cancels: shifting every stop's secs_from_origin by +1000 must
    # not change the answer, since only the fraction between them is used.
    for st in (a, m, b):
        st['secs_from_origin'] += 1000
    shifted, _stop = app.progress_delay(row, stops, now, 53.5051, -2.2001)
    assert shifted == 0
    for st in (a, m, b):
        st['secs_from_origin'] -= 1000

    # Guards, each returning nothing rather than a wrong number.
    row = dict(base, origin_aimed_dep=(now + 600) * 1000)   # not departed yet
    assert app.progress_delay(row, stops, now, 53.5001, -2.2001)[0] is None
    row = dict(base, origin_aimed_dep=(now - 86400) * 1000)  # yesterday's journey
    assert app.progress_delay(row, stops, now, 53.5001, -2.2001)[0] is None
    row = dict(base, dest_aimed_arr=None)                    # no arrival time
    assert app.progress_delay(row, stops, now, 53.5001, -2.2001)[0] is None
    row = dict(base, origin_ref='NOSUCH')                    # origin not on the line
    assert app.progress_delay(row, stops, now, 53.5001, -2.2001)[0] is None
    row = dict(base, dest_ref='A')                           # zero-length span
    assert app.progress_delay(row, stops, now, 53.5001, -2.2001)[0] is None
    # Nowhere near a stop -> no reading, so predict() falls back to the model.
    assert app.progress_delay(dict(base), stops, now, 53.9, -2.9)[0] is None


def test_arrived_vehicles_stop_accruing_delay():
    """A bus that reached its destination and parked must not keep getting
    later. We cannot say WHEN it arrived from one snapshot, so we say nothing.

    Measured live: 192 of 2434 rated vehicles, e.g. a line 411 working
    scheduled 09:45-10:30 reading 35 minutes late while stood on the stand."""
    now = 1789200000.0
    marts = dict(app.EMPTY_MARTS)
    _inject_stops({
        'O': {'atco': 'O', 'name': 'Origin', 'locality': 'X', 'lat': 53.40,
              'lon': -2.20, 'seq': 1, 'secs_from_origin': 0.0},
        'D': {'atco': 'D', 'name': 'Dest', 'locality': 'Y', 'lat': 53.60,
              'lon': -2.20, 'seq': 9, 'secs_from_origin': 1200.0},
    })
    # Scheduled 09:45-10:30-ish: departed 45 min ago, due 10 min ago.
    base = {'origin_ref': 'O', 'dest_ref': 'D',
            'origin_aimed_dep': (now - 2700) * 1000,
            'dest_aimed_arr': (now - 600) * 1000}

    # Parked exactly on the destination stop.
    assert app.geometric_progress_delay(dict(base, lat=53.60, lon=-2.20), marts, now) is None
    # ...and within ARRIVED_KM of it. 0.002 degrees of latitude is ~222 m.
    near = dict(base, lat=53.598, lon=-2.20)
    assert app.haversine_km(53.598, -2.20, 53.60, -2.20) < app.ARRIVED_KM
    assert app.geometric_progress_delay(near, marts, now) is None

    # Still genuinely running 1.1 km short of the terminus: rated, not refused.
    running = dict(base, lat=53.59, lon=-2.20)
    assert app.haversine_km(53.59, -2.20, 53.60, -2.20) > app.ARRIVED_KM
    # 95% of the way through a 35 minute timetable with 45 minutes gone.
    delay = app.geometric_progress_delay(running, marts, now)
    assert delay is not None and 650 < delay < 760, delay

    # The fraction rail catches the same thing proportionally, which is what
    # protects short routes where 250 m is most of the journey.
    assert app._delay_from_fraction(app.ARRIVED_FRACTION, now - 600, 1200, now) is None
    assert app._delay_from_fraction(app.ARRIVED_FRACTION - 0.01, now - 600, 1200, now) is not None

    # predict() must refuse regardless of WHICH method would have answered. The
    # stop-sequence method measures progress in median seconds, so it can sit
    # below ARRIVED_FRACTION while the bus is physically parked at the terminus
    # -- 10 live vehicles were being rated that way.
    stops, a, _mid, b = _route_stops()
    gm = dict(app.EMPTY_MARTS)
    _inject_stops({'A': a, 'B': b})
    real_route = gtfs.line_route
    gtfs.line_route = lambda *args: {'stops': stops, 'operator': 'OP',
                                      'direction': 'outbound', 'source': 'exact'}
    parked = {'line': '88', 'direction': 'outbound', 'lat': 53.5100, 'lon': -2.2000,
              'origin_ref': 'A', 'dest_ref': 'B',
              'origin_aimed_dep': (now - 2700) * 1000,
              'dest_aimed_arr': (now - 600) * 1000}
    frag, _model, pred = app.predict(parked, gm, now)
    assert frag['remaining_km'] is not None and frag['remaining_km'] <= app.ARRIVED_KM
    assert frag['delay_s'] is None and frag['delay_source'] is None
    assert frag['status'] == 'unknown'
    # 2026-09-25: an arrived bus must get 'now', not a regression tail or a
    # stale aimed time -- caught live on TfL buses reading 20+ minutes still
    # to run while under 100 m from their destination.
    assert frag['eta_source'] == 'arrived' and pred == now
    assert frag['eta_iso'] == app.iso_from_epoch_s(now)
    # The same bus a kilometre short of the terminus, on a timetable it can
    # plausibly still be running to, is rated as normal.
    running_bus = dict(parked, lat=53.5010,
                       origin_aimed_dep=(now - 600) * 1000,
                       dest_aimed_arr=(now + 600) * 1000)
    frag, _model, _pred = app.predict(running_bus, gm, now)
    gtfs.line_route = real_route
    assert frag['delay_s'] is not None and frag['delay_source'] is not None


def test_implausible_delay_is_refused():
    """Past a fraction of its own scheduled duration, a "very late" bus and a
    vehicle the feed has left logged onto a finished journey look identical from
    one snapshot, so we refuse rather than publish a confident wrong number.

    Traced live: line 391 / WX75_OBR read 104 minutes late on a 92 minute
    working; its QuestDB track shows it finished that working and is part-way
    through a later one, with the old journey's aimed times still attached."""
    now = 1789200000.0
    def limit(sched):
        return max(app.STALE_JOURNEY_FLOOR_S, app.STALE_JOURNEY_FRACTION * sched)
    # fraction 0 means the reported delay is exactly the time since departure.
    def at_origin(delay, sched):
        return app._delay_from_fraction(0.0, now - delay, sched, now)

    # A long working: the fraction binds, the floor does not.
    sched = 5520.0                       # 92 minutes, as on the live example
    assert limit(sched) == app.STALE_JOURNEY_FRACTION * sched
    assert at_origin(6263, sched) is None          # the 104-minute reading
    assert at_origin(4417, sched) is None          # the 74-minute one
    assert at_origin(int(limit(sched)), sched) == int(limit(sched))      # boundary kept
    assert at_origin(int(limit(sched)) + 1, sched) is None               # one past it

    # A short working: the floor binds, so a genuinely late little route is not
    # held to an implausibly tight bound.
    sched = 900.0                        # 15 minutes
    assert limit(sched) == app.STALE_JOURNEY_FLOOR_S
    assert at_origin(880, sched) == 880             # 14.7 min late on 15: kept
    assert at_origin(901, sched) is None
    # The old rule was "delay > scheduled duration", which let all of these
    # through -- a bus part-way into its next trip always looks like it made
    # some progress, so it never triggered.
    assert 6263 < 92 * 60 * 2 and at_origin(6263, 5520.0) is None

    # Normal running buses are untouched by either rail.
    assert app._delay_from_fraction(0.5, now - 600, 1200, now) == 0
    assert app._delay_from_fraction(0.25, now - 600, 1200, now) == 300

    # ...and the same end to end through the geometric method.
    marts = dict(app.EMPTY_MARTS)
    _inject_stops({
        'O': {'atco': 'O', 'name': 'Origin', 'locality': 'X', 'lat': 53.40,
              'lon': -2.20, 'seq': 1, 'secs_from_origin': 0.0},
        'D': {'atco': 'D', 'name': 'Dest', 'locality': 'Y', 'lat': 53.60,
              'lon': -2.20, 'seq': 9, 'secs_from_origin': 1200.0},
    })
    stale = {'origin_ref': 'O', 'dest_ref': 'D', 'lat': 53.40, 'lon': -2.20,
             'origin_aimed_dep': (now - 6263) * 1000,
             'dest_aimed_arr': (now - 6263 + 5520) * 1000}
    assert app.geometric_progress_delay(stale, marts, now) is None
    ok = dict(stale, origin_aimed_dep=(now - 900) * 1000,
              dest_aimed_arr=(now + 1680) * 1000)
    delay = app.geometric_progress_delay(ok, marts, now)
    assert delay == 900 and app.classify_status(delay) == 'late'


def test_detour_factor_applied():
    """predict() must hand the model along-route km, not the straight line."""
    marts = dict(app.EMPTY_MARTS)
    marts['eta'] = {('*', '*', '*', '*', '*'): {'line': '*', 'direction': '*',
                                           'day_type': '*', 'hour_band': '*',
                                      'slope_s_per_km': 100.0, 'intercept_s': 0.0,
                                      'r2': 0.5, 'n_obs': 1000, 'source': 'global'}}
    _inject_stops({'D': {'atco': 'D', 'name': 'Dest', 'locality': 'X',
                                   'lat': 53.6, 'lon': -2.2, 'seq': 9,
                                   'secs_from_origin': None}})
    now = 1789200000.0
    row = {'line': '88', 'direction': 'outbound', 'lat': 53.5, 'lon': -2.2,
           'dest_ref': 'D', 'dest_aimed_arr': (now + 3600) * 1000}
    straight = app.haversine_km(53.5, -2.2, 53.6, -2.2)
    frag, _m, _p = app.predict(row, marts, now)
    assert abs(frag['remaining_km'] - straight * app.ROUTE_DETOUR_FACTOR) < 0.01
    assert frag['remaining_km'] > straight   # scaled up, never down
    # No stop match and no origin_ref, so no schedule-adherence reading at all:
    # the regression supplies the ETA but never the delay.
    assert frag['delay_source'] is None and frag['delay_s'] is None
    assert frag['eta_iso'] is not None


def test_position_is_live():
    """Freshness must be judged on RecordedAtTime: a replayed dead record is
    re-ingested every 30 s and so always looks newly arrived."""
    now = 1789200000.0
    assert app.position_is_live({'recorded_at': (now - 30) * 1000}, now) is True
    assert app.position_is_live(
        {'recorded_at': (now - app.MAX_POSITION_AGE_S + 30) * 1000}, now) is True
    assert app.position_is_live(
        {'recorded_at': (now - app.MAX_POSITION_AGE_S - 30) * 1000}, now) is False
    assert app.position_is_live({'recorded_at': (now - 86400) * 1000}, now) is False
    # No recorded_at, or junk: fall back to the ingest window rather than drop.
    assert app.position_is_live({}, now) is True
    assert app.position_is_live({'recorded_at': None}, now) is True
    assert app.position_is_live({'recorded_at': 'nope'}, now) is True


def test_geometric_progress_delay():
    """Progress measured as distance covered between the two termini -- the wide
    coverage path, since it needs only the origin and destination coordinates."""
    now = 1789200000.0
    marts = dict(app.EMPTY_MARTS)
    _inject_stops({
        'O': {'atco': 'O', 'name': 'Origin', 'locality': 'X', 'lat': 53.40, 'lon': -2.20,
              'seq': 1, 'secs_from_origin': 0.0},
        'D': {'atco': 'D', 'name': 'Dest', 'locality': 'Y', 'lat': 53.60, 'lon': -2.20,
              'seq': 9, 'secs_from_origin': 1200.0},
    })
    base = {'origin_ref': 'O', 'dest_ref': 'D',
            'origin_aimed_dep': (now - 600) * 1000,
            'dest_aimed_arr': (now + 600) * 1000}   # 1200 s scheduled

    # Halfway in distance, halfway through the scheduled time: on time.
    row = dict(base, lat=53.50, lon=-2.20)
    assert app.geometric_progress_delay(row, marts, now) == 0

    # Still at the origin after 600 s: 10 minutes late.
    row = dict(base, lat=53.40, lon=-2.20)
    assert app.geometric_progress_delay(row, marts, now) == 600

    # Nearly there and 10 minutes early -- still running, so still rated.
    row = dict(base, lat=53.59, lon=-2.20)
    delay = app.geometric_progress_delay(row, marts, now)
    assert delay is not None and -600 < delay < -400, delay

    # Actually at the destination: the journey is over and the delay would grow
    # for as long as it sits there, so nothing is reported. See
    # test_arrived_vehicles_stop_accruing_delay.
    row = dict(base, lat=53.60, lon=-2.20)
    assert app.geometric_progress_delay(row, marts, now) is None
    row = dict(base, lat=53.60, lon=-2.20,
               origin_aimed_dep=(now - 1200) * 1000, dest_aimed_arr=now * 1000)
    assert app.geometric_progress_delay(row, marts, now) is None

    # Guards.
    assert app.geometric_progress_delay(dict(base, lat=53.5, lon=-2.2,
                                             dest_aimed_arr=None), marts, now) is None
    assert app.geometric_progress_delay(dict(base, lat=53.5, lon=-2.2,
                                             origin_ref='NOPE'), marts, now) is None
    assert app.geometric_progress_delay(dict(base, lat=None, lon=None), marts, now) is None
    # Circular route: origin and destination are the same stop, so the fraction
    # would sit at 0.5 all the way round and the bus would read ever later.
    circ = dict(base, lat=53.40, lon=-2.20, dest_ref='O')
    assert app.geometric_progress_delay(circ, marts, now) is None
    # ...and the same when it is a loop back to a *nearby* stop rather than the
    # identical one, which is how most city-centre circulars are published, and
    # even when the bus is far from both termini so the old total-distance
    # guard would have let it through.
    gtfs._stops['D2'] = {'atco': 'D2', 'name': 'Near Origin', 'locality': 'X',
                                   'lat': 53.4045, 'lon': -2.20, 'seq': 9,
                                   'secs_from_origin': 1200.0}
    assert app.haversine_km(53.40, -2.20, 53.4045, -2.20) < app.MIN_TERMINUS_SEPARATION_KM
    loop = dict(base, lat=53.50, lon=-2.20, dest_ref='D2')   # 11 km from both
    assert app.geometric_progress_delay(loop, marts, now) is None
    # Stale timetable.
    assert app.geometric_progress_delay(
        dict(base, lat=53.5, lon=-2.2, origin_aimed_dep=(now - 86400) * 1000,
             dest_aimed_arr=(now - 86000) * 1000), marts, now) is None


def test_delay_never_comes_from_the_regression():
    """The ETA regression is ~7 minutes biased late at the destination, so it
    must supply eta_iso and never delay_s/status."""
    now = 1789200000.0
    marts = dict(app.EMPTY_MARTS)
    marts['eta'] = {('*', '*', '*', '*', '*'): {'line': '*', 'direction': '*',
                                           'day_type': '*', 'hour_band': '*',
                                      'slope_s_per_km': 180.0, 'intercept_s': 750.0,
                                      'r2': 0.7, 'n_obs': 5000, 'source': 'global'}}
    _inject_stops({'D': {'atco': 'D', 'name': 'Dest', 'locality': 'Y',
                                   'lat': 53.60, 'lon': -2.20, 'seq': 9,
                                   'secs_from_origin': None}})
    # Destination known, but no origin_ref -> no adherence reading is possible.
    row = {'line': '88', 'direction': 'outbound', 'lat': 53.50, 'lon': -2.20,
           'dest_ref': 'D', 'dest_aimed_arr': (now + 600) * 1000,
           'origin_aimed_dep': (now - 600) * 1000}
    frag, model, predicted = app.predict(row, marts, now)
    assert model is not None and frag['eta_iso'] is not None and predicted > now
    assert frag['delay_s'] is None
    assert frag['delay_source'] is None
    assert frag['status'] == 'unknown'


def test_next_stop_hop_guard():
    """MIN_STOP_HOP_S exists because adjacent stops routinely share a median
    time-from-origin, which would date the next arrival to the moment the bus
    left the previous stop."""
    assert app.MIN_STOP_HOP_S > 0
    for a, b in ((300.0, 300.0), (300.0, 320.0), (300.0, 250.0)):
        hop = b - a
        assert hop < app.MIN_STOP_HOP_S      # all rejected as unusable
    assert (600.0 - 300.0) >= app.MIN_STOP_HOP_S   # a real hop survives


def test_marts_state_distinguishes_locked_from_missing():
    """A rebuild in progress and a file that is not there must not look alike to
    anyone reading /api/model-info, and a failed refresh must not blank out an
    API that already has good marts loaded."""
    import os
    import tempfile

    # No file, and the directory Docker creates when you bind-mount a file that
    # does not exist yet: both 'missing' -- but only once a driver is present
    # to even ask; without one, 'no_driver' wins regardless of the path.
    expect_missing = app.MARTS_MISSING if app.duckdb is not None else app.MARTS_NO_DRIVER
    assert app._load_marts('/no/such/marts.duckdb')['state'] == expect_missing
    assert app._load_marts('/')['state'] == expect_missing

    if app.duckdb is not None:
        # Something that is not a DuckDB database at all: 'unreadable', which is
        # a real problem, not a transient one.
        fd, junk = tempfile.mkstemp(suffix='.duckdb')
        try:
            os.write(fd, b'this is not a duckdb file')
            os.close(fd)
            got = app._load_marts(junk)
            assert got['state'] == app.MARTS_UNREADABLE, got['state']
            assert got['ok'] is False and got['error']
        finally:
            os.unlink(junk)

    # Every state carries its own note, and they are not interchangeable.
    notes = {k: v for k, v in app.MARTS_NOTES.items()}
    assert notes[app.MARTS_LOCKED] != notes[app.MARTS_MISSING]
    assert 'LOCKED' in notes[app.MARTS_LOCKED]
    assert len(set(notes.values())) == len(notes)

    # A failed refresh keeps the last good marts rather than dropping every bus
    # to 'unknown' for the length of a rebuild.
    saved = dict(app._marts_state)
    original_loader = app._load_marts
    try:
        good = dict(app.EMPTY_MARTS, ok=True, state=app.MARTS_OK, n_models=7,
                    built_at='2026-09-12T10:00:00Z')
        queued = [good]
        app._load_marts = lambda path: queued.pop(0)
        app._marts_state.update({'data': None, 'mtime': None, 'checked': 0.0})

        m = app.get_marts()
        assert m['ok'] and m['n_models'] == 7 and m['state'] == app.MARTS_OK
        assert m.get('reload_state') is None

        # Force a re-check whose load fails with a lock.
        queued.append(dict(app.EMPTY_MARTS, state=app.MARTS_LOCKED,
                           error='Conflicting lock is held'))
        app._marts_state['checked'] = 0.0
        app._marts_state['mtime'] = 'force-a-reload'
        m = app.get_marts()
        assert m['ok'] is True and m['n_models'] == 7, 'last good marts were dropped'
        assert m['reload_state'] == app.MARTS_LOCKED
        assert 'lock' in m['reload_error'].lower()
        # The failed load must not be cached as if it had worked, or the marts
        # would never be picked up again after the writer lets go.
        assert app._marts_state['mtime'] is None
    finally:
        app._load_marts = original_loader
        app._marts_state.clear()
        app._marts_state.update(saved)


def test_load_marts_tolerates_both_shapes():
    """The dbt marts are rebuilt independently, so for a while wraith_bus_ingestor.duckdb
    still has the pre-day_type, pre-operator columns. Both the oldest shape and
    the current one must load; a shape missing a column just files everything
    under that column's '*'."""
    if app.duckdb is None:                      # pragma: no cover
        print('   (skipped: no duckdb driver)')
        return
    import shutil
    import tempfile

    def build(path, with_day):
        con = app.duckdb.connect(path)
        if with_day:
            # Current shape: day_type AND operator both present.
            con.execute('CREATE TABLE eta_models(operator VARCHAR, line VARCHAR, '
                        'direction VARCHAR, day_type VARCHAR, hour_band VARCHAR, '
                        'slope_s_per_km DOUBLE, intercept_s DOUBLE, r2 DOUBLE, n_obs BIGINT)')
            con.execute("INSERT INTO eta_models VALUES "
                        "('BEVC','88','outbound','weekday','am_peak',140,60,0.8,250),"
                        "('ANEA','*','*','weekday','am_peak',150,90,0.7,400),"
                        "('ANEA','*','*','sat','*',165,85,0.6,350),"
                        "('ANEA','*','*','*','*',160,80,0.6,300),"
                        "('*','*','*','*','*',170,70,0.5,9000)")
        else:
            # Oldest shape: neither day_type nor operator.
            con.execute('CREATE TABLE eta_models(line VARCHAR, direction VARCHAR, '
                        'hour_band VARCHAR, slope_s_per_km DOUBLE, intercept_s DOUBLE, '
                        'r2 DOUBLE, n_obs BIGINT)')
            con.execute("INSERT INTO eta_models VALUES "
                        "('88','outbound','am_peak',150,90,0.7,400),"
                        "('*','*','*',170,70,0.5,9000)")
        con.close()

    tmp = tempfile.mkdtemp()
    try:
        # --- current shape (day_type + operator) --------------------------
        new_path = tmp + '/new.duckdb'
        build(new_path, with_day=True)
        marts = app._load_marts(new_path)
        assert marts['ok'] and marts['n_models'] == 5
        assert marts['day_types'] == ['*', 'sat', 'weekday'], marts['day_types']
        # This operator's own fit wins over the Operator-wide rows.
        m = app.pick_model(marts['eta'], 'BEVC', '88', 'outbound', 'weekday', 'am_peak')
        assert m['source'] == 'operator+line+direction+day+hour_band' and m['n_obs'] == 250
        # A Line with no own model falls back within its Operator, never across.
        m = app.pick_model(marts['eta'], 'ANEA', '88', 'outbound', 'weekday', 'am_peak')
        assert m['source'] == 'operator+day+hour_band' and m['n_obs'] == 400
        m = app.pick_model(marts['eta'], 'ANEA', '88', 'outbound', 'sun', 'am_peak')
        assert m['source'] == 'operator' and m['n_obs'] == 300
        m = app.pick_model(marts['eta'], None, '88', 'outbound', 'sat', 'am_peak')
        assert m['source'] == 'global' and m['n_obs'] == 9000

        # --- oldest shape (neither day_type nor operator) -----------------
        old_path = tmp + '/old.duckdb'
        build(old_path, with_day=False)
        marts = app._load_marts(old_path)
        # Loads rather than throwing and disabling predictions.
        assert marts['ok'] and marts['n_models'] == 2
        assert marts['day_types'] == ['*'], marts['day_types']
        # Every key is filed under '*' for both columns, so the day and
        # operator rungs miss and the chain resolves to the global row --
        # on every day of the week, for any operator.
        for day in ('weekday', 'sat', 'sun'):
            m = app.pick_model(marts['eta'], 'BEVC', '88', 'outbound', day, 'am_peak')
            assert m is not None and m['source'] == 'global', (day, m)
        # A marts file with no stop tables at all (they left with ADR-0008) loads.
        assert marts['ok']
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_route_endpoint_validates_input():
    client = app.app.test_client()
    for bad in ("88; DROP TABLE bus_positions", "a" * 40, "line/with/slash"):
        r = client.get('/route', query_string={'line': bad})
        assert r.status_code == 400, bad
    # DIRECTION_RE is a character/length whitelist, not an enum -- it exists to
    # keep injection-shaped input out, the same discipline as bus_id elsewhere.
    # A real word like 'sideways' is syntactically fine and must NOT 400; only
    # something outside [A-Za-z_]{1,16} should.
    r = client.get('/route', query_string={
        'line': '88', 'operator': 'BEVC', 'direction': 'sideways'})
    assert r.status_code == 200
    r = client.get('/route', query_string={
        'line': '88', 'operator': 'BEVC', 'direction': 'north-west-ish!'})
    assert r.status_code == 400
    # day_type IS a closed enum (app.DAY_TYPES), unlike direction, because
    # the marts only ever emit these four literal values.
    r = client.get('/route', query_string={'line': '88', 'operator': 'BEVC', 'day_type': 'friday'})
    assert r.status_code == 400
    # operator is required: a Line number is only meaningful within one Operator.
    for q in ({'line': '88'}, {'line': '88', 'operator': ''}):
        r = client.get('/route', query_string=q)
        assert r.status_code == 400 and r.get_json() == {'error': 'operator is required'}, q
    # operator is a character/length whitelist too, same discipline.
    r = client.get('/route', query_string={'line': '88', 'operator': 'BEVC'})
    assert r.status_code == 200
    r = client.get('/route', query_string={'line': '88', 'operator': "BEVC'; DROP"})
    assert r.status_code == 400


def test_route_endpoint_no_data_degrades_quietly():
    client = app.app.test_client()
    r = client.get('/route', query_string={'line': 'NOSUCHLINE', 'operator': 'BEVC'})
    assert r.status_code == 200
    body = r.get_json()
    assert body['features'] == []
    assert 'no stop sequence known' in body['properties']['note']


def test_route_truncation_and_merged_route_detection():
    """Both are measured directly against the module constants, so the test
    keeps holding even if the thresholds are retuned later."""
    # A long, straight, well-behaved route: N stops 1 km apart. Must NOT be
    # flagged as merged even though it is long enough to be truncated.
    n = app.MAX_ROUTE_STOPS + 20
    good = [{'atco': f'S{i}', 'name': f'Stop {i}', 'locality': 'X',
             'lat': 53.0 + i * 0.009, 'lon': -2.2, 'seq': i,
             'secs_from_origin': float(i * 60)} for i in range(n)]
    routes = {'LONG': good}
    real_route = gtfs.line_route
    gtfs.line_route = lambda op, line, direction=None: (
        {'stops': routes[line], 'operator': 'OP', 'direction': 'outbound', 'source': 'exact'}
        if line in routes else None)
    stops, _op, _d, _day, _s = app.route_stops_for_line('OP', 'LONG', 'outbound')
    assert len(stops) == n   # resolver itself does not truncate

    usable = stops[:app.MAX_ROUTE_STOPS]
    assert len(usable) == app.MAX_ROUTE_STOPS
    gaps = [app.haversine_km(a['lat'], a['lon'], b['lat'], b['lon'])
            for a, b in zip(usable, usable[1:])]
    assert max(gaps) < app.MERGED_ROUTE_HOP_KM

    # Now splice in one implausible jump -- the merged-route signature.
    bad = list(good[:5])
    bad.append({'atco': 'FAR', 'name': 'Another Town Entirely', 'locality': 'Y',
                'lat': 54.5, 'lon': -3.5, 'seq': 5, 'secs_from_origin': 300.0})
    routes['MERGED'] = bad
    try:
        stops2, _op, _d, _day, _s = app.route_stops_for_line('OP', 'MERGED', 'outbound')
        assert app.route_stops_for_line('OP', 'NOPE', None)[4] == 'no_data'
    finally:
        gtfs.line_route = real_route
    flagged = any(
        app.haversine_km(a['lat'], a['lon'], b['lat'], b['lon']) > app.MERGED_ROUTE_HOP_KM
        for a, b in zip(stops2, stops2[1:]))
    assert flagged


def test_road_snapped_geometry_falls_back_on_osrm_failure():
    """OSRM unreachable, timing out, or refusing the request must come back
    as None -- never raise -- so the /route caller can fall back to the
    straight stop-to-stop line instead of breaking the map."""
    real_urlopen = app.urllib.request.urlopen
    stops = [{'lat': 53.40, 'lon': -2.20}, {'lat': 53.45, 'lon': -2.25}]
    try:
        def boom(*a, **k):
            raise OSError('connection refused')
        app.urllib.request.urlopen = boom
        assert app.road_snapped_geometry(stops) is None

        class NoRouteResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({'code': 'NoRoute', 'routes': []}).encode()
        app.urllib.request.urlopen = lambda *a, **k: NoRouteResp()
        assert app.road_snapped_geometry(stops) is None
    finally:
        app.urllib.request.urlopen = real_urlopen


def test_road_snapped_geometry_parses_osrm_response():
    real_urlopen = app.urllib.request.urlopen
    fake_coords = [[-2.20, 53.40], [-2.22, 53.42], [-2.25, 53.45]]
    body = json.dumps({'code': 'Ok',
                        'routes': [{'geometry': {'coordinates': fake_coords}}]}).encode()

    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return body
    try:
        app.urllib.request.urlopen = lambda *a, **k: FakeResp()
        result = app.road_snapped_geometry(
            [{'lat': 53.40, 'lon': -2.20}, {'lat': 53.45, 'lon': -2.25}])
        assert result == fake_coords
    finally:
        app.urllib.request.urlopen = real_urlopen


def test_metrics_summary_degrades_quietly_without_questdb():
    # QUESTDB_URL is unset in this test environment, same as CI -- every
    # qdb_exec call fails, and this endpoint's whole point is that one
    # failing query doesn't blank the others: still 200, each key present,
    # each value null.
    client = app.app.test_client()
    r = client.get('/metrics/summary')
    assert r.status_code == 200
    body = r.get_json()
    assert set(body) == {
        'feed_age_s', 'buses_tracked_5m', 'positions_1h',
        'hours_since_build', 'dq_issues_last_build',
    }
    assert all(v is None for v in body.values())


def test_metrics_punctuality_degrades_to_503_without_questdb():
    client = app.app.test_client()
    r = client.get('/metrics/punctuality')
    assert r.status_code == 503


def test_metrics_punctuality_parses_real_response_shape():
    """Fakes QuestDB's /exec JSON shape, answering each query with the rows of
    the measurement it reads -- proves qdb_rows()'s columns/dataset-zip
    actually lines fields up right, not just that the failure path returns
    503, and that the system figures come from the system row dbt computed
    over every journey, not from the per-Line rows."""
    real_urlopen = app.urllib.request.urlopen
    measurements = {
        # The real system median (-30) is no average of the Lines' medians:
        # weighting 60 and 30 by 100 and 50 journeys would give 50.
        'system_punctuality_summary':
            {'columns': [{'name': 'pct_on_time'}, {'name': 'median_delay_s'}],
             'dataset': [[92.5, -30.0]]},
        'eta_model_summary':
            {'columns': [{'name': 'avg_r2'}, {'name': 'pct_weak_fit'},
                         {'name': 'avg_speed_kmh'}, {'name': 'n_models'}],
             'dataset': [[0.8, 5.0, 22.0, 100]]},
        # Two Lines share Line number "2"; only the Operator tells them apart.
        'line_punctuality_summary':
            {'columns': [{'name': 'operator'}, {'name': 'line'}, {'name': 'n_journeys'},
                         {'name': 'pct_on_time'}, {'name': 'median_delay_s'},
                         {'name': 'p90_delay_s'}],
             'dataset': [['FBRI', '2', 100, 80.0, 60.0, 200.0],
                         ['SCEY', '2', 50, 90.0, 30.0, 150.0]]},
    }

    def fake_questdb(url, **_):
        query = urllib.parse.unquote(url.split('query=', 1)[1])
        measurement = query.split(' from ', 1)[1].split()[0]
        return FakeResp(measurements[measurement])

    class FakeResp:
        def __init__(self, payload):
            self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(self.payload).encode()

    try:
        app.urllib.request.urlopen = fake_questdb
        client = app.app.test_client()
        r = client.get('/metrics/punctuality')
        assert r.status_code == 200
        body = r.get_json()
        assert body['system'] == {'pct_on_time': 92.5, 'median_delay_s': -30.0}
        assert body['model_fit']['n_models'] == 100
        assert body['worst_lines'] == [
            {'operator': 'FBRI', 'line': '2', 'n_journeys': 100, 'pct_on_time': 80.0,
             'median_delay_s': 60.0, 'p90_delay_s': 200.0},
            {'operator': 'SCEY', 'line': '2', 'n_journeys': 50, 'pct_on_time': 90.0,
             'median_delay_s': 30.0, 'p90_delay_s': 150.0},
        ]
    finally:
        app.urllib.request.urlopen = real_urlopen


def test_search_matches_line_number_directly():
    """A rider searching "x93" has no locality in mind -- the locality loop
    in search() never fires for that query, so this proves the direct
    line-code match reaches it independently."""
    real_live_buses = app.live_buses
    try:
        app.live_buses = lambda bus_id=None: [
            {'bus_id': 'B1', 'line': 'X93', 'operator': 'FBRI'},
            {'bus_id': 'B2', 'line': 'X93', 'operator': 'FBRI'},
            {'bus_id': 'B3', 'line': '12', 'operator': 'FBRI'},
        ]
        client = app.app.test_client()
        r = client.get('/search', query_string={'q': 'x93'})
        assert r.status_code == 200
        body = r.get_json()
        assert body['matches'] == []
        assert body['line_refs'] == [{'operator': 'FBRI', 'line': 'X93'}]
        assert body['bus_ids'] == ['B1', 'B2']
    finally:
        app.live_buses = real_live_buses


def test_search_names_each_line_by_operator():
    """Line "2" run by two Operators is two Lines: line_refs names each by
    Operator + number. Rows with no Operator are skipped. The bare-number
    `lines` field is gone (#141), since it merged Lines across Operators."""
    real_live_buses = app.live_buses
    try:
        app.live_buses = lambda bus_id=None: [
            {'bus_id': 'B1', 'line': '2', 'operator': 'TFLO'},
            {'bus_id': 'B2', 'line': '2', 'operator': 'ANEA'},
            {'bus_id': 'B3', 'line': '2', 'operator': 'ANEA'},
            {'bus_id': 'B4', 'line': '2', 'operator': None},
            {'bus_id': 'B5', 'line': '25', 'operator': 'BEVC'},
            {'bus_id': 'B6', 'line': '9', 'operator': 'BEVC'},
        ]
        client = app.app.test_client()
        body = client.get('/search', query_string={'q': '2'}).get_json()
        assert body['matches'] == []          # one character: the empty shortcut
        assert body['line_refs'] == []
        assert 'lines' not in body
        body = client.get('/search', query_string={'q': '25'}).get_json()
        assert body['line_refs'] == [{'operator': 'BEVC', 'line': '25'}]
        # Searches need two characters, so the shared number is "22".
        app.live_buses = lambda bus_id=None: [
            {'bus_id': 'B1', 'line': '22', 'operator': 'TFLO'},
            {'bus_id': 'B2', 'line': '22', 'operator': 'ANEA'},
            {'bus_id': 'B3', 'line': '22', 'operator': 'ANEA'},
            {'bus_id': 'B4', 'line': '22', 'operator': None},
            {'bus_id': 'B5', 'line': '9', 'operator': 'BEVC'},
        ]
        body = client.get('/search', query_string={'q': '22'}).get_json()
        assert 'lines' not in body
        assert body['line_refs'] == [{'operator': 'ANEA', 'line': '22'},
                                     {'operator': 'TFLO', 'line': '22'}]
    finally:
        app.live_buses = real_live_buses


def test_last_eta_is_per_vehicle_not_per_bus_id():
    """Operators mint their own vehicle refs, so two unrelated buses can share a
    bus_id. One bus's last-known ETA must never be served to the other."""
    now = 1789200000.0
    marts = dict(app.EMPTY_MARTS)
    swwd = {'line': '37', 'direction': 'outbound', 'lat': 51.0, 'lon': -1.6,
            'bus_id': 'TEST-SHARED-154', 'operator': 'SWWD', 'dest_aimed_arr': (now + 300) * 1000}
    app.predict(swwd, marts, now)          # seeds SWWD's own cache entry

    tfcn = {'line': '11', 'direction': 'inbound', 'lat': 50.3, 'lon': -4.1,
            'bus_id': 'TEST-SHARED-154', 'operator': 'TFCN'}
    frag, _m, _p = app.predict(tfcn, marts, now + 60)
    assert frag['eta_iso'] is None         # nothing of TFCN's own to fall back on

    frag, _m, _p = app.predict(dict(swwd, dest_aimed_arr=None), marts, now + 60)
    assert frag['eta_source'] == 'last_known'   # SWWD still gets its own


def test_live_buses_keys_on_operator_and_bus_id():
    """A vehicle is (bus_id, operator). Partitioning the live tail by bus_id
    alone merged namesakes and hid ~3% of the fleet."""
    real_rows, real_cols = app.qdb_rows, app.available_columns
    seen = []
    try:
        app.qdb_rows = lambda sql: seen.append(sql) or []
        app.available_columns = lambda: {
            "bus_id",
            "line",
            "lat",
            "lon",
            "bearing",
            "timestamp",
            "operator",
        }
        app.live_buses()
        assert seen[-1].endswith('PARTITION BY bus_id, operator')
        app.live_buses('154', 'SWWD')
        assert "bus_id = '154'" in seen[-1] and "operator = 'SWWD'" in seen[-1]
        # A table that has not grown an operator column yet can only key on bus_id.
        app.available_columns = lambda: {'bus_id', 'line', 'lat', 'lon', 'bearing', 'timestamp'}
        app.live_buses()
        assert seen[-1].endswith('PARTITION BY bus_id')
    finally:
        app.qdb_rows, app.available_columns = real_rows, real_cols


def test_bus_detail_disambiguates_namesakes():
    """/bus/<bus_id> keeps working for clients that only know bus_id: with
    namesakes it returns the FRESHEST (deterministic) and lists the others;
    ?operator= selects one; a hostile operator is rejected before any SQL."""
    real = app.live_buses
    calls = []
    rows = [
        {'bus_id': '154', 'operator': 'SWWD', 'line': '37', 'lat': 51.0, 'lon': -1.6,
         'timestamp': '2026-09-20T10:00:00.000000Z'},
        {'bus_id': '154', 'operator': 'TFCN', 'line': '11', 'lat': 50.3, 'lon': -4.1,
         'timestamp': '2026-09-20T10:01:00.000000Z'},
    ]
    try:
        app.live_buses = lambda bus_id=None, operator=None: (
            calls.append((bus_id, operator))
            or [dict(r) for r in rows if operator in (None, r["operator"])]
        )
        client = app.app.test_client()

        r = client.get('/bus/154')
        body = r.get_json()
        assert r.status_code == 200
        assert body['operator'] == 'TFCN'
        assert body['same_bus_id'] == [{'operator': 'SWWD', 'line': '37'}]

        r = client.get('/bus/154', query_string={'operator': 'SWWD'})
        body = r.get_json()
        assert body['operator'] == 'SWWD' and 'same_bus_id' not in body
        assert calls[-1] == ('154', 'SWWD')

        assert (
            client.get("/bus/154", query_string={"operator": "x'; drop table t"}).status_code
            == 400
        )
    finally:
        app.live_buses = real


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for fn in tests:
        fn()
        print(f'ok   {fn.__name__}')
    print(f'\n{len(tests)} tests passed')
