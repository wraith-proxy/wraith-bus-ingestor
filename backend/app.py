"""wraith-bus-ingestor backend: the live bus API.

Serves GeoJSON straight off QuestDB and enriches it with ETA regressions read
out of the dbt marts (a DuckDB file built by a separate job). The marts are
optional by design: if the file is missing, half-written or a table is absent
the API still answers, with status "unknown" and null predictions, rather
than 500ing.

Must never fail a request because the marts, the GTFS database or QuestDB's
optional columns are unavailable (degrade to null predictions instead), and
must never interpolate unvalidated user input into SQL: bus_id, operator and
line are whitelisted by regex first.
"""

import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime

try:  # stdlib, but the zone DATA is a separate package on slim images
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

import schemas
import tiebreak
from flask import Flask, jsonify
from flask_cors import CORS
from flask_smorest import Api, Blueprint

import gtfs

try:  # duckdb is optional at import time so a missing driver degrades, not crashes
    import duckdb
except ImportError:  # pragma: no cover
    duckdb = None

app = Flask(__name__)
CORS(app)


class _ScriptNamePrefix:
    """Make Flask's url_for() emit externally reachable /api/... URLs.

    Tells Flask's own url_for() that every URL it generates is reached externally via /api/...,
    without changing which path Flask matches an INCOMING request against (that's PATH_INFO,
    untouched here -- routes stay registered at bare paths like every other one in this file).

    ghost-site's nginx does `location /api/ { proxy_pass http://api/; }`
    (trailing slash) -- strips /api/ before forwarding, the same bug class as
    the /grafana/ redirect loop already in this repo's history. That's why
    every route here (/buses, /model-info, ...) lives at a bare Flask path:
    nginx has already removed the prefix by the time a request arrives.

    Swagger UI is the one thing that broke from that: flask-smorest builds
    its spec_url via url_for(), which -- with no prefix set -- produced an
    absolute /openapi.json. That is correct for Flask's OWN routing, but the
    BROWSER fetches it directly against the domain root, never through
    nginx's /api/ location at all, and 404s (caught live, 2026-09-25, right
    after deploying the fix for the previous half of this same bug). SCRIPT_NAME
    is exactly the WSGI mechanism for "the app knows its own routes as X, but
    the world reaches it at PREFIX+X" -- so url_for('...openapi_json') now
    correctly comes out as /api/openapi.json, matching what nginx actually
    exposes, while routing itself is unaffected.
    """
    def __init__(self, wsgi_app, prefix):
        self.wsgi_app = wsgi_app
        self.prefix = prefix

    def __call__(self, environ, start_response):
        environ['SCRIPT_NAME'] = self.prefix
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _ScriptNamePrefix(app.wsgi_app, '/api')

# OpenAPI/Swagger, generated from the route decorators below rather than
# hand-maintained -- see docs/api.md's own note on why a hand-written spec
# was rejected for this repo (7 routes, but they were judged likely to
# churn enough that "always matches the real routes" was worth the
# refactor). Swagger UI at /docs (Flask-side; see _ScriptNamePrefix above
# for why the public URL .../api/docs still resolves correctly both ways).
app.config['API_TITLE'] = 'wraith-bus-ingestor API'
app.config['API_VERSION'] = 'v1'
app.config['OPENAPI_VERSION'] = '3.0.2'
app.config['OPENAPI_URL_PREFIX'] = ''
app.config['OPENAPI_SWAGGER_UI_PATH'] = '/docs'
app.config['OPENAPI_SWAGGER_UI_URL'] = 'https://cdn.jsdelivr.net/npm/swagger-ui-dist/'
api = Api(app)
# schemas.ApiErrorSchema, not ErrorSchema: flask-smorest already registers its
# OWN built-in schema named 'Error' (for its default 422 validation-failure
# response) -- naming ours the same collided with it (DuplicateComponentNameError
# outright when pre-registered by hand, or a silently renamed 'Error1' in the
# spec otherwise). Named ours something that can't collide instead of fighting
# the framework's own registration.

buses_blp = Blueprint('buses', __name__, url_prefix='',
                       description='Live vehicle positions, detail, and route geometry.')
search_blp = Blueprint('search', __name__, url_prefix='',
                        description='Locality/line search for the map search box.')
system_blp = Blueprint('system', __name__, url_prefix='',
                        description='Marts health and dashboard metrics.')

QUESTDB_URL = os.getenv('QUESTDB_URL', '')
QUESTDB_TIMEOUT = 8          # seconds; keeps any request under the ~10s budget
MARTS_PATH = os.getenv('MARTS_PATH', '/models/wraith_bus_ingestor.duckdb')
MARTS_TTL = 60               # only stat the marts file once a minute

# --------------------------------------------------------------------------
# RAG thresholds — single source of truth for the API and the map colours.
#
# UK PTI (Public Transport Information) punctuality convention: a bus counts as
# on time from 1 minute early through 5 minutes late. Outside that window it is
# early or late.  delay_s = predicted_arrival - scheduled_arrival (+ve = late).
# --------------------------------------------------------------------------
LATE_THRESHOLD_S = 300       # delay_s > 300  -> 'late'
EARLY_THRESHOLD_S = -60      # delay_s < -60  -> 'early'

# Sanity rails on the regression. A bus matched to the wrong destination
# produces an absurd remaining distance; better to admit ignorance than to
# publish a three-hour delay that is really a data-quality bug.
MAX_REMAINING_KM = 150.0
MAX_REMAINING_S = 4 * 3600

# The feed republishes a vehicle's last known journey until it logs on to a new
# one, so a bus sitting overnight still advertises yesterday's arrival time.
# Measured on the live feed: ~25% of vehicles carry a schedule this stale, and
# left alone they dominate the late count with 12-24 hour "delays".
# Everything is stored in UTC, but the UK runs Europe/London, which is UTC+1
# from late March to late October. hour_band and day_type MUST be derived from
# LOCAL time or they disagree with the marts: during BST an hour bucketed on UTC
# is an hour early, and a Saturday 00:30 local ping files under Friday. The dbt
# side uses `AT TIME ZONE 'Europe/London'`; the two must match exactly or every
# lookup silently drops to a coarser grain.
LOCAL_TZ_NAME = 'Europe/London'

MAX_SCHEDULE_AGE_S = 3 * 3600      # aimed arrival this far in the past -> untrusted
MAX_SCHEDULE_AHEAD_S = 12 * 3600   # ...or this far in the future

# The same republishing keeps DEAD VEHICLES in the feed: the record arrives
# fresh, but its SIRI RecordedAtTime -- the moment the position was actually
# measured -- can be hours old, so the bus is frozen on the map while the clock
# runs on and it reads as ever more late. Measured live: median lag 23 s, but
# 32% of vehicles are over 5 minutes stale and 29% over 30 minutes, out to a
# full 24 hours. Those are not late buses, they are yesterday's buses.
MAX_POSITION_AGE_S = 600

# eta_models is fitted on distance travelled ALONG the route, but all this
# service knows at request time is the straight line to the destination stop.
# Median path_km/straight_km over 356k historical journeys is 1.304, so feed the
# model the quantity it was trained on rather than a systematic 30% undercount.
# ponytail: one global constant; make it per-line if rural routes start skewing.
ROUTE_DETOUR_FACTOR = 1.30

# Progress-based delay: how close to a known stop a bus must be for that stop's
# observed time-from-origin to stand in for "where should it be by now".
STOP_MATCH_KM = 0.25
MIN_SCHEDULED_JOURNEY_S = 120   # shorter than this and the fraction is meaningless
MIN_ROUTE_SPAN_S = 120          # origin and destination must be distinguishable
MIN_ROUTE_KM = 1.0              # ...and far enough apart to measure progress along
MIN_TERMINUS_SEPARATION_KM = 1.0  # closer than this and the route is a loop
# A vehicle that has reached its destination and parked there keeps accruing
# delay, because elapsed time is measured against `now` while the journey is
# over: a bus that arrived and sat on the stand reads later every minute. From a
# single snapshot we cannot tell WHEN it arrived, so we cannot honestly say how
# late it was -- only that it is no longer running. Report nothing rather than a
# number that grows on its own.
# Known ceiling: /api/bus/<id> could recover the true arrival from QuestDB
# history (the first ping inside ARRIVED_KM of the destination) and rate it
# properly. That is the upgrade path. /api/buses has no history to work from.
ARRIVED_KM = 0.25          # this close to the destination = arrived, not late
ARRIVED_FRACTION = 0.98    # ...or this far through the journey by progress

# Beyond some delay a genuinely very late bus and a stale journey record are
# indistinguishable from a single snapshot, and a confident "88 minutes late" is
# worse than admitting we do not know. Traced on live data: line 391 / WX75_OBR
# read 88 minutes late on a 92 minute working, but its QuestDB track (53.350 ->
# 53.402 north, then 53.378 -> 53.340 south) shows it finished that working and
# is most of the way through a LATER one, while the feed still publishes the old
# journey's aimed times against it. It was only 108 minutes past its aimed
# arrival, so MAX_SCHEDULE_AGE_S did not catch it, and a bus part-way through its
# next trip always looks like it made progress, so an "a whole journey late"
# rule does not catch it either.
# KNOWN CEILING: this rejects the tail, it does not identify it. The real fix is
# to compare consecutive journey_ref values from QuestDB history -- a vehicle
# that has rolled onto a new working changes journey_ref, which says outright
# what this threshold can only guess. See the sizing in the round-three report.
# Swept against 2193 rated live vehicles across fraction 0.4/0.5/0.6 x floor
# 600/900 s. Every one of the six settings produced the SAME maximum surviving
# delay (2083 s, 34.7 min) and removed the same implausible cases -- the 92
# minute workings reading 74 and 104 minutes late, the 35 minute working reading
# 59. So the visible tail does not discriminate between them and the only real
# difference is collateral: how many honest, still-running late buses get
# censored. 0.6 censors the fewest (10 of 2193, 0.46%, against 29 at 0.4/600).
# The floor matters for short workings: at 900 s a 15 minute route is allowed to
# be a full 15 minutes late before we disbelieve it, where a 600 s floor would
# start refusing at 10 -- and short routes are exactly where a real delay is
# large relative to the journey. Net effect of the pair: a long working is
# capped at 0.6 of its own duration, a short one at roughly 1.0.
STALE_JOURNEY_FRACTION = 0.6
STALE_JOURNEY_FLOOR_S = 900

MIN_STOP_HOP_S = 30             # adjacent stops often share a median time

# QuestDB is queried as a URL-encoded SQL string, so anything interpolated into
# a query is an injection vector. Whitelist and reject; never escape-and-hope.
BUS_ID_RE = re.compile(r'^[A-Za-z0-9_:.\-]{1,64}$')
LINE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._:\-]{0,31}$')
DIRECTION_RE = re.compile(r'^[A-Za-z_]{1,16}$')
OPERATOR_RE = re.compile(r'^[A-Za-z0-9_]{1,16}$')
DAY_TYPES = ('weekday', 'sat', 'sun', '*')

# A service number is not a route. '88' is several unrelated routes in different
# towns that happen to share a number, so a line resolved by number alone can
# be a stop set that zig-zags between counties. Cap what we will draw either way
# -- riders only board at a stop, never on the road between two, so a plausible
# road-snapped guess through even a merged stop list is fine; MERGED_ROUTE_HOP_KM
# still splits it into disconnected segments at the implausible jumps so one bad
# number does not draw a single line across half the country, and
# geometry_quality still tells the map this stop sequence itself is suspect.
MAX_ROUTE_STOPS = 400
MERGED_ROUTE_HOP_KM = 15.0   # consecutive stops further apart than this are suspect

# Self-hosted OSRM (car profile -- there is no bus profile, and a bus mostly
# drives the same streets a car does), used to snap the /api/route LineString
# to real roads instead of straight lines between stops. Anything can make
# this call fail -- OSRM down, a stop pair with no drivable path, a slow
# graph query -- and none of it should ever turn into a broken map, so every
# caller of road_snapped_geometry() must treat None as "draw the straight
# line instead", never as an error.
OSRM_URL = os.getenv('OSRM_URL', 'http://osrm:5000')
OSRM_TIMEOUT_S = 5.0

EARTH_RADIUS_KM = 6371.0088

STOP_RADIUS_KM = 0.100       # "near a stop" = within 100 m
HISTORY_MINUTES = 90
# The ingest window must cover MAX_POSITION_AGE_S: since ADR-0014 a row is written
# once, when its report is first seen, so a vehicle between reports has no newer row.
# First seen is never before RecordedAtTime, so this window keeps every vehicle the
# age check would.
FRESHNESS_MINUTES = MAX_POSITION_AGE_S // 60

_logged = set()


def log_once(key, message):
    """Complain about a broken dependency once, not once per request.

    Args:
        key: Identifier of the failure; only the first message per key is printed.
        message: Text to print, prefixed with "[bus] ".

    Returns:
        None.
    """
    if key not in _logged:
        _logged.add(key)
        print(f'[bus] {message}', flush=True)


# --------------------------------------------------------------------------
# Pure helpers (covered by test_bus_api.py)
# --------------------------------------------------------------------------

def haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle distance in km.

    Args:
        lat1: Latitude of the first point, degrees.
        lon1: Longitude of the first point, degrees.
        lat2: Latitude of the second point, degrees.
        lon2: Longitude of the second point, degrees.

    Returns:
        Distance in kilometres.
    """
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def classify_status(delay_s):
    """RAG bucket for a delay in seconds. See the threshold block above.

    Args:
        delay_s: Delay in seconds (positive is late), or None.

    Returns:
        One of 'early', 'on_time', 'late' or 'unknown' (when delay_s is None).
    """
    if delay_s is None:
        return 'unknown'
    if delay_s > LATE_THRESHOLD_S:
        return 'late'
    if delay_s < EARLY_THRESHOLD_S:
        return 'early'
    return 'on_time'


def normalise_query(q):
    """Normalise a query to match localities.locality_norm.

    Upper, punctuation stripped, whitespace collapsed, trimmed.

    Args:
        q: Raw user search text.

    Returns:
        The normalised string; empty when nothing remains.
    """
    if not q:
        return ''
    s = re.sub(r'[^A-Z0-9 ]+', ' ', str(q).upper())
    return re.sub(r'\s+', ' ', s).strip()


_local_tz = {'zone': None, 'resolved': False}


def local_zone():
    """Europe/London, or UTC with one logged warning if the zone data is absent.

    zoneinfo is stdlib but python:3.11-slim carries no zone database, so the
    image pip-installs `tzdata`. If that ever goes missing we must degrade, not
    crash: on UTC every band is an hour out during BST and the grain quietly
    coarsens, which is survivable; a stack trace per request is not.

    Returns:
        A ZoneInfo for Europe/London, or datetime.UTC when zone data is unavailable.
    """
    if not _local_tz['resolved']:
        _local_tz['resolved'] = True
        if ZoneInfo is None:
            log_once('tz', 'zoneinfo unavailable; falling back to UTC -- hour_band '
                           'and day_type will be an hour out during BST')
        else:
            try:
                _local_tz['zone'] = ZoneInfo(LOCAL_TZ_NAME)
            except Exception as exc:
                log_once('tz', f'cannot load {LOCAL_TZ_NAME} ({exc}); falling back to UTC -- '
                         'hour_band '
                               'and day_type will be an hour out during BST')
        if _local_tz['zone'] is None:
            _local_tz['zone'] = UTC
    return _local_tz['zone']


def local_dt(epoch_s):
    """Epoch seconds as a Europe/London datetime.

    Every temporal grain -- both hour_band and day_type -- is derived from this and never from UTC.

    Args:
        epoch_s: Seconds since the Unix epoch.

    Returns:
        A timezone-aware datetime in Europe/London.
    """
    return datetime.fromtimestamp(float(epoch_s), tz=local_zone())


def day_type(dt):
    """'weekday' | 'sat' | 'sun' from a LOCAL datetime.

    Saturday and Sunday operation differs from Mon-Fri in both frequency and
    running time, so they are fitted separately. Bank holidays run a Sunday-ish
    service and are deliberately NOT handled -- they file as 'weekday'. Building
    a holiday calendar is out of scope; this is the documented gap.

    Args:
        dt: A local datetime.

    Returns:
        'weekday', 'sat' or 'sun'.
    """
    weekday = dt.weekday()
    if weekday == 5:
        return 'sat'
    if weekday == 6:
        return 'sun'
    return 'weekday'


def hour_band(dt):
    """Bucket a LOCAL hour into the bands the dbt model groups on.

    The marts carry '*' fallback rows, so a disagreement over the boundaries degrades to a coarser
    model rather than to no model at all.

    Args:
        dt: A local datetime.

    Returns:
        The hour-band label the dbt model groups on.
    """
    h = dt.hour
    if h < 6 or h >= 22:
        return 'night'
    if h < 10:
        return 'am_peak'
    if h < 16:
        return 'inter'
    if h < 19:
        return 'pm_peak'
    return 'evening'


def pick_model(models, operator, line, direction, day, band):
    """Best-matching eta_models row, most specific grain first.

    Grain is (operator, line, direction, day_type, hour_band); each fallback
    row is refitted at its own grain rather than averaged. The ladder falls
    back within the Operator -- from its own Line down to the Operator-wide
    rows -- and only then to the single global row. No rung pools across
    Operators, because a Line number is only meaningful inside one Operator.

    Direction and day are allowed to miss. The marts' 'inbound'/'outbound' is
    inferred from journey geometry over history that predates the schedule
    columns, so it need not agree with the live feed; and while the marts are
    being rebuilt they may carry no day_type at all, in which case every row
    is filed under '*'. A missing operator matches no operator rung and falls
    through to the global row. Any mismatch must fall through to a coarser
    grain rather than yield no prediction.

    Args:
        models: Mapping of grain keys to eta_models rows, as loaded from the marts.
        operator: Operator code (NOC), or None.
        line: Published service number.
        direction: Journey direction, or None.
        day: Day type from day_type().
        band: Hour band from hour_band().

    Returns:
        The most specific matching row, or None when no grain matches.
    """
    rungs = [
        ((operator, line, direction, day, band), 'operator+line+direction+day+hour_band'),
        ((operator, line, direction, day, '*'), 'operator+line+direction+day'),
        ((operator, line, direction, '*', band), 'operator+line+direction+hour_band'),
        ((operator, line, direction, '*', '*'), 'operator+line+direction'),
        ((operator, line, '*', '*', '*'), 'operator+line'),
        ((operator, '*', '*', day, band), 'operator+day+hour_band'),
        ((operator, '*', '*', '*', band), 'operator+hour_band'),
        ((operator, '*', '*', '*', '*'), 'operator'),
        (('*', '*', '*', '*', '*'), 'global'),
    ]
    for key, source in rungs:
        row = models.get(key)
        if row:
            out = dict(row)
            out['source'] = source
            return out
    return None


def display_name(value):
    """The feed hands us names with underscores for spaces (`Stockport_Interchange`).

    Only swap them back when the string has no real spaces, so a genuinely underscored name
    survives.

    Args:
        value: Stop or place name as supplied by the feed; may be None.

    Returns:
        The name with underscores turned back into spaces where appropriate.
    """
    if not value:
        return None
    value = str(value)
    if '_' in value and ' ' not in value:
        value = value.replace('_', ' ')
    return value.strip() or None


gtfs.name_fn = display_name


def iso_from_epoch_s(seconds):
    """Format epoch seconds as an ISO 8601 UTC string ending in Z.

    Args:
        seconds: Seconds since the Unix epoch, or None.

    Returns:
        The ISO string, or None when seconds is None.
    """
    if seconds is None:
        return None
    return datetime.fromtimestamp(float(seconds), tz=UTC).isoformat().replace('+00:00', 'Z')


def iso_from_millis(millis):
    """Format epoch milliseconds as an ISO 8601 UTC string ending in Z.

    Args:
        millis: Milliseconds since the Unix epoch, or None.

    Returns:
        The ISO string, or None when millis is None or not numeric.
    """
    if millis is None:
        return None
    try:
        return iso_from_epoch_s(float(millis) / 1000.0)
    except (TypeError, ValueError):
        return None


def epoch_from_qdb_timestamp(value):
    """QuestDB hands back '2026-09-12T09:03:00.000000Z'.

    Args:
        value: QuestDB timestamp string, or falsy.

    Returns:
        Epoch seconds as a float, or None when value is empty or unparseable.
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Marts (DuckDB, read-only, cached in memory)
# --------------------------------------------------------------------------

# How the last load of the marts went. 'locked' and 'missing' must not look
# alike to anyone reading /api/model-info: a locked file is a rebuild in
# progress and will fix itself, a missing one will not.
MARTS_MISSING = 'missing'
MARTS_LOCKED = 'locked'
MARTS_UNREADABLE = 'unreadable'
MARTS_NO_DRIVER = 'no_driver'
MARTS_OK = 'ok'

EMPTY_MARTS = {
    'ok': False, 'built_at': None, 'n_models': 0, 'day_types': [],
    'state': MARTS_MISSING, 'error': None,
    'reload_state': None, 'reload_error': None,
    'eta': {}, 'localities': [],
    'route_geom': {},
}

_marts_lock = threading.Lock()
_marts_state = {'data': None, 'mtime': None, 'checked': 0.0}

# Last real ETA we managed to compute per vehicle ((operator, bus_id): bus_id alone
# is not unique across operators), as a fallback of last resort
# once the regression, geometric progress and stop-sequence progress have all
# come up empty. A GIL-protected dict is good enough here: worst case under a
# race is one bus briefly serving last tick's ETA, same as a slightly-stale
# poll would anyway. Unbounded, but bounded in practice by the live fleet size
# (a few thousand bus_ids) and reset on every process restart.
_last_eta = {}


def _table_columns(con, table):
    """Return the columns a mart actually has.

    The dbt side is rebuilt independently, so
    for a while wraith_bus_ingestor.duckdb still carries the pre-day_type shape. Detect
    rather than assume: a missing column must degrade the grain, not throw and
    disable every prediction.
    """
    try:
        rows = con.execute(
            'SELECT column_name FROM information_schema.columns '
            'WHERE table_name = ?', [table]).fetchall()
        return {r[0] for r in rows}
    except Exception as exc:
        log_once('marts-cols-' + table, f'cannot introspect {table}: {exc}')
        return set()


def _fetch(con, sql, key):
    try:
        return con.execute(sql).fetchall()
    except Exception as exc:
        log_once('marts-' + key, f'mart {key} unreadable: {exc}')
        return []


def _load_marts(path):
    marts = dict(EMPTY_MARTS)
    marts.update({'eta': {}, 'localities': [], 'day_types': [],
                  # Lazily filled by road_snapped_geometry()'s caller, keyed by
                  # (line, direction, day). A fresh dict every reload, so a
                  # rebuilt marts file (new stop sequences) can never serve a
                  # road geometry cached against the old ones.
                  'route_geom': {},
                  'state': MARTS_MISSING, 'error': None,
                  'reload_state': None, 'reload_error': None})

    if duckdb is None:
        marts['state'] = MARTS_NO_DRIVER
        marts['error'] = 'duckdb not installed'
        log_once('marts-nodriver', 'duckdb not installed; predictions disabled')
        return marts
    # A bind mount of a not-yet-existing file makes Docker create a directory.
    if os.path.isdir(path) or not os.path.isfile(path):
        marts['state'] = MARTS_MISSING
        marts['error'] = f'no file at {path}'
        log_once('marts-missing', f'marts not present at {path}; predictions disabled')
        return marts

    try:
        con = duckdb.connect(path, read_only=True)
    except Exception as exc:
        # A writer holding the file is a rebuild in progress: transient, and a
        # completely different thing from the file not being there. Say which.
        text = str(exc)
        locked = 'lock' in text.lower()
        marts['state'] = MARTS_LOCKED if locked else MARTS_UNREADABLE
        marts['error'] = text.split('\n')[0][:200]
        log_once('marts-open-' + marts['state'],
                 'cannot open marts {} ({}): {}'.format(path, marts['state'], text))
        return marts

    try:
        # Old-shape marts have no day_type (or operator) column; select a
        # literal '*' in its place so every row lands on the agnostic rungs
        # of the chain rather than failing to load at all.
        eta_cols = _table_columns(con, 'eta_models')
        day_expr = 'day_type' if 'day_type' in eta_cols else "'*'"
        eta_op_expr = 'operator' if 'operator' in eta_cols else "'*'"
        if day_expr != 'day_type':
            log_once('marts-noday-eta',
                     'eta_models has no day_type column; treating every model '
                     'as day_type "*" until the marts are rebuilt')
        if eta_op_expr != 'operator':
            log_once('marts-noop-eta',
                     'eta_models has no operator column; treating every model '
                     'as operator "*" until the marts are rebuilt')
        for operator, line, direction, day, band, slope, intercept, r2, n_obs in _fetch(
            con,
            f'SELECT {eta_op_expr}, line, direction, {day_expr}, hour_band, '
            'slope_s_per_km, intercept_s, r2, n_obs FROM eta_models', 'eta_model'):
            marts['eta'][(operator, line, direction, day, band)] = {
                'slope_s_per_km': slope, 'intercept_s': intercept,
                'r2': r2, 'n_obs': n_obs,
            }

        for norm, locality, lat, lon, n_stops in _fetch(
            con,
            'SELECT locality_norm, locality, lat, lon, n_stops FROM localities',
            'localities'):
            marts['localities'].append({
                'locality_norm': norm, 'locality': locality,
                'lat': lat, 'lon': lon, 'n_stops': n_stops,
            })

    finally:
        con.close()  # never hold a handle across requests

    marts['ok'] = True
    marts['state'] = MARTS_OK
    marts['n_models'] = len(marts['eta'])
    # eta keys are (operator, line, direction, day_type, hour_band): day_type is
    # index 3 since operator joined the front of the key.
    days = {k[3] for k in marts['eta']}
    marts['day_types'] = sorted(d for d in days if d)
    try:
        marts['built_at'] = iso_from_epoch_s(os.path.getmtime(path))
    except OSError:
        marts['built_at'] = None
    return marts


def get_marts():
    """Cached marts, reloaded when the file's mtime moves.

    The mtime is checked at most once a minute.

    Returns:
        The cached marts dict; its "ok" key says whether the data is usable.
    """
    state = _marts_state
    if state['data'] is not None and time.time() - state['checked'] < MARTS_TTL:
        return state['data']
    with _marts_lock:
        if state['data'] is not None and time.time() - state['checked'] < MARTS_TTL:
            return state['data']
        state['checked'] = time.time()
        try:
            mtime = os.path.getmtime(MARTS_PATH) if os.path.isfile(MARTS_PATH) else None
        except OSError:
            mtime = None
        if state['data'] is None or mtime != state['mtime']:
            fresh = _load_marts(MARTS_PATH)
            if fresh['ok'] or not (state['data'] or {}).get('ok'):
                state['data'] = fresh
                # Only remember the mtime we actually managed to read, so a
                # failed load is retried on the next tick instead of being
                # cached as if it had succeeded.
                state['mtime'] = mtime if fresh['ok'] else None
            else:
                # A rebuild in progress must not blank out a working API. Keep
                # serving the marts we already have and record why the refresh
                # failed, so /api/model-info can say the data is going stale.
                state['data'] = dict(state['data'],
                                     reload_state=fresh['state'],
                                     reload_error=fresh['error'])
                state['mtime'] = None
        return state['data']


# --------------------------------------------------------------------------
# QuestDB
# --------------------------------------------------------------------------

BASE_COLUMNS = ['bus_id', 'line', 'lat', 'lon', 'bearing', 'timestamp']
EXTRA_COLUMNS = [
    'operator', 'direction', 'journey_ref', 'published_line',
    'origin_ref', 'origin_name', 'dest_ref', 'dest_name',
    'origin_aimed_dep', 'dest_aimed_arr', 'recorded_at', 'block_ref',
]

_columns_cache = {'cols': None, 'checked': 0.0}


def qdb_exec(sql):
    """Run a SQL query against QuestDB over HTTP /exec.

    Args:
        sql: SQL text; the caller is responsible for validating anything interpolated.

    Returns:
        The decoded JSON response.

    Raises:
        urllib.error.URLError: If QuestDB is unreachable or answers with an HTTP
            error.
    """
    url = QUESTDB_URL + '/exec?query=' + urllib.parse.quote(sql)
    with urllib.request.urlopen(url, timeout=QUESTDB_TIMEOUT) as resp:
        return json.load(resp)


def qdb_rows(sql):
    """Run a query and return rows as dicts keyed by column name.

    Args:
        sql: SQL text, as for qdb_exec.

    Returns:
        List of dicts keyed by column name.

    Raises:
        urllib.error.URLError: If QuestDB is unreachable or answers with an HTTP
            error.
    """
    payload = qdb_exec(sql)
    names = [c['name'] for c in payload.get('columns', [])]
    return [dict(zip(names, row)) for row in payload.get('dataset', [])]


def available_columns():
    """Return the enriched columns that exist on bus_positions.

    The enriched columns are created lazily by the ingestor's ILP writes, so
    select only what actually exists or QuestDB 400s the whole query.

    Returns:
        Set of column names present on bus_positions.
    """
    now = time.time()
    if _columns_cache['cols'] is None or now - _columns_cache['checked'] > MARTS_TTL:
        try:
            payload = qdb_exec('SHOW COLUMNS FROM bus_positions')
            _columns_cache['cols'] = {row[0] for row in payload.get('dataset', [])}
        except Exception as exc:
            log_once('qdb-columns', f'cannot read bus_positions columns: {exc}')
            _columns_cache['cols'] = _columns_cache['cols'] or set(BASE_COLUMNS)
        _columns_cache['checked'] = now
    return _columns_cache['cols']


def select_columns():
    """Columns to select from bus_positions: the base set plus those extras that exist.

    Returns:
        List of column names.
    """
    have = available_columns()
    return BASE_COLUMNS + [c for c in EXTRA_COLUMNS if c in have]


def live_buses(bus_id=None, operator=None):
    """Newest row per VEHICLE inside the freshness window.

    A vehicle is (bus_id, operator), not bus_id: operators mint their own
    references, so '154' is a different physical bus for SWWD in Hampshire, TFCN
    in Cornwall and GPLM near Luton. Partitioning by bus_id alone collapsed those
    namesakes into one and hid about 3% of the live fleet (474 of 16,580 vehicles
    on 2026-09-20). Measured on the live table the two-column form costs the same
    (~0.1 s), so there is no reason to keep the wrong key.

    operator narrows a single-bus lookup to one namesake. It is validated by the
    caller against BUS_ID_RE, like bus_id, because it is interpolated into SQL.

    Args:
        bus_id: Restrict to this bus_id; validated against BUS_ID_RE by the caller.
        operator: Restrict to this operator (NOC); validated by the caller.

    Returns:
        List of row dicts, newest per vehicle.
    """
    cols = ', '.join(select_columns())
    where = f"timestamp > dateadd('m', -{FRESHNESS_MINUTES}, now())"
    if bus_id:
        where = f"bus_id = '{bus_id}' AND {where}"
    if operator:
        where = f"operator = '{operator}' AND {where}"
    # operator is created lazily by the ingestor's ILP writes like the other
    # enriched columns; without it the only key available is bus_id.
    partition = 'bus_id, operator' if 'operator' in available_columns() else 'bus_id'
    return qdb_rows(
        f"SELECT {cols} FROM bus_positions WHERE {where} "
        f"LATEST ON timestamp PARTITION BY {partition}")


def bus_history(bus_id, operator=None):
    """Recent pings of one bus, newest first.

    Args:
        bus_id: Bus identifier; validated against BUS_ID_RE by the caller.
        operator: Operator (NOC) to disambiguate namesakes; validated by the caller.

    Returns:
        List of dicts with lat, lon and timestamp (at most 500).
    """
    where = f"bus_id = '{bus_id}' AND timestamp > dateadd('m', -{HISTORY_MINUTES}, now())"
    if operator:
        where = f"operator = '{operator}' AND {where}"
    return qdb_rows(
        f"SELECT lat, lon, timestamp FROM bus_positions WHERE {where} "
        "ORDER BY timestamp DESC LIMIT 500")


# --------------------------------------------------------------------------
# Enrichment
# --------------------------------------------------------------------------

def schedule_epoch_s(millis, now_s, max_age_s, max_ahead_s):
    """Epoch seconds for an aimed time, or None if it is too stale to trust.

    The feed keeps republishing a vehicle's last journey until it logs on to the
    next one, so an overnight bus advertises yesterday's timetable. Those records
    are not late buses, they are dead records.

    Args:
        millis: Aimed time, epoch milliseconds, or None.
        now_s: Current epoch seconds.
        max_age_s: Oldest acceptable age of the aimed time, seconds.
        max_ahead_s: Furthest acceptable distance into the future, seconds.

    Returns:
        The aimed time in epoch seconds, or None when missing or out of the window.
    """
    if millis is None:
        return None
    try:
        secs = float(millis) / 1000.0
    except (TypeError, ValueError):
        return None
    age = now_s - secs
    if age > max_age_s or age < -max_ahead_s:
        return None
    return secs


def nearest_stop(stops, lat, lon):
    """Closest stop of this route to a position, within STOP_MATCH_KM.

    A plain scan: a route has tens of stops, and this runs only for the buses
    the distance method could not rate, so no spatial index is worth holding.

    Args:
        stops: Stop dicts of the route, with lat and lon.
        lat: Vehicle latitude.
        lon: Vehicle longitude.

    Returns:
        A tuple (stop, distance_km); (None, None) when no stop is within
            STOP_MATCH_KM.
    """
    if lat is None or lon is None:
        return None, None
    best, best_km = None, STOP_MATCH_KM
    for stop in stops:
        if stop.get('lat') is None or stop.get('lon') is None:
            continue
        km = haversine_km(lat, lon, stop['lat'], stop['lon'])
        if km < best_km:
            best, best_km = stop, km
    return best, (round(best_km, 3) if best else None)


def _secs(stops_by_atco, atco):
    stop = stops_by_atco.get(atco or '')
    if stop is None:
        return None
    val = stop.get('secs_from_origin')
    return None if val is None else float(val)


def progress_delay(row, stops, now_s, lat, lon):
    """Delay from schedule adherence rather than from the ETA regression.

    The feed gives aimed times for the journey's origin and destination only --
    there are no per-stop scheduled times anywhere in SIRI-VM. So we take the
    SHAPE of the route from the published timetable (each stop's scheduled
    seconds from the start of its pattern) and stretch it onto THIS
    journey's advertised timetable:

        fraction  = (here - origin) / (destination - origin)   [observed shape]
        expected  = fraction * (aimed_arrival - aimed_departure)
        delay     = (now - aimed_departure) - expected

    Anchoring on the origin stop rather than on the journey's first ping matters:
    secs_from_origin is measured from wherever tracking happened to begin, so
    using it raw hands every bus its own depot-to-terminus lag as permanent
    lateness. Expressed as a fraction those anchors cancel, and at the last stop
    the whole thing collapses to plain actual-arrival vs aimed-arrival.

    Errors in absolute speed cancel too, which is the point: the ETA
    regression's in-sample MAE is 6-11 minutes, wider than the 6-minute on-time
    window, so it cannot carry the RAG classification on its own.

    Args:
        row: Live vehicle row.
        stops: Route stop dicts, in order, with scheduled seconds.
        now_s: Current epoch seconds.
        lat: Vehicle latitude.
        lon: Vehicle longitude.

    Returns:
        A tuple (delay_s, matched_stop); (None, None) when the delay cannot be judged.
    """
    departed = schedule_epoch_s(row.get('origin_aimed_dep'), now_s,
                                MAX_SCHEDULE_AGE_S, MAX_SCHEDULE_AHEAD_S)
    aimed_arr = schedule_epoch_s(row.get('dest_aimed_arr'), now_s,
                                 MAX_SCHEDULE_AGE_S, MAX_SCHEDULE_AHEAD_S)
    if departed is None or aimed_arr is None:
        return None, None
    scheduled = aimed_arr - departed
    if scheduled < MIN_SCHEDULED_JOURNEY_S or scheduled > MAX_REMAINING_S:
        return None, None

    stop, _km = nearest_stop(stops, lat, lon)
    if stop is None:
        return None, None
    here = stop.get('secs_from_origin')
    if here is None:
        return None, None

    by_atco = {}
    for st in stops:
        if st.get('atco'):
            by_atco.setdefault(st['atco'], st)
    s_origin = _secs(by_atco, row.get('origin_ref'))
    s_dest = _secs(by_atco, row.get('dest_ref'))
    if s_origin is None or s_dest is None:
        return None, None
    span = s_dest - s_origin
    if span < MIN_ROUTE_SPAN_S:
        return None, None          # origin and destination indistinguishable

    fraction = (float(here) - s_origin) / span
    if not -0.1 <= fraction <= 1.1:
        return None, None          # matched a stop that is not on this leg
    return _delay_from_fraction(fraction, departed, scheduled, now_s), stop


def _delay_from_fraction(fraction, departed, scheduled, now_s):
    """Delay implied by how far through the journey the bus is.

    Two refusals, both measured on live data:

    1. At or past the end of the route the journey is over, but `now` keeps
       advancing, so the arithmetic charges the vehicle for every minute it
       sits on the stand. A line 411 working scheduled 09:45-10:30 was parked at
       its destination reading 35 minutes late for exactly this reason (192 of
       2434 rated vehicles). A single snapshot cannot say when it arrived, so it
       cannot say how late it was -- only that it is no longer running.
    2. Past a point, "very late" and "the feed is still publishing a finished
       journey's timetable against this vehicle" are the same picture. The
       ceiling is a fraction of the journey's own scheduled duration, floored so
       that short workings are not held to an implausibly tight bound. See
       STALE_JOURNEY_FRACTION for the evidence and the proper fix.
    """
    if fraction >= ARRIVED_FRACTION:
        return None                # arrived; see (1)
    fraction = min(1.0, max(0.0, fraction))
    elapsed = now_s - departed
    if elapsed < 0:
        return None                # not started yet; nothing to be late for
    delay = int(round(elapsed - fraction * scheduled))
    if delay > max(STALE_JOURNEY_FLOOR_S, STALE_JOURNEY_FRACTION * scheduled):
        return None                # not credibly this late; see (2)
    return delay


def geometric_progress_delay(row, marts, now_s):
    """Estimate delay from plain distance covered between origin and destination.

    Same idea as progress_delay, but measuring progress as plain distance
    covered between the origin and destination stops.

    progress_delay needs the bus to be near a stop the marts already know on
    this line, which holds for only a couple of hundred vehicles. This needs
    nothing but the two terminus coordinates, which the feed gives as ATCO codes
    on almost every vehicle, so it covers most of the fleet. It assumes progress
    is uniform in distance rather than in time -- crude in town centres -- but it
    is unbiased at both ends, and at the destination it collapses to exactly the
    arrival-vs-timetable comparison.

    Args:
        row: Live vehicle row.
        marts: Marts dict (unused when the stops come from GTFS).
        now_s: Current epoch seconds.

    Returns:
        Delay in seconds, or None when it cannot be judged.
    """
    departed = schedule_epoch_s(row.get('origin_aimed_dep'), now_s,
                                MAX_SCHEDULE_AGE_S, MAX_SCHEDULE_AHEAD_S)
    aimed_arr = schedule_epoch_s(row.get('dest_aimed_arr'), now_s,
                                 MAX_SCHEDULE_AGE_S, MAX_SCHEDULE_AHEAD_S)
    if departed is None or aimed_arr is None:
        return None
    scheduled = aimed_arr - departed
    if scheduled < MIN_SCHEDULED_JOURNEY_S or scheduled > MAX_REMAINING_S:
        return None

    lat, lon = row.get('lat'), row.get('lon')
    origin = stop_lookup(row.get('origin_ref'))
    dest = stop_lookup(row.get('dest_ref'))
    if not origin or not dest or lat is None or lon is None:
        return None
    if origin.get('lat') is None or dest.get('lat') is None:
        return None

    # Circular routes defeat this method outright. When a journey ends where it
    # began, distance-from-origin and distance-to-destination are the same
    # number all the way round, so the fraction sticks at 0.5 and a bus 90% of
    # the way round its loop reads as half done -- permanently, and increasingly,
    # late. Liverpool ONE, Queen Square and the airport circulars were all
    # reading 25-50 minutes late this way. Refuse rather than guess; these fall
    # through to the stop-sequence method, which knows the order of a loop.
    if haversine_km(origin['lat'], origin['lon'],
                    dest['lat'], dest['lon']) < MIN_TERMINUS_SEPARATION_KM:
        return None

    done = haversine_km(origin['lat'], origin['lon'], lat, lon)
    togo = haversine_km(lat, lon, dest['lat'], dest['lon'])
    total = done + togo
    if total < MIN_ROUTE_KM:
        return None
    # Standing at the destination: the journey is over and the delay would grow
    # for as long as the bus sits there. The fraction test in
    # _delay_from_fraction catches the same case proportionally; this catches it
    # in absolute terms, which matters on a long route where 250 m is a tiny
    # fraction, and on a short one where it is most of the way.
    if togo <= ARRIVED_KM:
        return None
    return _delay_from_fraction(done / total, departed, scheduled, now_s)


def position_is_live(row, now_s):
    """Is this vehicle actually reporting, or is the feed replaying a dead record?

    Freshness has to be judged on the SIRI RecordedAtTime, not on when we
    ingested the row: a stale record is re-served to us every 60 seconds and so
    always looks new. Vehicles with no recorded_at at all (pre-patch rows, and
    operators that omit it) are let through -- the ingest window
    (FRESHNESS_MINUTES) is the only freshness signal available for those.

    Args:
        row: Live vehicle row.
        now_s: Current epoch seconds.

    Returns:
        True when the position is fresh enough to trust, False for a replayed dead
            record.
    """
    recorded = row.get('recorded_at')
    if recorded is None:
        return True
    try:
        age = now_s - float(recorded) / 1000.0
    except (TypeError, ValueError):
        return True
    return age <= MAX_POSITION_AGE_S


def pinned_trip(row):
    """Return the GTFS trip this row's journey unambiguously pins to, or None.

    The trip is the one the journey pins to (ROADMAP.md
    1.13.0 / ADR-0008 Phase 2), or None. A thin wrapper over gtfs.pin_trip
    keyed the same way journey_key() keys a journey, so a repeated call for
    the same journey is a cache hit, not a re-query.

    Args:
        row: Live vehicle row.

    Returns:
        The pinned trip dict from gtfs.pin_trip, or None.
    """
    return gtfs.pin_trip(row.get('operator'), row.get('line'),
                         row.get('origin_ref'), row.get('origin_aimed_dep'))


def pinned_stop_arrival(pin, atco):
    """Return a pinned trip's wall-clock arrival epoch at one stop, or None.

    This is the pinned trip's real wall-clock arrival epoch at one stop, or None
    if the stop is not on it (should not happen for origin/dest, which is how
    the pin was found, but a defensive lookup costs nothing).

    Args:
        pin: Pinned trip dict from pinned_trip().
        atco: ATCO code of the stop.

    Returns:
        Arrival in epoch seconds, or None when the stop is not on the trip.
    """
    if pin is None or not atco:
        return None
    for st in pin['stops']:
        if st['atco'] == atco and st['arr_secs'] is not None:
            return pin['anchor_epoch_s'] + st['arr_secs']
    return None


def pinned_eta(row, now_s):
    """Return (predicted_epoch_s, eta_iso) from a pinned trip's own timetable.

    (predicted_epoch_s, eta_iso) from a pinned trip's own scheduled
    arrival at this journey's destination, or (None, None) if the trip does
    not pin. This is the timetable ITSELF, not a delay adjustment -- delay
    still comes from progress_delay/geometric_progress_delay exactly as
    before; a pinned vehicle still gets progress-based lateness on top,
    same as any other. The reasonableness window is the same one
    schedule_epoch_s applies to the feed's own aimed times, since a pinned
    arrival is exactly that sort of value.

    Args:
        row: Live vehicle row.
        now_s: Current epoch seconds.

    Returns:
        A tuple (predicted_epoch_s, eta_iso); (None, None) when the trip does not pin.
    """
    pin = pinned_trip(row)
    aimed = pinned_stop_arrival(pin, row.get('dest_ref'))
    if aimed is None:
        return None, None
    predicted = schedule_epoch_s(aimed * 1000.0, now_s, MAX_SCHEDULE_AGE_S, MAX_SCHEDULE_AHEAD_S)
    if predicted is None:
        return None, None
    # A running-late bus's own pinned schedule can already be in the past --
    # that is what "late" means -- but showing a past instant as a live
    # PREDICTION reads as "arrived before it left". `now` is the honest floor
    # for a bus this function has no delay figure for (see predict()'s own
    # timetable_delay/timetable_raw rungs for the same floor and why).
    predicted = max(now_s, predicted)
    return predicted, iso_from_epoch_s(predicted)


def predict(row, marts, now_s):
    """Return (properties-fragment, model, predicted_epoch_s).

    Args:
        row: Live vehicle row.
        marts: Marts dict from get_marts().
        now_s: Current epoch seconds.

    Returns:
        A tuple (properties fragment, model, predicted_epoch_s).
    """
    line = row.get('line')
    direction = row.get('direction')
    operator = row.get('operator')
    lat, lon = row.get('lat'), row.get('lon')

    straight_km = None
    dest = stop_lookup(row.get('dest_ref'))
    if dest and lat is not None and lon is not None and dest.get('lat') is not None:
        straight_km = haversine_km(lat, lon, dest['lat'], dest['lon'])
    # The model was fitted on along-route distance; scale the straight line up.
    remaining_km = round(straight_km * ROUTE_DETOUR_FACTOR, 3) if straight_km is not None else None

    local = local_dt(now_s)          # Europe/London, never UTC -- see local_zone()
    day = day_type(local)
    model = pick_model(marts['eta'], operator, line, direction, day, hour_band(local))

    # Moved ahead of any ETA computation (was computed after, and only used
    # to gate delay_s below): the regression's own intercept is ~750s+
    # because it is fitted to the last ping of a journey, not the arrival --
    # with remaining_km near zero that intercept is almost the WHOLE
    # prediction, so a bus already at its destination came out "still 20+
    # minutes away" (caught 2026-09-25 on live TfL buses under 100m from
    # their destination -- remaining_km as low as 0.009 km). The geometric
    # method applies the same rail to its own distance-to-terminus, but the
    # stop-sequence method measures progress in median seconds rather than
    # metres, so it can still be short of ARRIVED_FRACTION while physically
    # parked at the terminus. Catch it here, once, for both delay AND eta.
    arrived = straight_km is not None and straight_km <= ARRIVED_KM

    eta_iso = None
    eta_source = None
    predicted = None
    if arrived:
        # The journey is over. There is nothing left to predict, and both
        # the regression (see above) and a stale timetable aimed time below
        # would claim otherwise for the same underlying reason -- neither
        # knows the journey already ended. `now` is the honest answer.
        predicted = now_s
        eta_iso = iso_from_epoch_s(predicted)
        eta_source = 'arrived'
    else:
        # ROADMAP.md 1.13.0 / ADR-0008 Phase 2: a vehicle whose trip pins
        # unambiguously to a GTFS timetable entry uses that published
        # schedule instead of the regression -- the new top rung, ahead of
        # everything below. Purely additive: a vehicle that does not pin
        # (still true of roughly half of non-TfL buses, and all of TfL,
        # which has no GTFS timetable at all) computes the regression
        # exactly as it always has.
        predicted, eta_iso = pinned_eta(row, now_s)
        if eta_iso is not None:
            eta_source = 'timetable_pinned'
        elif remaining_km is not None and model and remaining_km <= MAX_REMAINING_KM:
            secs = max(0.0, (model['slope_s_per_km'] or 0.0) * remaining_km
                       + (model['intercept_s'] or 0.0))
            if secs <= MAX_REMAINING_S:
                predicted = now_s + secs
                eta_iso = iso_from_epoch_s(predicted)
                eta_source = 'regression'

    # Delay comes from schedule adherence only. The regression is deliberately
    # NOT used for it: its intercept is ~750 s because it is fitted to the last
    # ping of a journey, which lands after the terminus dwell rather than at the
    # arrival, and measured against a model-free check at destination stops it
    # reads about 7 minutes late across the board. Fine for a rough ETA on a bus
    # with no timetable; not fine as the thing that colours the map.
    # Distance-based progress first. Validated against a model-free check of
    # buses sitting at their destination stop, it lands within a couple of
    # seconds of the truth (median +98 s vs +96 s observed). It needs only the
    # two terminus positions, so it works for London too. The stop-sequence
    # version is in principle better -- it knows where a route dawdles -- and
    # is the fallback for circular routes, where distance progress is pinned at
    # one half; it needs a timetable route, so London never reaches it.
    delay_s = None if arrived else geometric_progress_delay(row, marts, now_s)
    delay_source = 'progress_distance' if delay_s is not None else None
    if delay_s is None and not arrived:
        stops, _source = route_for(row)
        delay_s, _stop = progress_delay(row, stops, now_s, lat, lon)
        delay_source = 'progress_stops' if delay_s is not None else None

    # With a delay in hand, the timetable plus that delay beats the regression.
    aimed = schedule_epoch_s(row.get('dest_aimed_arr'), now_s,
                             MAX_SCHEDULE_AGE_S, MAX_SCHEDULE_AHEAD_S)
    if delay_s is not None and aimed is not None:
        # max(now_s, ...): a bus already running behind schedule has an
        # aimed-plus-delay instant that can itself already be in the past --
        # that's what "late" means -- but it is still live and not there
        # yet, so the prediction shown must not read as already arrived.
        predicted = max(now_s, aimed + delay_s)
        eta_iso = iso_from_epoch_s(predicted)
        eta_source = 'timetable_delay'

    # Every bus should show an ETA wherever we can honestly produce one.
    # Regression, then schedule-adjusted timetable, above, both failed --
    # fall back to the bare timetable (no delay applied, since we have none),
    # then to whatever ETA we last actually computed for this vehicle. Both
    # are worse than a fresh number but better than a blank cell on the map.
    # Keyed by (operator, bus_id): bus_id alone is shared by unrelated vehicles of
    # different operators, which would hand one bus another's last ETA.
    bus_id = row.get('bus_id')
    vehicle = (operator, bus_id)
    if eta_iso is None and aimed is not None:
        # max(now_s, ...): "no delay applied, since we have none" must not
        # mean "show the aimed time even when it's already 30 minutes in the
        # past" -- caught 2026-09-25 live (timetable_raw predictions up to
        # 34 minutes stale). A bus this far behind schedule with no delay
        # figure to correct it is exactly the case this floor is for.
        predicted = max(now_s, aimed)
        eta_iso = iso_from_epoch_s(predicted)
        eta_source = 'timetable_raw'
    if eta_iso is None and bus_id is not None:
        cached = _last_eta.get(vehicle)
        if cached is not None:
            predicted, eta_iso = cached
            eta_source = 'last_known'
    elif eta_iso is not None and bus_id is not None:
        _last_eta[vehicle] = (predicted, eta_iso)

    return {
        'remaining_km': remaining_km,
        'eta_iso': eta_iso,
        'eta_source': eta_source,
        'delay_s': delay_s,
        'delay_source': delay_source,
        'status': classify_status(delay_s),
    }, model, predicted


def bus_properties(row, marts, now_s):
    """GeoJSON properties for one bus: identity, names, times, ETA and status.

    Args:
        row: Live vehicle row.
        marts: Marts dict from get_marts().
        now_s: Current epoch seconds.

    Returns:
        A tuple (properties dict, model, predicted_epoch_s).
    """
    frag, model, predicted = predict(row, marts, now_s)
    props = {
        'bus_id': row.get('bus_id'),
        'line': row.get('line'),
        'bearing': row.get('bearing'),
        'direction': row.get('direction'),
        'operator': row.get('operator'),
        'origin_name': display_name(row.get('origin_name')),
        'dest_name': display_name(row.get('dest_name')),
        'origin_aimed_dep': iso_from_millis(row.get('origin_aimed_dep')),
        'dest_aimed_arr': iso_from_millis(row.get('dest_aimed_arr')),
    }
    props.update(frag)
    return props, model, predicted




def prefetch_timetable(rows, sync_seed=False):
    """Load, in two queries, every stop position and route pattern this poll will ask for.

    Left to the per-bus lookups it would be thousands of queries on the first poll after a GTFS
    refresh. Then feed each ambiguous bus's latest ping to the pattern tiebreak (sync_seed:
    backfill a new trail before returning, for a single-bus request, instead of in the background).

    Args:
        rows: Live vehicle rows of one poll.
        sync_seed: True to backfill new trails before returning.

    Returns:
        None. Caches are filled as a side effect.
    """
    gtfs.prime([r.get(k) for r in rows for k in ('origin_ref', 'dest_ref')])
    gtfs.prime_routes({(r.get('operator'), r.get('line'), r.get('origin_ref'),
                        r.get('dest_ref')) for r in rows})
    gtfs.prime_pins({(r.get('operator'), r.get('line'), r.get('origin_ref'),
                      r.get('origin_aimed_dep')) for r in rows})
    # Buses no pattern matched fall back to their line's primary route (route_for).
    gtfs.prime_lines({(r.get('operator'), r.get('line'), r.get('direction')) for r in rows
                      if not gtfs.candidates(r.get('operator'), r.get('line'),
                                             r.get('origin_ref'), r.get('dest_ref'))})
    observe_trails(rows, sync_seed)


SEED_MINUTES = 90        # how far back a new trail is backfilled (ADR-0008 (h)(i))
SEED_PINGS = 30          # ...from at most this many evenly spaced pings, to bound CPU
SEED_CHUNK = 200         # bus ids per QuestDB query, to keep the URL short


def journey_key(row):
    """Key identifying a vehicle's current journey.

    Args:
        row: Live vehicle row.

    Returns:
        A tuple (journey_ref, origin_ref, origin_aimed_dep).
    """
    return (row.get('journey_ref'), row.get('origin_ref'), row.get('origin_aimed_dep'))


def observe_trails(rows, sync_seed=False):
    """Score the latest ping of every multi-candidate bus and queue trail backfills.

    Score the latest ping of every bus with more than one candidate pattern,
    and queue the ones without a trail for backfilling.

    Args:
        rows: Live vehicle rows of one poll.
        sync_seed: True to backfill new trails before returning.

    Returns:
        None.
    """
    gen = gtfs.generation
    unseeded = []
    for r in rows:
        bus_id = r.get('bus_id')
        cands = gtfs.candidates(r.get('operator'), r.get('line'),
                                r.get('origin_ref'), r.get('dest_ref'))
        if bus_id is None or len(cands) < 2:
            continue
        vehicle, journey = (r.get('operator'), bus_id), journey_key(r)
        tiebreak.observe(vehicle, journey, gen, cands, r.get('lat'), r.get('lon'),
                         r.get('timestamp'))
        if tiebreak.needs_seed(vehicle, journey, gen):
            unseeded.append((vehicle, journey, cands))
    tiebreak.prune()
    if not unseeded:
        return
    if sync_seed:
        seed_trails(unseeded, gen)
    else:
        threading.Thread(target=seed_trails, args=(unseeded, gen), daemon=True).start()


def seed_trails(items, gen):
    """Backfill trails from the last SEED_MINUTES of QuestDB pings.

    Backfill trails from the last SEED_MINUTES of QuestDB pings, so an API
    restart or a newly seen vehicle does not start with no evidence. Failure
    just leaves the prior in charge.

    Args:
        items: Tuples (vehicle, journey, candidates) needing backfill.
        gen: GTFS build generation the candidates belong to.

    Returns:
        None. Failures are swallowed.
    """
    try:
        cols = available_columns()
        if 'journey_ref' not in cols or 'origin_aimed_dep' not in cols:
            return
        by_vehicle = {(v[0], v[1]): (j, c) for v, j, c in items
                      if BUS_ID_RE.match(str(v[1]))}
        ids = sorted({bus_id for _op, bus_id in by_vehicle})
        for i in range(0, len(ids), SEED_CHUNK):
            quoted = ','.join(f"'{b}'" for b in ids[i:i + SEED_CHUNK])
            pings = qdb_rows(
                'SELECT bus_id, operator, lat, lon, timestamp, journey_ref, origin_aimed_dep '
                f"FROM bus_positions WHERE bus_id IN ({quoted}) "
                f"AND timestamp > dateadd('m', -{SEED_MINUTES}, now()) ORDER BY timestamp")
            trail = {}
            for p in pings:
                key = (p.get('operator'), p.get('bus_id'))
                item = by_vehicle.get(key)
                if item and (p.get('journey_ref'), p.get('origin_aimed_dep')) == (
                        item[0][0], item[0][2]):
                    trail.setdefault(key, []).append(p)
            for key, seen in trail.items():
                journey, cands = by_vehicle[key]
                step = max(1, len(seen) // SEED_PINGS)
                for p in seen[::step]:
                    tiebreak.observe(key, journey, gen, cands, p.get('lat'), p.get('lon'),
                                     p.get('timestamp'), seeding=True)
    except Exception as exc:
        log_once('seed-trails', f'cannot backfill pattern trails: {exc}')


def stop_lookup(atco):
    """A stop's name and position from its ATCO code, from NaPTAN via the GTFS database.

    National, so London resolves too.

    Args:
        atco: ATCO code, or falsy.

    Returns:
        Stop dict, or None when unknown or atco is falsy.
    """
    return gtfs.stop(atco) if atco else None


def route_for(row):
    """(stop sequence, how it was found) for the route this bus is working.

    1. A timetable pattern that runs exactly origin -> destination. When several
       do, the trail tiebreak (tiebreak.py) picks one if the evidence is clear;
       otherwise the most-run one, reported as 'gtfs_pattern_unresolved'.
    2. The line's primary pattern, which is enough to name a next stop but is
       not pinned to this journey ('gtfs_line').
    3. Nothing ([], 'none'): a line the timetable lacks, which today means
       London. Callers must not trust a stop sequence that lacks the bus's own
       origin and destination; progress_delay checks.

    Args:
        row: Live vehicle row.

    Returns:
        A tuple (stops, source) where source is e.g. 'gtfs_pattern',
            'gtfs_pattern_unresolved', 'gtfs_line' or 'none'.
    """
    operator, line = row.get('operator'), row.get('line')
    cands = gtfs.candidates(operator, line, row.get('origin_ref'), row.get('dest_ref'))
    if cands:
        best, resolved = tiebreak.choose((operator, row.get('bus_id')), journey_key(row),
                                         gtfs.generation, cands)
        if best['stops']:
            return best['stops'], 'gtfs_pattern' if resolved else 'gtfs_pattern_unresolved'
    found = gtfs.line_route(operator, line, row.get('direction'))
    if found:
        return found['stops'], 'gtfs_line'
    return [], 'none'


def find_last_stop(pings, stops):
    """Newest ping that sits within 100 m of a stop on this line.

    Args:
        pings: Pings, newest first, each with lat, lon and timestamp.
        stops: Stop dicts of the route.

    Returns:
        A tuple (stop, timestamp); (None, None) when no ping is near a stop.
    """
    for ping in pings:
        lat, lon = ping.get('lat'), ping.get('lon')
        if lat is None or lon is None:
            continue
        best = None
        for stop in stops:
            if stop.get('lat') is None:
                continue
            d = haversine_km(lat, lon, stop['lat'], stop['lon'])
            if d <= STOP_RADIUS_KM and (best is None or d < best[0]):
                best = (d, stop)
        if best:
            return best[1], ping.get('timestamp')
    return None, None


# --------------------------------------------------------------------------
# Bus routes
# --------------------------------------------------------------------------

# The feed moves every ~30 s, so a poll built a few seconds ago is as good as a
# new one. One build serves every caller inside the window (several tabs, a
# fast poller); the lock stops a burst of simultaneous misses each building it.
BUSES_TTL = 5
_buses_cache = {'at': 0.0, 'body': None}
_buses_lock = threading.Lock()


def _build_buses():
    """(body bytes, status): the /buses GeoJSON, or a 503 when QuestDB is down."""
    try:
        rows = live_buses()
    except Exception as exc:
        log_once('qdb-buses', f'questdb unavailable: {exc}')
        return None
    marts = get_marts()
    now_s = time.time()
    prefetch_timetable(rows)
    features = []
    for row in rows:
        if not position_is_live(row, now_s):
            continue
        props, _model, _pred = bus_properties(row, marts, now_s)
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [row.get('lon'), row.get('lat')]},
            "properties": props,
        })
    return jsonify({"type": "FeatureCollection", "features": features}).get_data()


@buses_blp.route('/buses')
@buses_blp.doc(
    summary='Every live bus, as GeoJSON',
    description='Rebuilt at most once every BUSES_TTL seconds; concurrent requests '
                'inside that window all get the same cached body. Not schema-validated '
                'per request -- see schemas.BusesResponseSchema and its own docstring '
                'for why: this is a pre-rendered cached string, and running it through '
                'marshmallow on every request would defeat the point of caching it.',
    responses={
        200: {'description': 'FeatureCollection of bus Point features.',
              'content': {'application/json': {'schema': schemas.BusesResponseSchema}}},
        503: {'description': 'No cached body yet and the upstream build failed.',
              'content': {'application/json': {'schema': schemas.BusesResponseSchema}}},
    })
def buses():
    """GET /buses: the live fleet as a cached GeoJSON FeatureCollection.

    Returns:
        The cached JSON response, or a 503 with an empty FeatureCollection when it
            cannot be built.
    """
    with _buses_lock:
        if _buses_cache['body'] is None or time.time() - _buses_cache['at'] >= BUSES_TTL:
            _buses_cache['body'] = _build_buses()     # failures are not cached
            _buses_cache['at'] = time.time()
        body = _buses_cache['body']
    if body is None:
        return jsonify({"type": "FeatureCollection", "features": []}), 503
    return app.response_class(body, mimetype='application/json')


@buses_blp.route('/bus/<bus_id>')
@buses_blp.arguments(schemas.BusDetailQuerySchema, location='query')
@buses_blp.response(200, schemas.BusDetailSchema)
@buses_blp.alt_response(
    400, schema=schemas.ApiErrorSchema, description="Invalid bus_id or operator."
)
@buses_blp.alt_response(
    404, schema=schemas.ApiErrorSchema, description="bus_id not currently live."
)
@buses_blp.alt_response(503, schema=schemas.ApiErrorSchema, description='QuestDB unavailable.')
def bus_detail(args, bus_id):
    """One vehicle.

    bus_id alone is not unique across operators, so an optional ?operator=<NOC> selects one
    namesake. Old clients send only bus_id and keep working: with namesakes and no operator the
    FRESHEST one is returned (deterministic, unlike the arbitrary first row this used to hand back)
    and the payload lists who else answers to that id in `same_bus_id`.

    Args:
        args: Validated query arguments; may carry "operator".
        bus_id: Bus identifier from the URL path.

    Returns:
        The bus detail dict, or a tuple of a JSON error and status 400 (invalid id),
            404 (not live) or 503 (upstream unavailable).
    """
    if not BUS_ID_RE.match(bus_id or ''):
        return jsonify({"error": "invalid bus_id"}), 400
    operator = args.get('operator') or None
    if operator is not None and not BUS_ID_RE.match(operator):
        return jsonify({"error": "invalid operator"}), 400

    try:
        rows = live_buses(bus_id, operator)
    except Exception as exc:
        log_once('qdb-bus', f'questdb unavailable: {exc}')
        return jsonify({"error": "upstream unavailable"}), 503
    if not rows:
        return jsonify({"error": "bus not live"}), 404

    row = max(rows, key=lambda r: r.get('timestamp') or '')
    marts = get_marts()
    now_s = time.time()
    props, model, predicted = bus_properties(row, marts, now_s)

    props.update({
        'lat': row.get('lat'),
        'lon': row.get('lon'),
        'recorded_at': iso_from_millis(row.get('recorded_at')) or row.get('timestamp'),
        'scheduled_arrival_iso': iso_from_millis(row.get('dest_aimed_arr')),
        'predicted_arrival_iso': iso_from_epoch_s(predicted),
        'model': {
            'slope_s_per_km': model['slope_s_per_km'],
            'intercept_s': model['intercept_s'],
            'r2': model['r2'],
            'n_obs': model['n_obs'],
            'source': model['source'],
        } if model else None,
        'last_stop': None,
        'next_stop': None,
    })
    if len(rows) > 1 and operator is None:
        # Namesakes: other vehicles that answer to this bus_id. Lets a client that
        # only knows bus_id see the ambiguity and re-ask with ?operator=.
        props['same_bus_id'] = [{'operator': r.get('operator'), 'line': r.get('line')}
                                for r in rows if r is not row]

    prefetch_timetable([row], sync_seed=True)
    stops, route_source = route_for(row)
    props['route_source'] = route_source if stops else None
    if stops:
        try:
            pings = bus_history(bus_id, row.get('operator'))
        except Exception as exc:
            log_once('qdb-history', f'questdb history unavailable: {exc}')
            pings = []
        stop, ping_ts = find_last_stop(pings, stops)
        if stop:
            props['last_stop'] = {
                'name': stop['name'], 'locality': stop['locality'], 'atco': stop['atco'],
                'time_iso': ping_ts, 'lat': stop['lat'], 'lon': stop['lon'],
            }
            nxt = None
            if stop['seq'] is not None:
                later = [s for s in stops if s['seq'] is not None and s['seq'] > stop['seq']]
                nxt = min(later, key=lambda s: s['seq']) if later else None
            if nxt:
                # Prefer the observed hop time between these two stops. The ETA
                # regression carries a whole-journey intercept of ~12 minutes,
                # which is meaningless over the few hundred metres to the next
                # stop; the stop sequence already knows how long that hop takes.
                eta_iso = None
                hop = None
                if (nxt.get('secs_from_origin') is not None
                        and stop.get('secs_from_origin') is not None):
                    hop = float(nxt['secs_from_origin']) - float(stop['secs_from_origin'])
                    # Adjacent stops often share a median time, which would put
                    # the next arrival at the moment the bus left the last one.
                    if hop < MIN_STOP_HOP_S or hop > MAX_REMAINING_S:
                        hop = None
                if hop is not None:
                    # Measure from when the bus actually left the last stop, but
                    # never hand back an arrival that has already happened.
                    left = epoch_from_qdb_timestamp(ping_ts) if ping_ts else None
                    eta_iso = iso_from_epoch_s(max(now_s, (left or now_s) + hop))
                elif model and row.get('lat') is not None and nxt.get('lat') is not None:
                    km = (haversine_km(row['lat'], row['lon'], nxt['lat'], nxt['lon'])
                          * ROUTE_DETOUR_FACTOR)
                    secs = max(0.0, (model['slope_s_per_km'] or 0.0) * km)
                    if km <= MAX_REMAINING_KM and secs <= MAX_REMAINING_S:
                        eta_iso = iso_from_epoch_s(now_s + secs)
                # ROADMAP.md 1.13.0: the SIRI-VM feed carries aimed times only
                # for the journey's origin and destination -- there is no
                # per-intermediate-stop schedule in it to compare against. A
                # pinned GTFS trip (gtfs.pin_trip, already computed inside
                # predict() above -- this is a cache hit, not a re-query) does
                # carry one, for the roughly half of non-TfL buses that pin.
                # Unpinned buses (all of TfL, and the rest of non-TfL) keep
                # getting null here, exactly as before.
                aimed_iso = iso_from_epoch_s(
                    pinned_stop_arrival(pinned_trip(row), nxt.get('atco')))
                props['next_stop'] = {
                    'name': nxt['name'], 'locality': nxt['locality'], 'atco': nxt['atco'],
                    'eta_iso': eta_iso,
                    'aimed_iso': aimed_iso,
                    'lat': nxt['lat'], 'lon': nxt['lon'],
                }

    return props


def road_snapped_geometry(stops):
    """Return [[lon, lat], ...] following real roads through the stops, or None.

    [[lon, lat], ...] following real roads through these stops in order,
    via the self-hosted OSRM car profile (overview=full for the detailed
    shape, not OSRM's default simplified one). None on any failure --
    unreachable OSRM, a stop pair with no drivable path, a timeout -- so the
    caller can fall back to the straight stop-to-stop line rather than
    breaking the map.

    Args:
        stops: Stop dicts in order, with lat and lon.

    Returns:
        List of [lon, lat] coordinates, or None on any failure.
    """
    coords = ';'.join('{:.6f},{:.6f}'.format(s['lon'], s['lat']) for s in stops)
    path = urllib.parse.quote(coords, safe=',;')
    url = f'{OSRM_URL}/route/v1/driving/{path}?overview=full&geometries=geojson&steps=false'
    try:
        with urllib.request.urlopen(url, timeout=OSRM_TIMEOUT_S) as resp:
            data = json.load(resp)
    except Exception as exc:
        log_once('osrm-route', f'OSRM unavailable, falling back to straight lines: {exc}')
        return None
    routes = data.get('routes') or []
    if data.get('code') != 'Ok' or not routes:
        return None
    return routes[0]['geometry']['coordinates']


def route_stops_for_line(operator, line, direction):
    """Return the stop sequence plus how it was resolved, for /api/route.

    Stop sequence plus how it was resolved, for /api/route:
    the timetable's primary pattern. Returns (stops, operator, direction, day_type, source); the
    day_type is always None (patterns are not day-specific) and is kept only so the response shape
    does not change for clients.

    Args:
        operator: Operator code (NOC); required, a Line number is only
            meaningful within one Operator.
        line: Published service number.
        direction: Requested direction, or None.

    Returns:
        A tuple (stops, operator, direction, day_type, source).
    """
    found = gtfs.line_route(operator, line, direction)
    if found:
        return (found['stops'], found['operator'], found['direction'], None,
                found['source'])
    return [], operator, direction, None, 'no_data'


@buses_blp.route('/route')
@buses_blp.arguments(schemas.RouteQuerySchema, location='query')
@buses_blp.response(200, schemas.RouteResponseSchema)
@buses_blp.alt_response(400, schema=schemas.ApiErrorSchema,
                         description='Invalid line, direction, day_type or operator, '
                                     'or operator missing.')
def route(args):
    """Return GeoJSON for drawing a line on the map.

    GeoJSON for drawing a line on the map:
    its stop sequence as a dotted LineString, the stops themselves, and the buses currently working
    it.

    `line` is user-controlled via the query string and is interpolated into
    nothing here -- stop lookup is entirely in-memory against the marts, and
    the live-bus filter compares in Python -- but it is still whitelisted
    up front, same discipline as bus_id, because it flows into the response
    unexamined otherwise.

    Args:
        args: Validated query arguments: line, direction, day_type, operator.

    Returns:
        The FeatureCollection dict, or a tuple of a JSON error and status 400 for an
            invalid parameter.
    """
    line = args.get('line', '')
    direction = args.get('direction') or None
    day = args.get('day_type') or None   # validated, then ignored
    operator = args.get('operator') or None
    if not LINE_RE.match(line):
        return jsonify({"error": "invalid line"}), 400
    if direction is not None and not DIRECTION_RE.match(direction):
        return jsonify({"error": "invalid direction"}), 400
    if day is not None and day not in DAY_TYPES:
        return jsonify({"error": "invalid day_type"}), 400
    if operator is None:
        return jsonify({"error": "operator is required"}), 400
    if not OPERATOR_RE.match(operator):
        return jsonify({"error": "invalid operator"}), 400

    marts = get_marts()
    now_s = time.time()

    stops, resolved_operator, resolved_direction, resolved_day, source = route_stops_for_line(
        operator, line, direction)

    features = []
    route_note = None
    if not stops:
        route_note = (f"no stop sequence known for line '{line}'; the timetable "
                       "has no such line (London has none), or it is not loaded")
    else:
        usable = [s for s in stops if s.get('lat') is not None and s.get('lon') is not None]
        truncated = len(usable) > MAX_ROUTE_STOPS
        usable = usable[:MAX_ROUTE_STOPS]

        gap_after = [i for i, (a, b) in enumerate(zip(usable, usable[1:]))
                     if haversine_km(a['lat'], a['lon'], b['lat'], b['lon']) > MERGED_ROUTE_HOP_KM]
        merged_suspect = bool(gap_after)

        # A merged, reused line number draws as several disconnected runs,
        # split at the implausible gaps, rather than one line spanning every
        # town that number has ever been seen in. Each run is still fair game
        # for road-snapping below -- riders only board at a stop, never on
        # the road between two, so the exact path through even a merged stop
        # list is safe to estimate. merged_suspect (not geometry_quality)
        # is what tells the map this stop sequence itself is untrusted.
        segments = []
        start = 0
        for i in gap_after:
            segments.append(usable[start:i + 1])
            start = i + 1
        segments.append(usable[start:])
        segments = [seg for seg in segments if len(seg) >= 2]

        for seg_i, seg in enumerate(segments):
            seg_coords = [[s['lon'], s['lat']] for s in seg]
            seg_quality = 'stop_to_stop_straight_lines'

            cache_key = (resolved_operator, line, resolved_direction, resolved_day, seg_i)
            cache = marts['route_geom']
            if cache_key not in cache:
                cache[cache_key] = road_snapped_geometry(seg)
            road_coords = cache[cache_key]
            if road_coords:
                seg_coords = road_coords
                seg_quality = 'road_snapped'

            features.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": seg_coords},
                "properties": {
                    "kind": "route", "line": line, "operator": resolved_operator,
                    "direction": resolved_direction, "day_type": resolved_day,
                    "n_stops": len(seg), "source": source,
                    "geometry_quality": seg_quality,
                    "merged_suspect": merged_suspect,
                    "truncated": truncated,
                },
            })
        for stop in usable:
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [stop['lon'], stop['lat']]},
                "properties": {
                    "kind": "stop", "atco": stop.get('atco'), "name": stop.get('name'),
                    "locality": stop.get('locality'), "seq": stop.get('seq'),
                    "median_secs_from_origin": stop.get('secs_from_origin'),
                },
            })
        if truncated:
            route_note = (f"line '{line}' resolved to more than {MAX_ROUTE_STOPS} stops and was "
                          "truncated; this is usually a reused service number "
                          "merging unrelated routes")

    try:
        wanted = [r for r in live_buses()
                  if r.get('line') == line
                  and not (direction and r.get('direction') and r.get('direction') != direction)
                  and position_is_live(r, now_s)]
        prefetch_timetable(wanted)
        for row in wanted:
            props, _model, _pred = bus_properties(row, marts, now_s)
            props['kind'] = 'bus'
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [row.get('lon'), row.get('lat')]},
                "properties": props,
            })
    except Exception as exc:
        log_once('qdb-route-buses', f'questdb unavailable for /route: {exc}')

    payload = {"type": "FeatureCollection", "features": features}
    if route_note:
        payload["properties"] = {"note": route_note}
    return payload


@search_blp.route('/search')
@search_blp.arguments(schemas.SearchQuerySchema, location='query')
@search_blp.response(200, schemas.SearchResponseSchema)
def search(args):
    """GET /search: localities, Lines and bus ids matching free text.

    Args:
        args: Validated query arguments; "q" is the search text.

    Returns:
        Dict with query, matches, line_refs and bus_ids; empty lists for under
            two normalised characters. `line_refs` names each matching live Line
            by Operator and number, sorted by line then operator: Lines the
            timetable has calling at a matched locality, plus live Lines whose
            number starts with the query. `bus_ids` are the live buses on those
            Lines. Rows with no Operator are skipped.
    """
    raw = args.get('q', '')
    norm = normalise_query(raw)
    empty = {"query": raw, "matches": [], "line_refs": [], "bus_ids": []}
    if len(norm) < 2:
        return empty

    marts = get_marts()
    seen = set()
    matches = []
    for test in (lambda n: n == norm, lambda n: n.startswith(norm), lambda n: norm in n):
        for loc in marts['localities']:
            n = loc.get('locality_norm') or ''
            if n in seen or not test(n):
                continue
            seen.add(n)
            matches.append({
                'locality': loc.get('locality'), 'locality_norm': n,
                'lat': loc.get('lat'), 'lon': loc.get('lon'),
                'n_stops': loc.get('n_stops'),
            })
            if len(matches) >= 8:
                break
        if len(matches) >= 8:
            break

    # Lines are (operator, line) pairs throughout: a number alone would match
    # every Operator's Line with that number.
    wanted = set()
    timetable = gtfs.line_localities([m['locality_norm'] for m in matches])
    for m in matches:
        wanted |= timetable.get(m['locality_norm'], set())

    live = []
    try:
        live = live_buses()
    except Exception as exc:
        log_once('qdb-search', f'questdb unavailable for search: {exc}')
    live_pairs = {(r['operator'], r['line']) for r in live
                  if r.get('operator') and r.get('line')}

    # A rider searching a service number (e.g. "X93") has no locality in
    # mind at all -- the locality loop above never fires for that query, so
    # match live line codes directly too, independent of it.
    query_upper = raw.strip().upper()
    if query_upper:
        wanted |= {(op, ln) for op, ln in live_pairs if ln.upper().startswith(query_upper)}

    wanted &= live_pairs
    bus_ids = sorted({r['bus_id'] for r in live
                      if (r.get('operator'), r.get('line')) in wanted})
    line_refs = [{"operator": op, "line": ln}
                 for ln, op in sorted((ln, op) for op, ln in wanted)]

    return {"query": raw, "matches": matches, "line_refs": line_refs, "bus_ids": bus_ids}


# The marts are rebuilt by a nightly dbt/build.sh. Never assume they are fresh:
# report the age and flag it past a week, but keep serving predictions either
# way -- a stale regression beats no regression.
STALE_AFTER_HOURS = 7 * 24


def marts_age_hours(marts):
    """Age of the marts build in hours.

    Args:
        marts: Marts dict from get_marts().

    Returns:
        Hours since built_at rounded to two places, or None when unknown.
    """
    if not marts.get('built_at'):
        return None
    built = epoch_from_qdb_timestamp(marts['built_at'])
    if built is None:
        return None
    return round(max(0.0, time.time() - built) / 3600.0, 2)


MARTS_NOTES = {
    MARTS_LOCKED: ('marts file at {path} is LOCKED by a writer -- a rebuild is in '
                   'progress. Transient, and not the same thing as a missing file.'),
    MARTS_MISSING: 'no marts file at {path}; predictions disabled',
    MARTS_UNREADABLE: 'marts at {path} could not be read; predictions disabled',
    MARTS_NO_DRIVER: 'duckdb driver not installed; predictions disabled',
}


@system_blp.route('/model-info')
@system_blp.response(200, schemas.ModelInfoResponseSchema)
def model_info():
    """GET /model-info: freshness and state of the dbt marts.

    Returns:
        Dict describing the marts state, age and staleness.
    """
    marts = get_marts()
    age = marts_age_hours(marts)
    reload_state = marts.get('reload_state')
    if not marts['ok']:
        note = MARTS_NOTES.get(marts.get('state'),
                               'marts unavailable at {path}').format(path=MARTS_PATH)
        if marts.get('error'):
            note += ' ({})'.format(marts['error'])
    elif reload_state:
        # Serving the previous load because the newest one could not be read.
        note = ('serving the last good marts: the refresh failed ({}{}). '
                'Predictions continue from data built at {}.'.format(reload_state,
                   ': ' + marts['reload_error'] if marts.get('reload_error') else '',
                   marts['built_at']))
    elif not marts['n_models']:
        note = 'eta_models missing or empty; predictions disabled'
    elif age is not None and age > STALE_AFTER_HOURS:
        note = 'marts are %.1f days old; still serving predictions' % (age / 24.0)
    elif marts['day_types'] == ['*']:
        note = ('marts carry no day_type breakdown yet; every lookup resolves at '
                'the day-agnostic grain')
    else:
        note = None
    return {
        "built_at": marts['built_at'],
        "n_models": marts['n_models'],
        "duckdb": bool(marts['ok']),
        "day_types": marts['day_types'],
        # 'ok' | 'locked' | 'missing' | 'unreadable' | 'no_driver'. A locked
        # file is a rebuild in flight and must not read as a missing one.
        "marts_state": marts.get('state'),
        "refresh_failed": reload_state,
        "age_hours": age,
        "stale": bool(age is not None and age > STALE_AFTER_HOURS) or not marts['n_models'],
        "note": note,
    }


# 1.5.0's Android dashboard screen deliberately does not query QuestDB or
# Grafana directly -- it goes through here instead, reusing the exact SQL
# 1.4.0's Grafana panels already run, so there is one API surface for every
# client (web, Grafana, phone) rather than the phone learning QuestDB's wire
# protocol just to draw the same numbers a second way.

# A Line needs this many journeys to be ranked among the worst, so a school
# route run a handful of times is not ranked on a handful of journeys.
WORST_LINES_MIN_JOURNEYS = 50


@system_blp.route('/metrics/summary')
@system_blp.response(200, schemas.MetricsSummaryResponseSchema)
def metrics_summary():
    """The five headline numbers from the dashboard's top row.

    Each is its own qdb_exec call and fails independently -- a QuestDB hiccup on one query
    shouldn't blank out the four that would have worked, the same reasoning bus_detail() already
    applies to last_stop/next_stop.

    Returns:
        Dict of the five headline numbers (each may be null), independently of each
            other.
    """
    def scalar(sql, key):
        try:
            rows = qdb_rows(sql)
            return rows[0].get(key) if rows else None
        except Exception as exc:
            log_once(f'qdb-metrics-{key}', f'metrics query failed for {key}: {exc}')
            return None

    return {
        "feed_age_s": scalar(
            "select datediff('s', max(timestamp), now()) as v from bus_positions", 'v'),
        "buses_tracked_5m": scalar(
            "select count_distinct(bus_id) as v from bus_positions "
            "where timestamp > dateadd('m', -5, now())", 'v'),
        "positions_1h": scalar(
            "select count() as v from bus_positions "
            "where timestamp > dateadd('h', -1, now())", 'v'),
        "hours_since_build": scalar(
            "select datediff('h', max(timestamp), now()) as v from dbt_build_runs", 'v'),
        "dq_issues_last_build": scalar(
            "select last(tests_failed) + last(tests_warned) as v from dbt_build_runs", 'v'),
    }


@system_blp.route('/metrics/punctuality')
@system_blp.response(200, schemas.MetricsPunctualityResponseSchema)
@system_blp.alt_response(503, schema=schemas.ApiErrorSchema, description='QuestDB unavailable.')
def metrics_punctuality():
    """Return system-wide punctuality, ETA model fit and the worst lines.

    System-wide on-time %, delay and ETA model fit, plus the worst Lines
    table -- read from the rows dbt/publish_punctuality_summary.py writes into
    QuestDB, with the same queries the dashboard's 'Punctuality & ETA models'
    row runs. The system figures are the one row dbt took over every journey
    at once; each worst-lines entry is one Line (operator, line) whose
    on-time count, median and p90 dbt took over its own journeys.

    Returns:
        Dict with system, model_fit and worst_lines, or a tuple of a JSON error and
            status 503 when QuestDB is unavailable.
    """
    try:
        system = qdb_rows(
            "select 100.0*on_time_journeys/n_journeys as pct_on_time, median_delay_s "
            "from system_punctuality_summary "
            "where timestamp=(select max(timestamp) from system_punctuality_summary)"
        )
        model = qdb_rows(
            "select avg_r2, pct_weak_fit, avg_speed_kmh, n_models from eta_model_summary "
            "where timestamp=(select max(timestamp) from eta_model_summary)"
        )
        worst_lines = qdb_rows(
            "select operator, line, n_journeys, "
            "100.0*on_time_journeys/n_journeys as pct_on_time, "
            "median_delay_s, p90_delay_s from line_punctuality_summary "
            "where timestamp=(select max(timestamp) from line_punctuality_summary) "
            f"and n_journeys>={WORST_LINES_MIN_JOURNEYS} "
            "order by median_delay_s desc limit 25"
        )
    except Exception as exc:
        log_once('qdb-punctuality', f'punctuality metrics unavailable: {exc}')
        return jsonify({"error": "upstream unavailable"}), 503

    return {
        "system": system[0] if system else None,
        "model_fit": model[0] if model else None,
        "worst_lines": worst_lines,
    }


api.register_blueprint(buses_blp)
api.register_blueprint(search_blp)
api.register_blueprint(system_blp)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
