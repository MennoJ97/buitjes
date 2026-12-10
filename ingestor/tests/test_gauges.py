"""Tests for the rain-gauge check on the radar, the map and KNMI's raw file.

Run inside the ingestor image, which has no pytest:

    docker compose run --rm --entrypoint python ingestor -m tests.test_gauges

The scenario is 2026-12-09's: the radar sees a fifth of what the gauges catch,
the guard refuses KNMI for being far wetter than the radar, and KNMI turns out
closer to the gauges. The record has to be able to say exactly that.
"""

import io
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from types import SimpleNamespace

import h5py
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestor import gauges  # noqa: E402
from ingestor.encode import encode_frame  # noqa: E402
from ingestor.knmi import RateLimited  # noqa: E402
from ingestor.main import FRAME_NAMES  # noqa: E402
from ingestor.raster import MercatorResampler  # noqa: E402

failures = []


def check(name, condition, detail=''):
    if condition:
        print(f'  ok   {name}')
    else:
        print(f'  FAIL {name} {detail}')
        failures.append(name)


REF = 1_796_841_000                      # 2026-12-09 18:30 UTC
LAT = np.round(np.arange(50.0, 53.0001, 0.05), 4)
LON = np.round(np.arange(3.0, 7.0001, 0.05), 4)
RESAMPLER = MercatorResampler(LAT, LON)
GRID = RESAMPLER.target

#: Three stations inside the grid, one outside it (Maastricht-ish, too far south).
STATIONS = [('06269', 'Lelystad', 52.45, 5.52), ('06283', 'Hupsel', 52.07, 6.65),
            ('06260', 'De Bilt', 52.10, 5.18), ('06380', 'Far south', 49.5, 5.7)]
WET = {'06269', '06283'}


def gauge_file(path, rain, units='mm/h', fill=-9999.0):
    with h5py.File(path, 'w') as handle:
        handle['station'] = np.array([s for s, *_ in STATIONS], dtype='S5')
        handle['stationname'] = np.array([n for _, n, *_ in STATIONS], dtype='S20')
        handle['lat'] = np.array([[la] for *_, la, _ in STATIONS])
        handle['lon'] = np.array([[lo] for *_, lo in STATIONS])
        values = np.array([[rain.get(s, 0.0)] for s, *_ in STATIONS])
        values[np.isnan(values)] = fill
        handle['rg'] = values
        handle['rg'].attrs['units'] = units.encode()
        handle['rg'].attrs['_FillValue'] = np.array([fill])


def gauge_name(valid):
    import time
    return 'KMDS__OPER_P___10M_OBS_L2_' + time.strftime('%Y%m%d%H%M', time.gmtime(valid)) + '.nc'


class FakeClient:
    """Serves gauge files from a dict; counts the listing calls."""

    def __init__(self, files):
        self.files, self.listings, self.limited, self.broken = files, 0, False, False

    def newest_filenames(self, dataset, version, count):
        self.listings += 1
        if self.limited:
            raise RateLimited(60)
        if self.broken:
            raise ConnectionError('reset by peer')
        return sorted(self.files, reverse=True)[:count]

    def download(self, dataset, version, name, destination):
        shutil.copy(self.files[name], destination)
        return destination


def field_with(rain_at):
    """A field on the source grid: given mm/h around each named station."""
    field = np.zeros((len(LAT), len(LON)), dtype=np.float32)
    for station, _, lat, lon in STATIONS:
        if station in rain_at and 50 <= lat <= 53:
            row, col = int(round((lat - 50) / 0.05)), int(round((lon - 3) / 0.05))
            field[max(row - 3, 0):row + 4, max(col - 3, 0):col + 4] = rain_at[station]
    return field


def write_frame(frame_dir, name, field):
    with open(os.path.join(frame_dir, name), 'wb') as handle:
        handle.write(encode_frame(RESAMPLER(RESAMPLER.crop(field)), 100.0))


class FakeSource:
    def __init__(self, rain_at):
        self.reference_time = REF
        self.valid_times = [REF + 300 * (i + 1) for i in range(24)]
        self._stack = np.repeat(field_with(rain_at)[None], 4, axis=0)

    def members(self, index):
        return self._stack


def scores(config, kind):
    with closing(sqlite3.connect(os.path.join(config.verify_dir, 'verification.sqlite'))) as db:
        return db.execute('SELECT lead_min, gauges, sum_gauge, sum_value, hits, misses, '
                          'false_alarms FROM gauge_scores WHERE kind = ? ORDER BY lead_min',
                          (kind,)).fetchall()


def setup(scratch):
    config = SimpleNamespace(frame_dir=os.path.join(scratch, 'frames'),
                             verify_dir=os.path.join(scratch, 'verify'),
                             max_precip=100.0, gauges=1)
    os.makedirs(config.frame_dir)
    return config


# ------------------------------------------------------------ reading the file

print('reading a gauge file')
with tempfile.TemporaryDirectory() as scratch:
    path = os.path.join(scratch, 'g.nc')
    gauge_file(path, {'06269': 0.44, '06283': float('nan')})
    readings = {s: v for s, _, _, _, v in gauges.read_gauge_file(path)}
    check('stations with a reading are read, in mm/h', readings.get('06269') == 0.44)
    check('a missing reading (fill value) is skipped, not read as dry',
          '06283' not in readings)
    gauge_file(path, {'06269': 0.44}, units='mm')
    try:
        gauges.read_gauge_file(path)
        check('a gauge in other units is refused', False)
    except ValueError:
        check('a gauge in other units is refused', True)


# ------------------------------------------------------------ the evening of 12-09

print('the radar, the map and KNMI against the gauges')
with tempfile.TemporaryDirectory() as scratch:
    config = setup(scratch)
    files_dir = os.path.join(scratch, 'knmi')
    os.makedirs(files_dir)
    # The gauges caught 0.5 and 0.2 mm/h; De Bilt stayed dry.
    files = {}
    for lead in range(10, 121, 10):
        valid = REF + lead * 60
        name = gauge_name(valid)
        gauge_file(os.path.join(files_dir, name), {'06269': 0.5, '06283': 0.2, '06260': 0.0})
        files[name] = os.path.join(files_dir, name)
    client = FakeClient({gauge_name(REF): files[gauge_name(REF + 600)]})

    # Before any gauge file the stations are unknown, so nothing is parked.
    gauges.remember_knmi(config, FakeSource({'06269': 0.5}), RESAMPLER)
    with closing(gauges.connect(config)) as db:
        check('with no stations known yet, nothing is parked',
              db.execute('SELECT COUNT(*) FROM gauge_pending').fetchone()[0] == 0)

    # First pass learns the stations from the newest file.
    client = FakeClient({n: p for n, p in files.items() if n == gauge_name(REF + 600)})
    gauges.update(client, config, GRID, FRAME_NAMES, set(), now=REF + 600 + 400)
    with closing(gauges.connect(config)) as db:
        known = {s for (s,) in db.execute('SELECT station FROM gauge_stations')}
    check('the stations are learned from the gauge file', known >= {'06269', '06283', '06260'})
    calls = client.listings
    gauges.update(client, config, GRID, FRAME_NAMES, set(), now=REF + 600 + 500)
    check('no listing is spent before the next window can exist', client.listings == calls)

    # KNMI (refused by the guard): roughly the gauges. The radar: a fifth.
    gauges.record_guard(config, REF, 'refused', 7.28, 'radar check: 7.28x')
    gauges.remember_knmi(config, FakeSource({'06269': 0.5, '06283': 0.2}), RESAMPLER)
    # The published stand-in: the radar's picture, so a fifth as well.
    for step in range(1, 25):
        write_frame(config.frame_dir, FRAME_NAMES.forecast(REF, REF + step * 300),
                    field_with({'06269': 0.08, '06283': 0.06}))
    with closing(gauges.connect(config)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS cycles (reference_time INTEGER PRIMARY KEY, '
                   'recorded_at INTEGER, dataset TEXT, fallback INTEGER, members INTEGER, '
                   'reducer TEXT, max_precip REAL, neighbourhood_km REAL, spread TEXT, '
                   'estimated TEXT)')
        db.execute("INSERT OR REPLACE INTO cycles VALUES (?, 0, 'x', 1, 1, 'x', 100, 0, "
                   "NULL, '[]')", (REF,))
    gauges.remember_published(config, GRID, REF, FRAME_NAMES)
    for valid in (REF + 300, REF + 600):
        write_frame(config.frame_dir, FRAME_NAMES.observed(valid),
                    field_with({'06269': 0.08, '06283': 0.06}))

    # The rest of the gauge files arrive (all at once here, so the backfill
    # limit is lifted); the passes fill in the radar and score.
    gauges.MAX_FETCH = 20
    client = FakeClient(files)
    gauges.update(client, config, GRID, FRAME_NAMES, {REF + 300, REF + 600},
                  now=REF + 7200 + 600)
    gauges.update(client, config, GRID, FRAME_NAMES, {REF + 300, REF + 600},
                  now=REF + 7200 + 900)
    gauges.update(client, config, GRID, FRAME_NAMES, {REF + 300, REF + 600},
                  now=REF + 7200 + 1200)
    gauges.update(client, config, GRID, FRAME_NAMES, {REF + 300, REF + 600},
                  now=REF + 7200 + 1500)

    radar = scores(config, 'radar')
    check('the radar is scored against the gauges in its window',
          len(radar) == 1 and radar[0][1] == 3, radar)
    if radar:
        _, n, g, v, hits, misses, fa = radar[0]
        check('the radar reads a fifth of the gauges',
              abs(v / g - 0.2) < 0.02, f'{v / g:.3f}')
        check('wet gauges the radar left under 0.1 mm/h count as misses', misses == 2, radar[0])

    knmi = scores(config, 'knmi')
    check('KNMI is scored at every lead to +60, refused or not',
          [row[0] for row in knmi] == [10, 20, 30, 40, 50, 60], knmi)
    check('the refused KNMI cycle is close to the gauges',
          all(abs(row[3] / row[2] - 1.0) < 0.05 for row in knmi), knmi)

    published = scores(config, 'published')
    check('the published map is scored to +120 from its own frames',
          [row[0] for row in published] == list(range(10, 121, 10)), published)
    check('the stand-in reads a fifth of the gauges too',
          all(abs(row[3] / row[2] - 0.2) < 0.02 for row in published))
    with closing(gauges.connect(config)) as db:
        check('scored forecasts leave nothing parked',
              db.execute('SELECT COUNT(*) FROM gauge_pending').fetchone()[0] == 0)
        outside = db.execute("SELECT COUNT(*) FROM gauge_scores WHERE gauges > 3").fetchone()[0]
    check('a station outside the published grid is never compared', outside == 0)

    # The accuracy page: the radar's own score, and only the primary's leads.
    with closing(sqlite3.connect(os.path.join(config.verify_dir, 'verification.sqlite'))) as db:
        block = gauges.summary(db, REF - 3600, REF - 3600)
    check('the page gets the radar against the gauges',
          block is not None and abs(block['radar']['bias'] - 0.2) < 0.02
          and block['radar']['wet'] == 2 and block['stations'] == 3, block)
    check('the stand-in is left out of the page, as on the rest of it',
          block is not None and block['leads'] == [], block and block['leads'])
    check('and every day the radar was scored is listed',
          block is not None and len(block['daily']) == 1 and block['daily'][0]['map'] is None,
          block and block['daily'])
    with closing(gauges.connect(config)) as db, db:
        db.execute('UPDATE cycles SET fallback = 0')
        db.execute("INSERT INTO cycles VALUES (?, 0, 'x', 0, 20, 'x', 100, 0, NULL, '[]')",
                   (REF + 300,))
        db.execute("INSERT INTO gauge_scores VALUES ('published', ?, 15, 3, 0.7, 0.35, 0.35, "
                   "1, 1, 0)", (REF + 300,))
    with closing(sqlite3.connect(os.path.join(config.verify_dir, 'verification.sqlite'))) as db:
        block = gauges.summary(db, REF - 3600, REF - 3600)
    buckets = {row['lead']: row for row in block['leads']}
    check('a primary cycle on :x5 counts at +15 with the +20 bucket',
          sorted(buckets)[:2] == [10, 20] and buckets[20]['pairs'] == 6
          and abs(buckets[20]['sum_gauge'] - 1.4) < 1e-6, buckets.get(20))
    with closing(sqlite3.connect(':memory:')) as empty:
        check('a database without gauge tables gives no gauge block',
              gauges.summary(empty, 0, 0) is None)

    out = io.StringIO()
    with closing(sqlite3.connect(os.path.join(config.verify_dir, 'verification.sqlite'))) as db:
        gauges.report(db, REF - 3600, REF + 3 * 3600, out)
    text = out.getvalue()
    check('the report sets the refused KNMI cycles apart',
          'knmi raw, guard refused +10-30' in text and 'published primary' in text, text)
    check('the report lists the guard verdicts', 'refused 1 (7.28-7.28x)' in text, text)


# ------------------------------------------------------------ cycles on :x5

print('cycles that start on :x5')
check('a cycle on :x0 is compared at +10, +20 ... +60',
      gauges.gauge_windows(REF, 60) == [REF + 600 * i for i in range(1, 7)])
check('a cycle on :x5 at +15, +25 ... +55, where the gauge windows end',
      gauges.gauge_windows(REF + 300, 60) == [REF + 300 + 300 + 600 * i for i in range(1, 6)],
      gauges.gauge_windows(REF + 300, 60))
check('every window ends on a whole 10 minutes',
      all(t % 600 == 0 for t in gauges.gauge_windows(REF + 300, 120)))


# ------------------------------------------------------------ never in the way

print('never costing the forecast anything')
with tempfile.TemporaryDirectory() as scratch:
    config = setup(scratch)
    client = FakeClient({})
    client.broken = True
    try:
        gauges.update(client, config, GRID, FRAME_NAMES, set(), now=REF)
        check('a KNMI hiccup fetching gauges is logged, not raised', True)
    except Exception as error:  # noqa: BLE001
        check('a KNMI hiccup fetching gauges is logged, not raised', False, error)
    client.broken, client.limited = False, True
    try:
        gauges.update(client, config, GRID, FRAME_NAMES, set(), now=REF)
        check('a rate limit still reaches the loop', False)
    except RateLimited:
        check('a rate limit still reaches the loop', True)

    class Broken:
        reference_time = REF
        valid_times = [REF + 300]

        def members(self, index):
            raise OSError('truncated file')

    with closing(gauges.connect(config)) as db, db:
        db.execute("INSERT INTO gauge_stations VALUES ('06269', 'x', 52.45, 5.52)")
    try:
        gauges.remember_knmi(config, Broken(), RESAMPLER)
        gauges.remember_published(config, GRID, REF, FRAME_NAMES)  # no frames on disk
        check('a broken file or missing frames are shrugged off', True)
    except Exception as error:  # noqa: BLE001
        check('a broken file or missing frames are shrugged off', False, error)

    off = SimpleNamespace(**{**vars(config), 'gauges': 0})
    gauges.remember_knmi(off, FakeSource({'06269': 0.5}), RESAMPLER)
    with closing(gauges.connect(config)) as db:
        check('GAUGES=0 switches the gauge records off',
              db.execute('SELECT COUNT(*) FROM gauge_pending').fetchone()[0] == 0)
    # ...but not the guard's memory, which decides drift from jump.
    gauges.record_guard(off, REF, 'passed', 1.3)
    gauges.record_guard(off, REF + 300, 'drifted', 4.6)
    gauges.record_guard(off, REF + 600, 'refused', 12.0)
    check('the guard remembers the last cycle it let through, gauges or not',
          gauges.last_passed_ratio(off, REF + 900) == 4.6)
    check('a refused cycle is never what a drift is measured against',
          gauges.last_passed_ratio(off, REF + 650) == 4.6)
    check('nor anything older than an hour', gauges.last_passed_ratio(off, REF + 4000) is None)
    nowhere = SimpleNamespace(**{**vars(config), 'verify_dir': ''})
    check('with no verification store there is no memory, so the old rule holds',
          gauges.last_passed_ratio(nowhere, REF + 900) is None)

    # A forecast parked on another grid is dropped, not scored on the wrong pixels.
    with closing(gauges.connect(config)) as db, db:
        db.execute("INSERT INTO gauge_pending VALUES ('knmi', ?, ?, 'other-grid', "
                   "'{\"06269\": 50}')", (REF, REF + 600))
        db.execute('INSERT INTO gauge_observed VALUES (\'06269\', ?, 50, NULL)', (REF + 600,))
        scored = gauges.score(db, GRID)
        left = db.execute('SELECT COUNT(*) FROM gauge_pending').fetchone()[0]
    check('a forecast parked on another grid is dropped unscored', scored == 0 and left == 0)


print()
if failures:
    print(f'{len(failures)} check(s) failed: {", ".join(failures)}')
    sys.exit(1)
print('all gauge tests passed')
