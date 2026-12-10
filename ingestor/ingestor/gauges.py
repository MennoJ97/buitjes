"""Rain gauges: a second reference, independent of the radar.

Everything else in verification measures against KNMI's real-time radar, and so
does the plausibility guard. On 2026-12-09 that radar showed shallow winter
showers at a fraction of their strength: the few gauges that caught rain that
evening measured 2-5x what the radar saw there, and KNMI's ensemble, refused
for being 7x wetter than the radar, was closer to the gauges than the radar
was. A reference that can be that far off needs checking itself, so this module
keeps the radar, the published map and KNMI's raw ensemble honest against the
automatic weather stations' rain gauges.

KNMI publishes every station's gauge every 10 minutes (dataset
``10-minute-in-situ-meteorological-observations``, variable ``rg``: the mean
rate over the 10 minutes ending at the file's time, in mm/h). About 30 of them
sit inside the published domain. That is a thin sample - a shower can fall
between them all - so these numbers mean something summed over days, not per
cycle. The sums are kept the way ``field_scores`` keeps them, so any window
adds up correctly.

Three things are compared with the gauges, all as the 10-minute mean over the
same window, at the station's output pixel:

* ``radar``: the two observed 5-minute frames inside the window. This is the
  check on the reference itself.
* ``published``: what the map showed, from the cycle's own frames, to +120 min.
  Primary or stand-in, as ``cycles.fallback`` says.
* ``knmi``: KNMI's ensemble mean straight from the file, to +60 min, taken when
  the guard looks at a cycle - so a cycle the guard *refused* is scored too.
  That is the question the guard cannot answer by itself: whether what it threw
  away was better than what replaced it.

A forecast cannot wait for its gauges in memory (they arrive 10-20 minutes
after the window, the forecast frames may be pruned by then, and a refused
cycle has no frames at all), so its values at the stations are parked in
``gauge_pending`` and scored once the gauge file for that window is in. Each
pending row is a few hundred bytes and is deleted when scored; anything whose
gauges never came is dropped after PENDING_KEEP_SECONDS.

Read it back with ``python -m ingestor.verify --gauges``.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing

import numpy as np

from .encode import DRY_THRESHOLD_MM_H, decode_frame

log = logging.getLogger('ingestor.gauges')

DATASET = '10-minute-in-situ-meteorological-observations'
VERSION = '1.0'
VARIABLE = 'rg'

#: Gauge windows are 10 minutes, ending on the file's time.
WINDOW_SECONDS = 600
#: How far ahead a forecast is compared, in minutes: the published map to two
#: hours, KNMI's raw file to one. Past that the question is forecast skill,
#: which the radar scores far more densely.
PUBLISHED_MAX_LEAD = 120
KNMI_MAX_LEAD = 60


def gauge_windows(reference_time: int, max_lead_min: int) -> list[int]:
    """The gauge windows (their end times) a cycle can be compared over.

    Gauge windows end on whole 10 minutes; cycles come every 5, so half of them
    start on :x5. Their windows are then 15, 25 ... minutes ahead, not 10, 20:
    counting leads from the reference time would ask for gauges at :x5, which
    never come.
    """
    first = -(-(reference_time + WINDOW_SECONDS) // WINDOW_SECONDS) * WINDOW_SECONDS
    return list(range(first, reference_time + max_lead_min * 60 + 1, WINDOW_SECONDS))
#: A gauge file normally lands about 5 minutes after its window closes; asking
#: earlier only spends a request on the same newest file.
FETCH_DELAY_SECONDS = 300
#: How many missing windows to fetch in one pass (after a restart, say).
MAX_FETCH = 3
#: How long a forecast waits for its gauges before it is given up on.
PENDING_KEEP_SECONDS = 4 * 3600
#: Wet at a gauge, for the hit/miss counts: the map's lowest colour.
WET_MM_H = 0.1

SCHEMA = """
CREATE TABLE IF NOT EXISTS gauge_stations (
    station TEXT PRIMARY KEY,
    name    TEXT,
    lat     REAL NOT NULL,
    lon     REAL NOT NULL
) WITHOUT ROWID;

-- One row per station and window. Rates in hundredths of a mm/h, like the
-- point tables. radar is NULL until both radar frames of the window are scored
-- in, and stays NULL if the radar did not measure that pixel.
CREATE TABLE IF NOT EXISTS gauge_observed (
    station    TEXT NOT NULL,
    valid_time INTEGER NOT NULL,   -- end of the 10-minute window
    gauge      INTEGER NOT NULL,
    radar      INTEGER,
    PRIMARY KEY (station, valid_time)
) WITHOUT ROWID;

-- A forecast's values at the stations, waiting for that window's gauges.
CREATE TABLE IF NOT EXISTS gauge_pending (
    kind           TEXT NOT NULL,     -- 'published' or 'knmi'
    reference_time INTEGER NOT NULL,
    valid_time     INTEGER NOT NULL,
    grid           TEXT NOT NULL,     -- the output grid the pixels were read on
    vals           TEXT NOT NULL,     -- JSON {station: centi mm/h}
    PRIMARY KEY (kind, reference_time, valid_time)
) WITHOUT ROWID;

-- Sums, so any window of rows adds up: bias is sum_value / sum_gauge.
-- kind 'radar' has reference_time = valid_time and lead_min 0.
CREATE TABLE IF NOT EXISTS gauge_scores (
    kind           TEXT NOT NULL,
    reference_time INTEGER NOT NULL,
    lead_min       INTEGER NOT NULL,
    gauges         INTEGER NOT NULL,  -- stations compared
    sum_gauge      REAL NOT NULL,     -- mm/h
    sum_value      REAL NOT NULL,
    sum_abs_error  REAL NOT NULL,
    hits INTEGER NOT NULL, misses INTEGER NOT NULL, false_alarms INTEGER NOT NULL,
    PRIMARY KEY (kind, reference_time, lead_min)
) WITHOUT ROWID;

-- Every verdict of the plausibility guard, so that refusals can be judged
-- afterwards against the gauges rather than against the radar that made them.
CREATE TABLE IF NOT EXISTS guard_checks (
    reference_time INTEGER PRIMARY KEY,
    checked_at     INTEGER NOT NULL,
    ratio          REAL,              -- first step / radar; NULL when not judged
    verdict        TEXT NOT NULL,     -- passed, drifted, refused, unjudged
    detail         TEXT
) WITHOUT ROWID;
"""


def enabled(config) -> bool:
    return bool(getattr(config, 'verify_dir', '')) and bool(getattr(config, 'gauges', 1))


def connect(config) -> sqlite3.Connection:
    from .verify import connect as verify_connect  # late: verify imports nothing of this
    db = verify_connect(config.verify_dir)
    db.executescript(SCHEMA)
    return db


def time_from_filename(name: str) -> int | None:
    match = re.search(r'(\d{12})\.nc$', name)
    if not match:
        return None
    return calendar.timegm(time.strptime(match.group(1), '%Y%m%d%H%M'))


def _centi(value) -> int | None:
    if value is None or not np.isfinite(value):
        return None
    return int(round(float(value) * 100))


# ------------------------------------------------------------------ reading


def read_gauge_file(path: str) -> list[tuple[str, str, float, float, float]]:
    """``(station, name, lat, lon, mm/h)`` for every station with a reading."""
    import h5py

    def text(values):
        return [v.decode().strip() if isinstance(v, bytes) else str(v).strip()
                for v in np.asarray(values).ravel()]

    with h5py.File(path, 'r') as handle:
        rain = handle[VARIABLE]
        units = rain.attrs.get('units', b'')
        units = units.decode() if isinstance(units, bytes) else str(units)
        if units.strip() != 'mm/h':
            # Same lesson as the blend file: a unit that changes silently is
            # worse than no gauges at all, since it would fail the radar.
            raise ValueError(f'gauge variable {VARIABLE} is in {units!r}, not mm/h')
        values = np.asarray(rain[:], dtype=np.float64).ravel()
        fill = rain.attrs.get('_FillValue')
        if fill is not None:
            values[values == np.asarray(fill).ravel()[0]] = np.nan
        stations = text(handle['station'][:])
        names = text(handle['stationname'][:]) if 'stationname' in handle else stations
        lat = np.asarray(handle['lat'][:], dtype=np.float64).ravel()
        lon = np.asarray(handle['lon'][:], dtype=np.float64).ravel()
    if not (len(values) == len(stations) == len(lat) == len(lon)):
        raise ValueError('gauge file: station, lat, lon and rg differ in length')
    return [(s, n, float(la), float(lo), float(v))
            for s, n, la, lo, v in zip(stations, names, lat, lon, values)
            if np.isfinite(v) and v >= 0 and np.isfinite(la) and np.isfinite(lo)]


def station_pixels(db, grid) -> dict[str, tuple[int, int]]:
    """Each known station's output pixel, for the stations inside the grid."""
    pixels = {}
    for station, lat, lon in db.execute('SELECT station, lat, lon FROM gauge_stations'):
        pixel = grid.pixel_for(lon, lat)
        if pixel is not None:
            pixels[station] = pixel
    return pixels


def sample(field, pixels, measured=None) -> dict[str, int]:
    """``{station: centi mm/h}`` from one mm/h field, skipping unmeasured pixels."""
    out = {}
    for station, (row, column) in pixels.items():
        if measured is not None and not measured[row, column]:
            continue
        value = _centi(field[row, column])
        if value is not None:
            out[station] = value
    return out


# ------------------------------------------------------------------ remembering


def _park(config, kind, reference, series, grid):
    """Store ``{valid_time: {station: centi}}`` until the gauges arrive."""
    rows = [(kind, int(reference), int(valid), grid.signature(), json.dumps(values))
            for valid, values in series.items() if values]
    if not rows:
        return 0
    with closing(connect(config)) as db, db:
        db.executemany('INSERT OR REPLACE INTO gauge_pending VALUES (?, ?, ?, ?, ?)', rows)
    return len(rows)


def remember_published(config, grid, reference_time: int, names) -> None:
    """Park what a just-built cycle's frames say at the stations.

    Called right after the cycle's frames are written, while all of them are
    certainly on disk. Each window is the mean of the two 5-minute frames in
    it; past +120 min the frames are 10 minutes apart and only one would be
    there, which is why the published leads stop at 120. Never raises: this is
    a side record, and the cycle is already built.
    """
    if not enabled(config):
        return
    try:
        with closing(connect(config)) as db:
            pixels = station_pixels(db, grid)
        if not pixels:
            return  # no gauge file read yet; the stations are not known
        series = {}
        for valid in gauge_windows(reference_time, PUBLISHED_MAX_LEAD):
            fields = []
            for step in (valid - 300, valid):
                path = os.path.join(config.frame_dir, names.forecast(reference_time, step))
                if not os.path.exists(path):
                    break
                with open(path, 'rb') as handle:
                    fields.append(decode_frame(handle.read(), config.max_precip)[0])
            if len(fields) == 2:
                series[valid] = sample((fields[0] + fields[1]) / 2.0, pixels)
        _park(config, 'published', reference_time, series, grid)
    except Exception as error:  # noqa: BLE001 - a side record must not cost a cycle
        log.warning('gauges: could not record cycle %d (%s)', reference_time, error)


def remember_knmi(config, source, resampler) -> None:
    """Park KNMI's raw ensemble mean at the stations, to +60 min.

    Read straight from the file, the way the guard reads it, and called whether
    the guard passed the cycle or not. Never raises.
    """
    if not enabled(config):
        return
    try:
        grid = resampler.target
        with closing(connect(config)) as db:
            pixels = station_pixels(db, grid)
        if not pixels:
            return
        reference = int(source.reference_time)
        index = {int(t): i for i, t in enumerate(source.valid_times)}
        series = {}
        cache = {}

        def step_field(valid):
            if valid not in cache:
                mean = resampler.crop(source.members(index[valid])).mean(axis=0)
                field = np.asarray(resampler(mean), dtype=np.float64)
                cache[valid] = np.where(field >= DRY_THRESHOLD_MM_H,
                                        np.minimum(field, config.max_precip), 0.0)
            return cache[valid]

        for valid in gauge_windows(reference, KNMI_MAX_LEAD):
            if valid in index and valid - 300 in index:
                series[valid] = sample((step_field(valid - 300) + step_field(valid)) / 2.0,
                                       pixels)
        _park(config, 'knmi', reference, series, grid)
    except Exception as error:  # noqa: BLE001
        log.warning('gauges: could not record KNMI cycle %s (%s)',
                    getattr(source, 'reference_time', '?'), error)


def record_guard(config, reference_time: int, verdict: str, ratio=None, detail=None) -> None:
    """One guard verdict. Never raises.

    Kept whenever there is a verification store, gauges or not: the guard reads
    its last passed ratio back from here (:func:`last_passed_ratio`).
    """
    if not getattr(config, 'verify_dir', ''):
        return
    try:
        with closing(connect(config)) as db, db:
            db.execute('INSERT OR REPLACE INTO guard_checks VALUES (?, ?, ?, ?, ?)',
                       (int(reference_time), int(time.time()),
                        None if ratio is None else float(ratio), verdict, detail))
    except sqlite3.Error as error:
        log.warning('gauges: could not record the guard verdict (%s)', error)


def last_passed_ratio(config, reference_time: int, within: int = 3600):
    """The ratio of the newest cycle the guard let through, from the last hour.

    What :func:`ingestor.plausibility.judge` measures a drift against: passed
    or drifted, never refused. Needs only the verification store, not the
    gauges - the guard's memory should not depend on whether gauges are on.
    None when there is none, or nowhere to keep it. Never raises.
    """
    if not getattr(config, 'verify_dir', ''):
        return None
    try:
        with closing(connect(config)) as db:
            row = db.execute(
                'SELECT ratio FROM guard_checks WHERE reference_time < ? '
                'AND reference_time >= ? AND ratio IS NOT NULL '
                "AND verdict IN ('passed', 'drifted') "
                'ORDER BY reference_time DESC LIMIT 1',
                (int(reference_time), int(reference_time) - within)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


# ------------------------------------------------------------------ the pass


def update(client, config, grid, names, observed_times, now: float | None = None) -> None:
    """Fetch new gauge files, fill in the radar, score what can be scored.

    Run on every poll; cheap when there is nothing to do. Never raises except
    for :class:`~ingestor.knmi.RateLimited`, which the loop's back-off needs.
    """
    if not enabled(config) or grid is None:
        return
    from .knmi import RateLimited
    now = time.time() if now is None else now
    try:
        fetch_new(client, config, now)
    except RateLimited:
        raise
    except Exception as error:  # noqa: BLE001 - KNMI hiccup; next pass tries again
        log.warning('gauges: could not fetch gauge readings (%s)', error)
    try:
        with closing(connect(config)) as db:
            fill_radar(db, config, grid, names, observed_times)
            score(db, grid)
            with db:
                db.execute('DELETE FROM gauge_pending WHERE valid_time < ?',
                           (int(now) - PENDING_KEEP_SECONDS,))
    except (sqlite3.Error, OSError, ValueError) as error:
        log.warning('gauges: scoring stopped (%s)', error)


def fetch_new(client, config, now: float) -> int:
    """Download gauge files for windows not yet on record. Returns how many."""
    with closing(connect(config)) as db:
        newest = db.execute('SELECT MAX(valid_time) FROM gauge_observed').fetchone()[0]
    # Nothing new can exist yet: the next window has not closed plus the delay.
    if newest is not None and now < newest + WINDOW_SECONDS + FETCH_DELAY_SECONDS:
        return 0
    names = client.newest_filenames(DATASET, VERSION, MAX_FETCH)
    wanted = sorted((t, n) for n in names
                    if (t := time_from_filename(n)) is not None
                    and (newest is None or t > newest))
    fetched = 0
    for valid, name in wanted:
        with tempfile.TemporaryDirectory() as scratch:
            path = client.download(DATASET, VERSION, name, os.path.join(scratch, name))
            readings = read_gauge_file(path)
        with closing(connect(config)) as db, db:
            db.executemany('INSERT OR REPLACE INTO gauge_stations VALUES (?, ?, ?, ?)',
                           [(s, n, la, lo) for s, n, la, lo, _ in readings])
            db.executemany(
                'INSERT OR IGNORE INTO gauge_observed (station, valid_time, gauge) '
                'VALUES (?, ?, ?)',
                [(s, valid, _centi(v)) for s, _, _, _, v in readings])
        fetched += 1
        wet = sum(1 for *_, v in readings if v >= WET_MM_H)
        log.info('gauges: %s, %d stations, %d wet', name, len(readings), wet)
    return fetched


def fill_radar(db, config, grid, names, observed_times) -> int:
    """Set ``radar`` on gauge rows whose two radar frames are both on disk."""
    observed = set(observed_times)
    windows = [t for (t,) in db.execute(
        'SELECT DISTINCT valid_time FROM gauge_observed WHERE radar IS NULL '
        'AND valid_time >= ?', (min(observed, default=0),))
        if t in observed and t - 300 in observed]
    if not windows:
        return 0
    pixels = station_pixels(db, grid)
    filled = 0
    for valid in windows:
        fields, seen = [], None
        for step in (valid - 300, valid):
            with open(os.path.join(config.frame_dir, names.observed(step)), 'rb') as handle:
                values, measured = decode_frame(handle.read(), config.max_precip)
            if values.shape != (grid.height, grid.width):
                break
            fields.append(values)
            seen = measured if seen is None else (seen & measured)
        if len(fields) != 2:
            continue
        radar = sample((fields[0] + fields[1]) / 2.0, pixels, seen)
        with db:
            # -1 marks "radar did not see it", so the window is not retried.
            for station in pixels:
                db.execute('UPDATE gauge_observed SET radar = ? WHERE station = ? '
                           'AND valid_time = ?', (radar.get(station, -1), station, valid))
            gauges = dict(db.execute(
                'SELECT station, gauge FROM gauge_observed WHERE valid_time = ?', (valid,)))
            row = score_values(gauges, radar)
            if row is not None:
                db.execute('INSERT OR REPLACE INTO gauge_scores VALUES '
                           '(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', ('radar', valid, 0, *row))
        filled += 1
    return filled


def score_values(gauges: dict, values: dict):
    """The sum columns for one comparison, or None when no station is shared."""
    shared = [s for s in values if s in gauges and gauges[s] is not None]
    if not shared:
        return None
    g = np.array([gauges[s] for s in shared], dtype=np.float64) / 100.0
    v = np.array([values[s] for s in shared], dtype=np.float64) / 100.0
    wet_g, wet_v = g >= WET_MM_H, v >= WET_MM_H
    hits = int(np.count_nonzero(wet_g & wet_v))
    return (len(shared), float(g.sum()), float(v.sum()), float(np.abs(v - g).sum()),
            hits, int(np.count_nonzero(wet_g)) - hits, int(np.count_nonzero(wet_v)) - hits)


def score(db, grid) -> int:
    """Score every parked forecast whose gauges are in. Returns how many."""
    signature = grid.signature()
    have = {t for (t,) in db.execute('SELECT DISTINCT valid_time FROM gauge_observed')}
    todo = [row for row in db.execute(
        'SELECT kind, reference_time, valid_time, grid, vals FROM gauge_pending')
        if row[2] in have]
    scored = 0
    for kind, reference, valid, grid_signature, values in todo:
        with db:
            db.execute('DELETE FROM gauge_pending WHERE kind = ? AND reference_time = ? '
                       'AND valid_time = ?', (kind, reference, valid))
            if grid_signature != signature:
                continue  # read on another grid; the stations' pixels differ
            gauges = dict(db.execute(
                'SELECT station, gauge FROM gauge_observed WHERE valid_time = ?', (valid,)))
            row = score_values(gauges, json.loads(values))
            if row is not None:
                db.execute('INSERT OR REPLACE INTO gauge_scores VALUES '
                           '(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           (kind, reference, (valid - reference) // 60, *row))
                scored += 1
    return scored


# ------------------------------------------------------------------ report


def report(db, start: int, end: int, out) -> None:
    """Gauge section of ``python -m ingestor.verify``."""
    db.executescript(SCHEMA)

    def line(label, n, sum_g, sum_v, mae, hits, misses, fa, wet_gauges):
        bias = f'{sum_v / sum_g:5.2f}' if sum_g else '   - '
        pod = f'{hits / (hits + misses):4.2f}' if hits + misses else '  - '
        far = f'{fa / (hits + fa):4.2f}' if hits + fa else '  - '
        out.write(f'  {label:<26} {n:7d} {wet_gauges:6d} {sum_g:8.1f} {sum_v:8.1f} '
                  f'{bias}  {pod}  {far}  {mae / n if n else 0:6.3f}\n')

    out.write('\nRain gauges (10-minute means at station pixels; bias = value / gauge)\n')
    out.write(f'  {"":<26} {"pairs":>7} {"wet":>6} {"gauge":>8} {"value":>8} '
              f'{"bias":>5}  {"POD":>4}  {"FAR":>4}  {"MAE":>6}\n')
    sums = ('COUNT(*), SUM(s.gauges), SUM(s.sum_gauge), SUM(s.sum_value), '
            'SUM(s.sum_abs_error), SUM(s.hits), SUM(s.misses), SUM(s.false_alarms), '
            'SUM(s.hits + s.misses)')
    row = db.execute(f'SELECT {sums} FROM gauge_scores s WHERE s.kind = \'radar\' '
                     'AND s.reference_time BETWEEN ? AND ?', (start, end)).fetchone()
    if row[0]:
        line('radar', *row[1:])
    groups = [
        ('published primary', "s.kind = 'published' AND c.fallback = 0"),
        ('published stand-in', "s.kind = 'published' AND c.fallback = 1"),
        ('knmi raw, guard passed', "s.kind = 'knmi' AND g.verdict = 'passed'"),
        ('knmi raw, passed on drift', "s.kind = 'knmi' AND g.verdict = 'drifted'"),
        ('knmi raw, guard refused', "s.kind = 'knmi' AND g.verdict = 'refused'"),
    ]
    for label, where in groups:
        for lead_low, lead_high in ((10, 30), (40, 60), (70, 120)):
            row = db.execute(
                f'SELECT {sums} FROM gauge_scores s '
                'LEFT JOIN cycles c USING (reference_time) '
                'LEFT JOIN guard_checks g USING (reference_time) '
                f'WHERE {where} AND s.reference_time BETWEEN ? AND ? '
                'AND s.lead_min BETWEEN ? AND ?',
                (start, end, lead_low, lead_high)).fetchone()
            if row[0]:
                line(f'{label} +{lead_low}-{lead_high}', *row[1:])
    verdicts = db.execute(
        'SELECT verdict, COUNT(*), MIN(ratio), MAX(ratio) FROM guard_checks '
        'WHERE reference_time BETWEEN ? AND ? GROUP BY verdict', (start, end)).fetchall()
    if verdicts:
        out.write('  guard: ' + ', '.join(
            f'{v} {n}' + (f' ({lo:.2f}-{hi:.2f}x)' if lo is not None else '')
            for v, n, lo, hi in verdicts) + '\n')


# ------------------------------------------------------------------ accuracy page

#: The map's leads are grouped into 10-minute buckets for the page. A cycle on
#: :x5 is compared at +15, +25 ...; those count with the next bucket up, so
#: "+20 min" on the page means "15 to 20 minutes ahead".
PAGE_BUCKET_MIN = 10

_SUMS = ('COUNT(*), COALESCE(SUM(s.gauges), 0), COALESCE(SUM(s.sum_gauge), 0), '
         'COALESCE(SUM(s.sum_value), 0), COALESCE(SUM(s.sum_abs_error), 0), '
         'COALESCE(SUM(s.hits), 0), COALESCE(SUM(s.misses), 0), '
         'COALESCE(SUM(s.false_alarms), 0)')


def page_metrics(rows, pairs, sum_gauge, sum_value, abs_error, hits, misses, false_alarms):
    """The page's numbers for summed gauge rows; None where undefined."""
    def ratio(top, bottom):
        return round(top / bottom, 4) if bottom else None
    return {
        'pairs': int(pairs),
        'wet': int(hits + misses),
        # The sums behind bias, so the page can add buckets up correctly.
        'sum_gauge': round(float(sum_gauge), 2),
        'sum_value': round(float(sum_value), 2),
        # Rain amount, not area: summed rate over the gauges, forecast / gauge.
        'bias': ratio(sum_value, sum_gauge),
        'pod': ratio(hits, hits + misses),
        'far': ratio(false_alarms, hits + false_alarms),
        'csi': ratio(hits, hits + misses + false_alarms),
        'mae': ratio(abs_error, pairs),
    }


def summary(db, since: int, daily_since: int) -> dict | None:
    """The gauge block of ``accuracy.json``, or None with nothing to show.

    The radar against the gauges, and the published primary by lead time - the
    same product the rest of the page scores; the stand-in is left out there,
    so it is left out here. Days are local dates, like the page's other daily
    chart. Read-only: a database from before the gauge tables simply has none.
    """
    try:
        radar = db.execute(
            f"SELECT {_SUMS} FROM gauge_scores s WHERE s.kind = 'radar' "
            'AND s.reference_time >= ?', (since,)).fetchone()
        if not radar[0]:
            return None
        leads = db.execute(
            f'SELECT ((s.lead_min + {PAGE_BUCKET_MIN - 1}) / {PAGE_BUCKET_MIN}) '
            f'* {PAGE_BUCKET_MIN} AS bucket, {_SUMS} FROM gauge_scores s '
            'JOIN cycles c USING (reference_time) '
            "WHERE s.kind = 'published' AND c.fallback = 0 AND s.reference_time >= ? "
            'GROUP BY bucket ORDER BY bucket', (since,)).fetchall()
        day = "strftime('%Y-%m-%d', s.reference_time + s.lead_min * 60, 'unixepoch', 'localtime')"
        radar_days = {row[0]: row[1:] for row in db.execute(
            f"SELECT {day}, {_SUMS} FROM gauge_scores s WHERE s.kind = 'radar' "
            'AND s.reference_time >= ? GROUP BY 1', (daily_since,))}
        map_days = {row[0]: row[1:] for row in db.execute(
            f'SELECT {day}, {_SUMS} FROM gauge_scores s JOIN cycles c USING (reference_time) '
            "WHERE s.kind = 'published' AND c.fallback = 0 AND s.lead_min <= 60 "
            'AND s.reference_time >= ? GROUP BY 1', (daily_since,))}
        stations = db.execute('SELECT COUNT(DISTINCT station) FROM gauge_observed '
                              'WHERE valid_time >= ? AND radar IS NOT NULL AND radar >= 0',
                              (since,)).fetchone()[0]
        first = db.execute("SELECT MIN(reference_time) FROM gauge_scores WHERE kind = 'radar'"
                           ).fetchone()[0]
    except sqlite3.OperationalError:
        return None  # no gauge tables in this database
    return {
        'from': first,
        'stations': stations,
        'wet_mm_h': WET_MM_H,
        'radar': page_metrics(*radar),
        'leads': [{'lead': bucket, **page_metrics(*row)} for bucket, *row in leads],
        'daily': [{
            'date': date,
            'radar': page_metrics(*radar_days[date]) if date in radar_days else None,
            'map': page_metrics(*map_days[date]) if date in map_days else None,
        } for date in sorted(set(radar_days) | set(map_days))],
    }
