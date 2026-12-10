"""Checking a forecast cycle against the radar before any of it is published.

KNMI changes this pilot product without notice, and twice in two days (7 and 8
December 2026) the change was in what the numbers *mean*. A renamed variable
fails loudly; a unit that is off by 12x does not - every frame decodes, every
step looks like weather, and the page shows a downpour in drizzle. Metadata did
not help either: the 2026-12-08 files describe 5-minute sums and hold rates.

So the first step of every primary cycle is weighed against the radar before a
frame is written. Five minutes in, a nowcast is still mostly the radar picture
moved a few kilometres, so the rain *over the pixels the radar measured* should
add up to about what the radar saw. Normal bias at short leads runs roughly
0.7-2 (the accuracy page's light-rain spread); a factor that crept in through
the units sits at 12 or 1/12. The bound between them is wide on purpose: this is
a tripwire for broken decoding, not a skill score, and a refused cycle costs the
ensemble for one cycle while a wrong one goes straight onto the map.

Outside that range a cycle is still let through when it *drifted* there rather
than jumped: see :func:`judge`, and 2026-12-09, when the radar was the one that
was wrong.

The ensemble *mean* is compared, not the probability-matched mean the map
shows: the mean is the one reduction that conserves the members' water, so a
ratio of sums means what it says.
"""

from __future__ import annotations

import logging
import os

import numpy as np

from .encode import DRY_THRESHOLD_MM_H, decode_frame
from .knmi import RateLimited

log = logging.getLogger('ingestor.plausibility')

#: Outside [1 / MAX_RATIO, MAX_RATIO] the cycle is refused.
MAX_RATIO = 4.0

#: Below this many measured pixels at >= WET_MM_H on the output grid, a ratio
#: of sums is noise (a few showers moving by a pixel); only gross nonsense is
#: still caught then, by DRY_RADAR_LIMIT_MM_H.
MIN_WET_PIXELS = 2000
WET_MM_H = 0.1

#: With the radar (nearly) dry, the forecast's mean over the measured pixels may
#: not exceed this. Rain starts within five minutes, but not across the country.
DRY_RADAR_LIMIT_MM_H = 0.3

#: How far back from the reference time a radar frame may be to compare with.
#: The cycle normally lands a few minutes after its reference time, so the radar
#: for that time is on disk already; after a restart or a radar gap it may not be.
MAX_RADAR_AGE_S = 900


class ImplausibleCycle(ValueError):
    """A cycle that decoded but disagrees with the radar beyond any weather.

    ``ratio`` is the forecast/radar ratio that failed, or None when the cycle
    was refused for raining on a dry radar.
    """

    def __init__(self, message: str, ratio: float | None = None):
        super().__init__(message)
        self.ratio = ratio


#: A frame on disk this close to the reference time is used without asking KNMI.
#: One step: in steady state the newest observed frame is the one *before* the
#: reference time (frames are topped up after a cycle publishes, relative to
#: it), so anything tighter would spend two requests a cycle for nothing.
FRESH_RADAR_S = 300


def radar_frame(config, reference_time: int, oldest: int):
    """The newest observed frame on disk from ``oldest`` to the first step."""
    from .main import observed_frame_name  # late: main imports this module

    for valid_time in range(reference_time + 300, oldest - 1, -300):
        path = os.path.join(config.frame_dir, observed_frame_name(valid_time))
        if os.path.exists(path):
            return valid_time, path
    return None


def radar_for(source, resampler, config, fetch_radar=None):
    """``(valid_time, values, measured, where)`` to weigh step one against, or None.

    Disk first, but only a frame at most one step before the reference: the observed
    frames on disk are topped up relative to the *published* cycle, so while
    cycles are being refused they stop advancing. On 2026-12-09 that let the
    disk frame age 5 minutes per refusal until, at the fourth, none was within
    reach - the check said "not checked" and a cycle with a tenth of the rain
    went out, every 20 minutes all night. So past that, ``fetch_radar`` (main
    passes one bound to the KNMI client) is asked for the radar itself; an
    older frame on disk is the last resort, not the first.
    """
    reference = source.reference_time
    found = radar_frame(config, reference, reference - FRESH_RADAR_S)
    if found is None and fetch_radar is not None:
        try:
            fetched = fetch_radar(reference, resampler.target)
        except RateLimited:
            raise  # the loop's back-off: swallowed here, the next pass asks again at once
        except Exception as error:  # a radar hiccup must not cost the cycle
            log.warning('plausibility: could not fetch the radar (%s)', error)
            fetched = None
        if fetched is not None:
            valid_time, values, measured = fetched
            values = np.where(np.asarray(values) >= DRY_THRESHOLD_MM_H,
                              np.minimum(values, config.max_precip), 0.0)
            return valid_time, values, np.asarray(measured, dtype=bool), 'fetched'
    if found is None:
        found = radar_frame(config, reference, reference - MAX_RADAR_AGE_S)
    if found is None:
        return None
    valid_time, path = found
    with open(path, 'rb') as handle:
        values, measured = decode_frame(handle.read(), config.max_precip)
    return valid_time, values, measured, 'on disk'


#: Outside the normal range, a ratio within this factor of the last cycle that
#: passed is a drift, and is let through; further than that is a jump.
DRIFT_FACTOR = 2.0
#: Past this, a cycle is refused however it got there. KNMI's blend has been
#: seen at 9x the radar and right (2026-12-09); 20x is beyond any weather.
HARD_RATIO = 20.0
#: What a unit slip looks like: 5-minute sums read as rates or the other way
#: round, 12x or 1/12x. Within this factor of that, a jump is called one.
UNIT_FACTOR = 12.0
UNIT_TOLERANCE = 2.0


def judge(ratio: float, last_passed: float | None) -> str | None:
    """None to pass a ratio, or why it is refused, in one clause.

    Inside 0.25-4x a cycle passes as it always has. Outside it, what matters is
    how it got there. The guard exists for unit changes, and a unit change is a
    *jump*: one cycle to the next, by about 12x. On 2026-12-09 the guard
    refused 46 cycles that had *drifted* out instead, from 3.7x to 9x over more
    than an hour, with the layout untouched. The radar was the one that was
    wrong: in drizzle from low cloud it caught a fifth of what the rain gauges
    did, and the refused KNMI cycles were closer to the gauges than the radar
    itself (CSI at the gauges 0.20 against the stand-in's 0.04). So:

    * within DRIFT_FACTOR of the last cycle that *passed* (not merely the cycle
      before, which may itself have been refused): a drift, let through;
    * further than that, or with no passed cycle to compare with: refused;
    * beyond HARD_RATIO either way: refused, however slowly it got there.

    Comparing with the last *passed* cycle is what keeps a real unit change
    out: after the jump, every cycle at 12x looks steady next to the one
    before it, but still 12x away from the last good one.
    """
    if 1 / MAX_RATIO <= ratio <= MAX_RATIO:
        return None
    if not 1 / HARD_RATIO <= ratio <= HARD_RATIO:
        return f'beyond the hard limit of 1/{HARD_RATIO:g}-{HARD_RATIO:g}x; {_hint(ratio)}'
    if last_passed is None or last_passed <= 0:
        return f'and no cycle passed in the last hour to tell a drift from a jump; {_hint(ratio)}'
    if 1 / DRIFT_FACTOR <= ratio / last_passed <= DRIFT_FACTOR:
        return None
    return f'jumped from {last_passed:.2f}x on the last cycle that passed; {_hint(ratio)}'


def _hint(ratio: float) -> str:
    unit_like = any(1 / UNIT_TOLERANCE <= ratio / unit <= UNIT_TOLERANCE
                    for unit in (UNIT_FACTOR, 1 / UNIT_FACTOR))
    return ('about the factor a unit change gives - check the format' if unit_like
            else 'KNMI and the radar disagree, check the log')


def check_first_step(source, resampler, config, fetch_radar=None,
                     last_passed: float | None = None) -> float | None:
    """Raise :class:`ImplausibleCycle` if step one cannot be this weather.

    Returns the forecast/radar ratio when there was enough rain to judge one,
    else None (no radar at all, a changed grid, or a dry radar that passed).
    ``fetch_radar(reference_time, target_grid)`` returns ``(valid_time,
    mm/h on target_grid, measured mask)`` or None; see :func:`radar_for`.
    ``last_passed`` is the ratio of the last cycle that passed, from the last
    hour, if known; outside 0.25-4x it decides between a drift and a jump (see
    :func:`judge`). Without it, the plain 0.25-4x rule applies.
    """
    found = radar_for(source, resampler, config, fetch_radar)
    if found is None:
        log.warning('plausibility: no radar within %d min of %s; NOT CHECKED',
                    MAX_RADAR_AGE_S // 60, source.reference_time)
        return None
    radar_time, observed, measured, where = found
    if observed.shape != (resampler.height, resampler.width):
        log.warning('plausibility: radar frame is %dx%d, the forecast grid %dx%d; NOT CHECKED',
                    observed.shape[1], observed.shape[0], resampler.width, resampler.height)
        return None

    mean = resampler.crop(source.members(0)).mean(axis=0)
    forecast = np.asarray(resampler(mean), dtype=np.float64)
    # Treated as the frame encoder treats it, so both sides drop the same
    # sub-visible drizzle and clip at the same ceiling.
    forecast = np.where(forecast >= DRY_THRESHOLD_MM_H,
                        np.minimum(forecast, config.max_precip), 0.0)

    seen = measured & np.isfinite(forecast)
    wet_pixels = int(np.count_nonzero(observed[seen] >= WET_MM_H))
    lead = (source.valid_times[0] - radar_time) // 60

    if wet_pixels < MIN_WET_PIXELS:
        forecast_mean = float(forecast[seen].mean()) if seen.any() else 0.0
        if forecast_mean > DRY_RADAR_LIMIT_MM_H:
            raise ImplausibleCycle(
                f'radar check: the radar is dry ({wet_pixels} wet pixels) but the first '
                f'step averages {forecast_mean:.2f} mm/h over the measured area')
        log.info('plausibility: radar too dry to weigh (%d wet pixels); first step '
                 'averages %.3f mm/h, passed', wet_pixels, forecast_mean)
        return None

    ratio = float(forecast[seen].sum() / observed[seen].sum())
    log.info('plausibility: first step holds %.2fx the rain the radar saw %d min '
             'earlier (%d wet pixels, radar %s)', ratio, lead, wet_pixels, where)
    refusal = judge(ratio, last_passed)
    if refusal is not None:
        raise ImplausibleCycle(
            f'radar check: the first step holds {ratio:.2f}x the rain the radar saw '
            f'(normal {1 / MAX_RATIO:g}-{MAX_RATIO:g}x), {refusal}', ratio=ratio)
    if not 1 / MAX_RATIO <= ratio <= MAX_RATIO:
        log.warning('plausibility: %.2fx is outside %g-%gx but drifted there from %.2fx on '
                    'the last cycle that passed; passed', ratio, 1 / MAX_RATIO, MAX_RATIO,
                    last_passed)
    return ratio


def verdict_for(ratio: float | None) -> str:
    """How a cycle that was not refused is recorded: unjudged, passed or drifted."""
    if ratio is None:
        return 'unjudged'
    return 'passed' if 1 / MAX_RATIO <= ratio <= MAX_RATIO else 'drifted'
