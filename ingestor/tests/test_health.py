"""Tests for the two health alerts: forecast quality, and KNMI's file format.

Run inside the ingestor image, which has no pytest:

    docker compose run --rm --entrypoint python ingestor -m tests.test_health

Both were built after 7-9 December 2026, when the published forecast was wrong
for about fifteen hours and nothing said so. The replays below use that week's
numbers: what the alerts would have said, and when, is the point of them.
"""

import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

import h5py
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestor import verify  # noqa: E402
from ingestor.health import FormatWatch, QualityWatch, fingerprint  # noqa: E402

failures = []


def check(name, condition, detail=''):
    if condition:
        print(f'  ok   {name}')
    else:
        print(f'  FAIL {name} {detail}')
        failures.append(name)


class Collecting:
    def __init__(self):
        self.sent = []

    def deliver(self, title, body, tags='', payload=None):
        self.sent.append((title, body))
        return True


def reading(bias, cycles=24, fallback_share=0.0):
    return {'bias': bias, 'rain_mm_h': 0.05, 'cycles': cycles, 'fallback_share': fallback_share}


# ------------------------------------------------------------ the quality alert

print('saying when the published rain is far from the radar\'s')

NOW = 1_796_800_000
inbox = Collecting()
qw = QualityWatch(inbox)

for bias in (1.07, 0.55, 3.7, 2.9):
    qw.check(NOW, reading(bias))
check('anything a working forecast produces stays silent (0.51-3.77 in six weeks)',
      inbox.sent == [], inbox.sent)

# The night of 8-9 December, as the 2-hour bias ran (published cycles).
qw.check(NOW, reading(0.45))
check('0.45 is still inside the range', inbox.sent == [], inbox.sent)
qw.check(NOW, reading(0.27))
check('0.27 - the forecast that showed a tenth of the rain - is announced',
      len(inbox.sent) == 1 and 'too little' in inbox.sent[0][0]
      and '0.27x' in inbox.sent[0][1], inbox.sent)
for bias in (0.08, 0.02, 0.05, 0.3):
    qw.check(NOW, reading(bias))
check('once, not every five minutes while it lasts', len(inbox.sent) == 1, inbox.sent)

qw.check(NOW, reading(0.45))
check('creeping back over the line does not count as recovered yet',
      len(inbox.sent) == 1, inbox.sent)
qw.check(NOW, reading(1.1))
check('back well inside the range is announced',
      len(inbox.sent) == 2 and 'back in range' in inbox.sent[1][0], inbox.sent)

# The evening of 8 December: read as its labels said, 9.5x too wet.
qw.check(NOW, reading(9.5))
check('9.5x is announced as too much rain',
      len(inbox.sent) == 3 and 'too much' in inbox.sent[2][0], inbox.sent)
qw.check(NOW, reading(0.1))
check('a swing straight from too wet to too dry is a new message',
      len(inbox.sent) == 4 and 'too little' in inbox.sent[3][0], inbox.sent)

qw.check(NOW, None)
check('no verdict (dry weather, too few cycles) keeps the latch as it is',
      qw.state == 'dry' and len(inbox.sent) == 4)

inbox = Collecting()
QualityWatch(inbox).check(NOW, reading(0.2, fallback_share=0.9))
check('and says when it is the fallback that is off', 'fallback' in inbox.sent[0][1], inbox.sent)

qw = QualityWatch(Collecting())
check('reads the database on the first pass', qw.due(NOW))
qw.check(NOW, None)
check('then at most every five minutes', not qw.due(NOW + 60) and qw.due(NOW + 300))


print('reading the last two hours out of the verification database')

with tempfile.TemporaryDirectory() as verify_dir:
    db = verify.connect(verify_dir)
    now = int(time.time())

    def cycle(reference, fallback=0, forecast=1.0, observed=1.0, measured=100, leads=(5, 10, 30)):
        db.execute('INSERT INTO cycles (reference_time, recorded_at, dataset, fallback, '
                   'max_precip) VALUES (?, ?, ?, ?, ?)', (reference, reference, 'x', fallback, 100))
        for lead in leads:
            db.execute('INSERT INTO field_scores (reference_time, lead_min, scored_at, measured, '
                       'sum_forecast, sum_observed) VALUES (?, ?, ?, ?, ?, ?)',
                       (reference, lead, reference, measured, forecast, observed))

    config = SimpleNamespace(verify_dir=verify_dir)
    for i in range(5):
        cycle(now - 600 - i * 300, forecast=0.1, observed=1.0)
    db.commit()
    check('fewer than six scored cycles is no verdict', verify.recent_bias(config, now) is None)

    cycle(now - 2400, forecast=0.1, observed=1.0)
    cycle(now - 9000, forecast=50.0, observed=1.0)            # outside the window
    cycle(now - 2700, forecast=50.0, observed=1.0, leads=(60, 120))  # outside the leads
    db.commit()
    got = verify.recent_bias(config, now)
    check('six cycles in the window give the ratio of their sums',
          got is not None and abs(got['bias'] - 0.1) < 1e-9 and got['cycles'] == 6, got)
    check('cycles older than two hours and leads past 30 min are left out',
          got is not None and got['bias'] < 0.2, got)

    for i in range(4):
        cycle(now - 300 - i * 60 - 1, fallback=1, forecast=0.1, observed=1.0)
    db.commit()
    got = verify.recent_bias(config, now)
    check('stand-in cycles count too, and their share is reported',
          got is not None and 0.3 < got['fallback_share'] < 0.5, got)

with tempfile.TemporaryDirectory() as verify_dir:
    db = verify.connect(verify_dir)
    now = int(time.time())
    for i in range(8):
        db.execute('INSERT INTO cycles (reference_time, recorded_at, dataset, fallback, '
                   'max_precip) VALUES (?, ?, ?, ?, ?)', (now - 300 * (i + 1), now, 'x', 0, 100))
        db.execute('INSERT INTO field_scores (reference_time, lead_min, scored_at, measured, '
                   'sum_forecast, sum_observed) VALUES (?, 5, ?, 1000000, 0.1, 1.0)',
                   (now - 300 * (i + 1), now))
    db.commit()
    check('so little rain that a ratio is noise is no verdict',
          verify.recent_bias(SimpleNamespace(verify_dir=verify_dir), now) is None)

check('no verification configured is no verdict',
      verify.recent_bias(SimpleNamespace(verify_dir=''), time.time()) is None)


# ------------------------------------------------------------- the format alert

print('saying when KNMI changes the file layout')


def knmi_file(path, layout, reference='2026-12-08 07:20:00'):
    """The two layouts of that week, cut down to their structure."""
    with h5py.File(path, 'w') as f:
        f.attrs['Conventions'] = b'CF-1.7' if layout == 'cf17' else b'CF-1.12'
        f.attrs['_NCProperties'] = b'version=2,netcdf=4.9.3,hdf5=1.14.6'
        lat, lon = ('lat', 'lon') if layout == 'cf17' else ('latitude', 'longitude')
        f[lat] = np.linspace(49.0, 56.0, 4)
        f[lon] = np.linspace(0.0, 11.0, 5)
        f['time'] = np.array([300, 600, 900], dtype=np.int64)
        f['time'].attrs['units'] = f'seconds since {reference}'.encode()
        if layout == 'cf112':
            f['time_bounds'] = np.array([[0, 300], [300, 600], [600, 900]], dtype=np.int64)
        v = f.create_dataset('precip_accum', data=np.zeros((2, 3, 4, 5), dtype=np.uint16))
        v.attrs['units'] = b'kg m-2'
        v.attrs['scale_factor'] = np.array([0.01])
        v.attrs['_FillValue'] = np.array([65535], dtype=np.uint16)
        if layout == 'cf112':
            v.attrs['cell_methods'] = b'time: sum'


with tempfile.TemporaryDirectory() as scratch:
    inbox = Collecting()
    fw = FormatWatch(inbox, scratch)
    first = os.path.join(scratch, 'a.nc')
    knmi_file(first, 'cf17')

    check('the first file ever seen is recorded, not announced',
          fw.observe(first, 'A.nc') is None and inbox.sent == []
          and os.path.exists(fw.path), inbox.sent)

    later = os.path.join(scratch, 'b.nc')
    knmi_file(later, 'cf17', reference='2026-12-08 07:25:00')
    check('the next cycle of the same layout is silent - its own date is not a change',
          fw.observe(later, 'B.nc') is None and inbox.sent == [], inbox.sent)

    changed = os.path.join(scratch, 'c.nc')
    knmi_file(changed, 'cf112', reference='2026-12-08 13:05:00')
    change = fw.observe(changed, 'C.nc')
    text = '\n'.join(change or [])
    check('the CF-1.12 change of 8 December is announced once',
          len(inbox.sent) == 1 and 'format' in inbox.sent[0][0], inbox.sent)
    check('naming what went, a variable to a line', '- lat\n' in text + '\n'
          and '- lon\n' in text + '\n' and 'lat:shape' not in text, text)
    check('what came', '+ latitude [4]' in text and '+ time_bounds [3, 2]' in text, text)
    check('and what changed', '~ /@Conventions: CF-1.7 -> CF-1.12' in text, text)
    check('and the message says which files it compared',
          'C.nc' in inbox.sent[0][1] and 'B.nc' in inbox.sent[0][1], inbox.sent[0][1])

    check('once only: the next cycle in the new layout is silent',
          fw.observe(changed, 'D.nc') is None and len(inbox.sent) == 1)

    # A metadata-only change - the kind that would have caught the meaning
    # of the values changing under the same names.
    relabelled = os.path.join(scratch, 'e.nc')
    knmi_file(relabelled, 'cf112')
    with h5py.File(relabelled, 'r+') as f:
        f['precip_accum'].attrs['units'] = b'mm h-1'
    change = fw.observe(relabelled, 'E.nc')
    check('a changed unit under the same variable name is announced too',
          change is not None and any('precip_accum@units' in line for line in change), change)

    check('library bookkeeping is not part of the layout',
          not any('_NCProperties' in key for key in fingerprint(first)))

    empty = os.path.join(scratch, 'empty.nc')
    open(empty, 'wb').close()
    before = open(fw.path).read()
    check('a file that cannot be opened is left to the unreadable path',
          fw.observe(empty, 'X.nc') is None and len(inbox.sent) == 2
          and open(fw.path).read() == before, inbox.sent)

    with open(fw.path, 'w') as handle:
        handle.write('{not json')
    check('a damaged fingerprint file starts afresh rather than crashing',
          fw.observe(first, 'F.nc') is None and json.load(open(fw.path))['file'] == 'F.nc')

class Failing(Collecting):
    """A webhook that is down until told otherwise."""

    def __init__(self):
        super().__init__()
        self.up = False

    def deliver(self, title, body, tags='', payload=None):
        if not self.up:
            return False
        return super().deliver(title, body, tags, payload)


with tempfile.TemporaryDirectory() as scratch:
    inbox = Failing()
    fw = FormatWatch(inbox, scratch)
    first, second = os.path.join(scratch, 'a.nc'), os.path.join(scratch, 'b.nc')
    knmi_file(first, 'cf17')
    knmi_file(second, 'cf112')
    fw.observe(first, 'A.nc')
    fw.observe(second, 'B.nc')
    check('a notice the webhook refused is kept, not lost',
          inbox.sent == [] and json.load(open(fw.path))['pending'] is not None)
    fw.observe(second, 'C.nc')
    check('and tried again on the next cycle while it is still down',
          inbox.sent == [] and json.load(open(fw.path))['pending'] is not None)
    inbox.up = True
    fw.observe(second, 'D.nc')
    check('and sent once the webhook is back, naming the change',
          len(inbox.sent) == 1 and 'B.nc' in inbox.sent[0][1]
          and json.load(open(fw.path))['pending'] is None, inbox.sent)
    fw.observe(second, 'E.nc')
    check('and only once', len(inbox.sent) == 1)

with tempfile.TemporaryDirectory() as scratch:
    fw = FormatWatch(Collecting(), scratch)
    first = os.path.join(scratch, 'a.nc')
    knmi_file(first, 'cf17')
    with open(fw.path, 'w') as handle:
        handle.write('{}')                       # valid JSON, no fingerprint
    check('a fingerprint file with no fingerprint in it starts afresh',
          fw.observe(first, 'A.nc') is None and 'fingerprint' in json.load(open(fw.path)))

    # Nothing in the watch may take a cycle down with it: here it cannot
    # even write its file.
    blocked = FormatWatch(Collecting(), os.path.join(scratch, 'no-such-dir'))
    try:
        result = blocked.observe(first, 'A.nc')
        raised = False
    except Exception:
        raised = True
    check('a watch that cannot save its state says so and lets the cycle carry on',
          not raised and result is None)

with tempfile.TemporaryDirectory() as scratch:
    fw = FormatWatch(None, scratch)
    first, second = os.path.join(scratch, 'a.nc'), os.path.join(scratch, 'b.nc')
    knmi_file(first, 'cf17')
    knmi_file(second, 'cf112')
    fw.observe(first, 'A.nc')
    check('with no webhook the change is still found and logged',
          fw.observe(second, 'B.nc') is not None)


print()
if failures:
    print(f'{len(failures)} check(s) failed: {", ".join(failures)}')
    sys.exit(1)
print('all health tests passed')
