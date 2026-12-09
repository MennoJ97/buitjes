"""Tests for weighing a forecast cycle's first step against the radar.

Run inside the ingestor image, which has no pytest:

    docker compose run --rm --entrypoint python ingestor -m tests.test_plausibility

On 2026-12-08 KNMI's CF-1.12 files labelled rates as 5-minute sums, and read
by the label the first cycle published 9.5x the radar's rain. These pin the
tripwire that stops a cycle like that before a frame is written: it has to
catch 12x either way, leave ordinary forecast error alone, and say nothing it
cannot back with radar.

The radar side is a real encoded frame on disk, and the forecast side goes
through a real MercatorResampler, so the decoding and the grid arithmetic under
test are the ones that run.
"""

import os
import sys
import tempfile
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestor import plausibility as p  # noqa: E402
from ingestor.encode import encode_frame  # noqa: E402
from ingestor.knmi import RateLimited  # noqa: E402
from ingestor.main import observed_frame_name  # noqa: E402
from ingestor.raster import MercatorResampler  # noqa: E402

failures = []


def check(name, condition, detail=''):
    if condition:
        print(f'  ok   {name}')
    else:
        print(f'  FAIL {name} {detail}')
        failures.append(name)


REF = 1_796_760_000
LAT = np.round(np.arange(50.0, 53.0001, 0.05), 4)   # 61 rows
LON = np.round(np.arange(3.0, 7.0001, 0.05), 4)     # 81 columns
RESAMPLER = MercatorResampler(LAT, LON)

#: Rain over the western 60% of the domain, 1 mm/h: about 3000 wet pixels,
#: comfortably past MIN_WET_PIXELS on this small grid.
TRUTH = np.zeros((len(LAT), len(LON)), dtype=np.float32)
TRUTH[:, : int(len(LON) * 0.6)] = 1.0


class FakeSource:
    """Just enough of BlendFile: a regular grid and a stack of members."""

    def __init__(self, field, members=4):
        self.lat, self.lon = LAT, LON
        self.reference_time = REF
        self.valid_times = [REF + 300, REF + 600]
        self._stack = np.repeat(np.asarray(field, dtype=np.float32)[None], members, axis=0)

    def members(self, index):
        return self._stack


def radar(frame_dir, field=TRUTH, valid_time=REF, measured=None):
    """Write an observed frame the way fetch_observed does."""
    values = RESAMPLER(RESAMPLER.crop(field))
    with open(os.path.join(frame_dir, observed_frame_name(valid_time)), 'wb') as handle:
        handle.write(encode_frame(values, 100.0, measured))


def verdict(frame_dir, field, fetch_radar=None):
    config = SimpleNamespace(frame_dir=frame_dir, max_precip=100.0)
    try:
        return p.check_first_step(FakeSource(field), RESAMPLER, config, fetch_radar), None
    except p.ImplausibleCycle as error:
        return None, str(error)


class FakeFetch:
    """Stands in for main.radar_fetcher: the radar KNMI would hand back."""

    def __init__(self, field=TRUTH, valid_time=REF, fail=False, nothing=False, limited=False):
        self.field, self.valid_time = field, valid_time
        self.fail, self.nothing, self.limited = fail, nothing, limited
        self.calls = []

    def __call__(self, reference_time, target):
        self.calls.append(reference_time)
        if self.limited:
            raise RateLimited(60)
        if self.fail:
            raise ConnectionError('reset by peer')
        if self.nothing:
            return None
        values = RESAMPLER(RESAMPLER.crop(self.field))
        return self.valid_time, values, np.ones(values.shape, dtype=bool)


print('weighing the first step against the radar')

with tempfile.TemporaryDirectory() as frame_dir:
    radar(frame_dir)

    ratio, error = verdict(frame_dir, TRUTH)
    check('a forecast that matches the radar passes, at about 1x',
          error is None and ratio is not None and abs(ratio - 1) < 0.05, (ratio, error))

    ratio, error = verdict(frame_dir, TRUTH * 2.5)
    check('ordinary over-forecasting passes - this is a tripwire, not a score',
          error is None and abs(ratio - 2.5) < 0.1, (ratio, error))

    ratio, error = verdict(frame_dir, TRUTH * 0.4)
    check('and so does ordinary under-forecasting', error is None, (ratio, error))

    # The two ways the units can go wrong, which is the point of all this.
    ratio, error = verdict(frame_dir, TRUTH * 12)
    check('rates read as 5-minute sums (12x) are refused',
          error is not None and '12.0' in error, (ratio, error))

    ratio, error = verdict(frame_dir, TRUTH / 12)
    check('sums read as rates (1/12) are refused too',
          error is not None and '0.08' in error, (ratio, error))

    # Rain the radar never looked at is not evidence either way: here the
    # forecast is drenched outside the radar's view and right inside it.
    blind = np.ones((RESAMPLER.height, RESAMPLER.width), dtype=bool)
    blind[:, int(RESAMPLER.width * 0.6):] = False
    radar(frame_dir, measured=blind)
    outside = TRUTH.copy()
    outside[:, int(len(LON) * 0.6):] = 30.0
    ratio, error = verdict(frame_dir, outside)
    check('pixels the radar did not measure are left out of the sums',
          error is None and abs(ratio - 1) < 0.05, (ratio, error))


print('saying nothing it cannot back')

with tempfile.TemporaryDirectory() as frame_dir:
    ratio, error = verdict(frame_dir, TRUTH * 12)
    check('with no radar frame on disk the cycle is not judged',
          ratio is None and error is None, (ratio, error))

    radar(frame_dir, valid_time=REF - 1200)
    ratio, error = verdict(frame_dir, TRUTH * 12)
    check('nor against a radar frame older than the limit',
          ratio is None and error is None, (ratio, error))

    radar(frame_dir, valid_time=REF - 600)
    ratio, error = verdict(frame_dir, TRUTH * 12)
    check('but a frame a few minutes old is close enough to catch 12x',
          error is not None, (ratio, error))

with tempfile.TemporaryDirectory() as frame_dir:
    # A grid change (a different crop since the radar frame was written)
    # leaves nothing pixel-for-pixel to compare.
    other = MercatorResampler(LAT, LON, out_height=40)
    with open(os.path.join(frame_dir, observed_frame_name(REF)), 'wb') as handle:
        handle.write(encode_frame(other(other.crop(TRUTH)), 100.0))
    ratio, error = verdict(frame_dir, TRUTH * 12)
    check('a radar frame on another grid is not compared',
          ratio is None and error is None, (ratio, error))

with tempfile.TemporaryDirectory() as frame_dir:
    dry = np.zeros_like(TRUTH)
    radar(frame_dir, field=dry)

    ratio, error = verdict(frame_dir, dry)
    check('a dry radar and a dry forecast pass without a ratio',
          ratio is None and error is None, (ratio, error))

    shower = dry.copy()
    shower[10:14, 10:14] = 3.0
    ratio, error = verdict(frame_dir, shower)
    check('a dry radar with one new shower forecast still passes',
          ratio is None and error is None, (ratio, error))

    ratio, error = verdict(frame_dir, np.full_like(TRUTH, 2.0))
    check('a dry radar with rain everywhere at +5 min is refused',
          error is not None and 'dry' in error, (ratio, error))


print('fetching the radar when the disk has fallen behind')

# 2026-12-09: every refusal left the newest radar frame on disk five minutes
# staler, because observed frames are only topped up relative to the cycle
# that was published. At the fourth refusal none was within 15 minutes, the
# check stood aside, and a cycle with a tenth of the rain went out - every 20
# minutes, all night, with the fallback never engaging.
with tempfile.TemporaryDirectory() as frame_dir:
    radar(frame_dir, valid_time=REF - 1200)          # four refusals old
    fetch = FakeFetch()
    ratio, error = verdict(frame_dir, TRUTH / 12, fetch)
    check('a cycle a twelfth as wet is caught even with the disk 20 min behind',
          error is not None and fetch.calls == [REF], (ratio, error, fetch.calls))

with tempfile.TemporaryDirectory() as frame_dir:
    # The stale frame on disk says 12x the rain; the radar now says TRUTH. The
    # verdict has to come from the fetched one, or a stale frame decides it.
    radar(frame_dir, field=TRUTH * 12, valid_time=REF - 600)
    fetch = FakeFetch()
    ratio, error = verdict(frame_dir, TRUTH, fetch)
    check('a fetched radar beats an older frame on disk',
          error is None and abs(ratio - 1) < 0.05 and fetch.calls == [REF], (ratio, error))

with tempfile.TemporaryDirectory() as frame_dir:
    radar(frame_dir, valid_time=REF - 300)           # steady state: one step back
    fetch = FakeFetch()
    ratio, error = verdict(frame_dir, TRUTH, fetch)
    check('a frame one step before the reference is used without asking KNMI',
          error is None and fetch.calls == [], fetch.calls)

with tempfile.TemporaryDirectory() as frame_dir:
    radar(frame_dir, valid_time=REF - 600)
    ratio, error = verdict(frame_dir, TRUTH / 12, FakeFetch(fail=True))
    check('a failed fetch falls back to the older frame on disk, not to no check',
          error is not None, (ratio, error))

    ratio, error = verdict(frame_dir, TRUTH / 12, FakeFetch(nothing=True))
    check('and so does a fetch that finds no radar file', error is not None, (ratio, error))

    # Being rate-limited is not a radar hiccup: the main loop backs off on it,
    # and only if it gets to see it.
    try:
        verdict(frame_dir, TRUTH, FakeFetch(limited=True))
        escaped = False
    except RateLimited:
        escaped = True
    check('a rate limit is passed up to the loop, not swallowed', escaped)

with tempfile.TemporaryDirectory() as frame_dir:
    ratio, error = verdict(frame_dir, TRUTH / 12, FakeFetch(nothing=True))
    check('only with no radar anywhere does a cycle go unchecked',
          ratio is None and error is None, (ratio, error))



print('saying why a cycle is out of range')
drift = p.explain(5.41, 4.85)
check('a ratio that crept up is called a disagreement, not a unit change',
      'not a unit change' in drift and '4.85x' in drift, drift)
jump = p.explain(12.3, 1.4)
check('a jump to about 12x points at the format', 'unit change' in jump
      and 'not a unit change' not in jump and 'check the format' in jump, jump)
tenth = p.explain(0.09, 1.1)
check('so does a jump to about a twelfth', 'check the format' in tenth, tenth)
odd = p.explain(4.6, 1.2)
check('a jump of another size says they disagree, not which way to look',
      'unit change' not in odd and 'disagree' in odd, odd)
check('with no earlier cycle a 12x jump still points at the format',
      'check the format' in p.explain(11.0, None))
with tempfile.TemporaryDirectory() as frame_dir:
    radar(frame_dir)
    _, error = verdict(frame_dir, TRUTH * 12)
    check('a refusal no longer always says "most likely a unit change"',
          error is not None and 'most likely' not in error and 'check the format' in error, error)

print()
if failures:
    print(f'{len(failures)} check(s) failed: {", ".join(failures)}')
    sys.exit(1)
print('all plausibility tests passed')
