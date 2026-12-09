"""Reading KNMI's seamless precipitation ensemble forecast.

The product is pySTEPS blending radar extrapolation with the HARMONIE-AROME
ensemble, published every 5 minutes as one NetCDF4 file holding the rain with
shape (member, time, lat, lon) - 20 members, 72 steps from +5 minutes to +6
hours, on a regular 1 km lat/lon grid. It used to be ``precip_intensity`` in
mm/h; since December 2026 it is ``precip_accum``, the mm that fall during each
5-minute step. :class:`BlendFile` reads either and always hands out mm/h.

Members are reduced to a single field per timestep here. The reduction is not a
detail: a pixel-wise median or mean of members that disagree about *where* a
shower will be is not a field any member forecast, and it is systematically too
dry and too flat. See :func:`probability_matched_mean`.

The point forecasts keep the members themselves rather than a reduction, which
is what makes real spread available; see :mod:`ingestor.points`.

Not every timestep KNMI publishes is usable. Roughly once a cycle the blend
emits a dead one, and reading it literally puts a hole in the middle of a
shower; :func:`repaired_steps` is the loop that notices and stands in for it.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone

import h5py
import numpy as np

log = logging.getLogger('ingestor.blend')

_UNITS_PATTERN = re.compile(
    r'seconds since (\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})'
)

def probability_matched_mean(values):
    """Ebert's probability-matched mean of a ``(member, y, x)`` stack.

    The ensemble mean gets the *placement* right — averaging is what cancels
    each member's individual displacement error — and the intensities wrong,
    because averaging fields whose showers sit in different places spreads one
    shower's water over all of their footprints. The result is too wide, too
    flat, and peaks at a fraction of what any member forecast. The pixel-wise
    median is worse still: it is dry wherever fewer than half the members put
    rain on that exact square kilometre, so it does not conserve the ensemble's
    water at all, and the loss grows with lead time as the members diverge.

    Probability matching keeps the mean's spatial pattern and throws its
    intensities away. Rank every grid point by the ensemble mean, rank every
    value any member forecast anywhere in the domain, then hand the nth-wettest
    grid point the nth-wettest block of member values. Wet area and intensity
    distribution come out equal to a single member's, while *where* the rain is
    remains the mean's answer rather than any one member's guess.

    Each rank takes the *average* of its block of pooled values rather than one
    representative of it. Ebert's original subsamples every nth value; averaging
    the block uses all of them, which costs nothing and stops the very top rank
    from being handed the single wildest pixel any member produced.

    Ties cost nothing here. The mean is exactly zero only where every member is
    dry, and those points hold exactly enough of the pool's zeros between them,
    so no rain can be dealt to a point the whole ensemble called dry.
    """
    values = np.asarray(values, dtype=np.float32)
    members = values.shape[0]
    mean = values.mean(axis=0)

    ranks = np.argsort(mean, axis=None)[::-1]
    points = ranks.size

    # Only the wet values are sorted, which is bit-identical to sorting the
    # pool and about 20% quicker. The pool is every member value in descending
    # order, and on this product nineteen in twenty of them are zero - sorting
    # those is sorting a known constant. Dropped, the ranks past the wet ones
    # are left holding blocks that are entirely zero, which is what `blocks`
    # already holds. Rain rate is non-negative, so `> 0` really does split the
    # pool at the point the zeros begin.
    wet = np.sort(values[values > 0])[::-1]
    blocks = np.zeros(points, dtype=np.float32)
    whole = wet.size // members
    if whole:
        blocks[:whole] = wet[:whole * members].reshape(whole, members).mean(axis=1)
    if wet.size > whole * members:
        # The single rank whose block straddles the wet/dry boundary. The zeros
        # are written back out for it, rather than divided in as a count: a
        # float32 `sum() / members` accumulates in a different order from the
        # `mean()` above and left this one rank a few times 1e-9 off, which is
        # nothing on a rain rate but is the difference between "identical" and
        # "identical apart from one pixel" in the test that guards this.
        straddling = np.zeros(members, dtype=np.float32)
        tail = wet[whole * members:]
        straddling[:tail.size] = tail
        blocks[whole] = straddling.mean()

    matched = np.empty(points, dtype=np.float32)
    matched[ranks] = blocks
    return matched.reshape(mean.shape)


_REDUCERS = {
    'pmm': probability_matched_mean,
    'median': lambda a: np.median(a, axis=0),
    'mean': lambda a: np.mean(a, axis=0),
    'max': lambda a: np.max(a, axis=0),
}

#: How each reduction should be described in the manifest, for a reader who has
#: to know what the numbers on the map actually are.
REDUCER_LABELS = {
    'pmm': 'probability-matched mean',
    'median': 'median',
    'mean': 'mean',
    'max': 'maximum',
}


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _epoch_from_units(units) -> int:
    match = _UNITS_PATTERN.match(_text(units))
    if not match:
        raise ValueError(f'unrecognised time units: {_text(units)!r}')
    year, month, day, hour, minute, second = (int(g) for g in match.groups())
    stamp = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    return int(stamp.timestamp())


#: The variable each known layout of the product keeps its rain in. Until
#: December 2026 it was a rate; since then (first seen failing 2026-12-07) KNMI
#: publishes the depth that fell during each step instead.
RATE_VARIABLE = 'precip_intensity'
ACCUMULATION_VARIABLE = 'precip_accum'

#: Coordinate names, oldest layout first. On 2026-12-08 (cycle 13:05 UTC) KNMI
#: moved the file to CF-1.12 and renamed lat/lon to latitude/longitude; the
#: grid itself (780x780 cell centres, ascending) did not move.
LAT_NAMES = ('lat', 'latitude')
LON_NAMES = ('lon', 'longitude')

#: Layouts whose ``precip_accum`` is to be read as rates in mm/h whatever its
#: metadata says. Empty, and meant to stay that way: trust the labels and let
#: the radar check in :mod:`ingestor.plausibility` refuse what they get wrong.
#:
#: It held 'CF-1.12' from 77a6fca (evening of 2026-12-08) to the next morning,
#: and that was a mistake worth remembering. The first CF-1.12 cycles were 9x
#: too wet read by their labels, so they were declared rates. But the factor
#: between KNMI's values and the radar drifted all night (0.76 at 20:20 UTC,
#: 0.05 at 00:00, 0.10 at 04:00, 0.19 at 08:00, against 1/12 = 0.083 for a true
#: 5-minute sum) with the rain itself in the right place throughout. From about
#: 23:00 the labels were right and the "rates" reading published a tenth of the
#: rain. One evening was not evidence of a unit, only of a bad evening.
RATE_DESPITE_METADATA: tuple = ()


def _first_present(file, names):
    for name in names:
        if name in file:
            return file[name][:]
    raise KeyError(f'none of {names} in the file; it holds {sorted(file.keys())}')


def step_seconds(offsets, bounds=None) -> int:
    """The single interval an accumulation covers.

    Taken from ``time_bounds`` when the file has it (CF-1.12 layout, which says
    so outright: each value is the sum over [t - 300 s, t]), otherwise from the
    spacing of the time axis. Refuses anything uneven rather than guessing:
    converting a depth to a rate divides by this, and a wrong divisor scales
    every frame by the same wrong factor without anything downstream noticing.
    """
    if bounds is not None:
        widths = np.diff(np.asarray(bounds, dtype=np.int64), axis=1).ravel()
        if widths.size == 0 or widths[0] <= 0 or np.any(widths != widths[0]):
            raise ValueError(f'uneven time_bounds: {np.asarray(bounds)[:3].tolist()}')
        return int(widths[0])
    steps = np.diff(np.asarray(offsets, dtype=np.int64))
    if steps.size == 0 or steps[0] <= 0 or np.any(steps != steps[0]):
        raise ValueError(f'cannot tell the accumulation interval from {list(offsets)[:6]}')
    return int(steps[0])


class BlendFile:
    """One published cycle. Use as a context manager.

    Whatever the file stores, everything read out of it is a rain rate in mm/h:
    an accumulation (kg m-2, i.e. mm per step) is converted by folding
    ``3600 / step`` into the packing scale and offset, so no array is touched.
    """

    def __init__(self, path: str):
        self._file = h5py.File(path, 'r')
        try:
            self._open()
        except Exception:
            self._file.close()
            raise

    def _open(self):
        if RATE_VARIABLE in self._file:
            variable, per_hour = self._file[RATE_VARIABLE], 1.0
        elif ACCUMULATION_VARIABLE in self._file:
            variable, per_hour = self._file[ACCUMULATION_VARIABLE], None
        else:
            raise KeyError(f'no {RATE_VARIABLE} or {ACCUMULATION_VARIABLE} in the file; '
                           f'it holds {sorted(self._file.keys())}')
        self._variable = variable
        self.lat = _first_present(self._file, LAT_NAMES)
        self.lon = _first_present(self._file, LON_NAMES)

        offsets = self._file['time'][:]
        self.reference_time = _epoch_from_units(self._file['time'].attrs['units'])
        self.valid_times = [self.reference_time + int(o) for o in offsets]

        if per_hour is None:
            units = _text(variable.attrs.get('units', b'')).strip()
            if units not in ('kg m-2', 'mm'):
                raise ValueError(f'{ACCUMULATION_VARIABLE} in unexpected units {units!r}')
            bounds = self._file['time_bounds'][:] if 'time_bounds' in self._file else None
            step = step_seconds(offsets, bounds)
            conventions = _text(self._file.attrs.get('Conventions', b'')).strip()
            if conventions in RATE_DESPITE_METADATA:
                per_hour = 1.0
                self.reading = (f'{ACCUMULATION_VARIABLE} as mm/h ({conventions}: the values '
                                f'are rates although the metadata says {step} s sums)')
            else:
                per_hour = 3600 / step
                self.reading = f'{ACCUMULATION_VARIABLE} x{per_hour:g} ({step} s sums)'
        else:
            self.reading = f'{RATE_VARIABLE} as mm/h'

        self._scale = float(np.ravel(variable.attrs.get('scale_factor', 1.0))[0]) * per_hour
        self._offset = float(np.ravel(variable.attrs.get('add_offset', 0.0))[0]) * per_hour
        fill = variable.attrs.get('_FillValue')
        self._fill = None if fill is None else np.ravel(fill)[0]
        self.member_count = variable.shape[0]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()

    def __len__(self):
        return len(self.valid_times)

    def members(self, index: int):
        """Every member's rain rate in mm/h at one timestep, as (member, lat, lon).

        This is the expensive read (~24 MiB), so callers that need both the map
        field and point samples should take this once and derive both from it.
        """
        raw = self._variable[:, index, :, :]
        if self._fill is not None:
            raw = np.where(raw == self._fill, 0, raw)
        return raw.astype(np.float32) * self._scale + self._offset

    def field(self, index: int, stat: str = 'pmm'):
        """Rain rate in mm/h at one timestep, reduced across ensemble members."""
        return reduce_members(self.members(index), stat)


def reduce_members(values, stat: str = 'pmm'):
    """Collapse a ``(member, y, x)`` array to a single field.

    Pass the members already cropped to what will be published. ``pmm`` pools
    values across the whole array it is given, so handing it the full KNMI
    domain would let a downpour over Germany set the intensities shown over the
    Randstad.
    """
    return _REDUCERS[stat](values)


# --------------------------------------------------------------- dead steps


def is_degenerate(members) -> bool:
    """Whether a timestep carries no ensemble at all.

    KNMI's blend publishes a dead timestep roughly once per cycle, somewhere
    around the three-hour lead — the index moves between cycles, so it is not a
    fixed step going wrong. What it looks like in the file, taking the 06:25Z
    cycle of 27 August 2026 as the example, is step 36 (+185 min):

    ::

        step       wet cells per member    peak mm/h per member
        35 (+180)  ~30,500, all different  29.6 … 35.5, varying
        36 (+185)  173, all identical      1.00, all identical
        37 (+190)  ~30,200, all different  29.7 … 35.6, varying

    All twenty members byte-identical, the field empty but for 173 cells on the
    southernmost grid row each holding exactly 1.00 mm/h. That is a placeholder,
    not a forecast, and taken at face value it reads as five minutes of
    nationwide dry in the middle of a rain band.

    Identical members is the test, because it is the one thing a real ensemble
    cannot be. Twenty members of a convective blend agreeing to the bit over
    600,000 grid points does not happen; the only lawful way it could is a
    domain — half of western Europe, here — with no precipitation anywhere at
    all. That case is let through explicitly. It once looked harmless to call it
    dead too, on the grounds that the steps either side would be dry and stand
    in for it, but on a dry evening *every* step is like that, so no neighbour
    is sound, every step became a gap, and the site showed nothing but past
    radar (24 September 2026). The placeholder is never all-zero — it has its
    stripe of 1.00 mm/h - so "wet nowhere" costs the test nothing.

    Deliberately narrow. A looser test (a collapse in wet area, say) would catch
    more shapes of corruption, and would also eventually fire on real weather,
    which is the worse failure: inventing rain over a genuine lull is a bigger
    lie than the one being fixed. Every hit is logged, so a variant this misses
    should show up as an unexplained blip rather than stay invisible.
    """
    members = np.asarray(members)
    if len(members) < 2:
        return False  # nothing to disagree with; a one-member product is not this
    first = members[0]
    if not all(np.array_equal(members[i], first) for i in range(1, len(members))):
        return False
    return bool(first.any())  # every member dry everywhere is a forecast, not a dead step


#: The bottom of the colour ramp. A cell at or above it is one the map paints.
WET_MM_H = 0.1

#: Wet area, in cells per member, that a step on each side of an empty one must
#: hold before the empty one is taken for a dropout. On a 1 km grid a cell is
#: about a square kilometre, so this is a patch of rain the size of a small
#: city. A shower that size does not vanish from half of western Europe for
#: five minutes and come back; one of a few cells, late in the run where the
#: model does the talking, can, and that is the weather this leaves alone.
BLANK_BETWEEN_WET_CELLS = 500

#: What "either side" means for an empty step: KNMI's own cadence. The
#: deterministic stand-in steps hourly once it reaches the model, and a dry
#: hour between two wet ones is ordinary weather.
_STEP_SECONDS = 300


def is_wet(members) -> bool:
    """Whether a step holds enough rain to vouch for an empty step beside it."""
    members = np.asarray(members)
    return np.count_nonzero(members >= WET_MM_H) >= BLANK_BETWEEN_WET_CELLS * len(members)


def estimate_step(before, after):
    """Stand in for a dead timestep with the members either side of it.

    Member-wise rather than pooled: member 7 at +185 min is the average of
    member 7 at +180 and +190, so each member keeps its own field and the
    ensemble keeps its spread. Averaging across members instead would hand every
    one of them the same field and reproduce, in a subtler form, exactly the
    defect being repaired.

    Five minutes either side is a short enough hop that the field barely moves.
    It does smear a fast shower over the two positions it held, which is a real
    cost and the reason the step is published flagged rather than silently.

    With only one neighbour — the step is first or last, or its other side is
    dead too — that neighbour is used alone, which is persistence over five
    minutes. Returned as-is rather than copied; nothing downstream writes to a
    member array. ``None`` when there is nothing on either side, which is the
    caller's cue that the step is genuinely unavailable.
    """
    if before is None:
        return after
    if after is None:
        return before
    return (before + after) * np.float32(0.5)


def repaired_steps(source):
    """Yield ``(valid_time, members, estimated)`` for every usable timestep.

    ``estimated`` marks a step that :func:`is_degenerate` rejected and
    :func:`estimate_step` stood in for. A step that could not be stood in for is
    not yielded at all: a gap in the timeline is the honest answer, and every
    consumer of the manifest and the point series already copes with the frame
    list being any subset of the cadence.

    Only immediately adjacent steps are blended from, so nothing is ever
    estimated across more than five minutes. Two dead steps in a row therefore
    lean outward, one to each side, rather than both reaching for the same
    distant survivor.

    A step that is dry everywhere is a forecast (see :func:`is_degenerate`),
    with one exception: an empty step with real rain five minutes either side of
    it (:func:`is_wet`) is stood in for too. Nothing KNMI has been seen to
    publish looks like that, but a dropout that wrote zeros instead of its
    placeholder stripe would, and rain over hundreds of square kilometres
    blinking out for one step is not weather. Both sides are required: the
    last step of a real clearance has rain on one side only.

    Reads each step once. The step read ahead to repair its predecessor is
    carried into the next iteration rather than fetched again — the read is
    ~24 MiB off disk and an HDF5 decompression, which is the expensive part of a
    cycle. Peak memory is three member arrays during a repair (the two sides and
    the average) against one in the normal case; see the ingestor's `mem_limit`.
    """
    times = source.valid_times
    count = len(times)
    pending = None    # already read while looking ahead from the previous step
    previous = None   # the step just before this one, and only if it was sound

    for index, valid_time in enumerate(times):
        members = pending if pending is not None else source.members(index)
        pending = None

        if not is_degenerate(members):
            # Cheapest test first. A wet step stops at the second clause; on a
            # dry evening every `previous` is empty too, so it stops at the
            # third. The look-ahead read only happens for a genuine candidate.
            if (previous is not None and not members.any() and is_wet(previous)
                    and valid_time - times[index - 1] == _STEP_SECONDS
                    and index + 1 < count
                    and times[index + 1] - valid_time == _STEP_SECONDS):
                pending = source.members(index + 1)
                if not is_degenerate(pending) and is_wet(pending):
                    del members
                    log.warning('step %d (%d) is dry everywhere between two wet '
                                'steps; estimated from the steps before and after it',
                                index, valid_time)
                    repaired = estimate_step(previous, pending)
                    previous = None
                    yield valid_time, repaired, True
                    continue
            previous = members
            yield valid_time, members, False
            continue

        # Drop the dead array before reading its neighbour, so the repair costs
        # one extra step in memory rather than two.
        del members
        following = None
        if index + 1 < count:
            pending = source.members(index + 1)
            if not is_degenerate(pending):
                following = pending

        sides = [name for name, side in (('before', previous), ('after', following))
                 if side is not None]
        repaired = estimate_step(previous, following)
        previous = None
        if repaired is None:
            log.warning(
                'step %d (%d) carries no ensemble and neither neighbour can '
                'stand in for it; publishing a gap', index, valid_time,
            )
            continue

        log.warning('step %d (%d) carries no ensemble; estimated from the step %s it',
                    index, valid_time, ' and '.join(sides))
        yield valid_time, repaired, True


# ------------------------------------------------------------------- spread

#: Degrees of latitude per kilometre, near enough over a domain this size.
#: :mod:`ingestor.points` does the same arithmetic for its disc; the shapes
#: differ on purpose - see :func:`cell_reach`.
_KM_PER_DEGREE = 111.32

#: What the spread frames carry, low to high. The median rides along because a
#: band without a middle cannot be compared with the field it describes.
SPREAD_PERCENTILES = (10, 50, 90)


def cell_reach(radius_km: float, dlat: float, dlon: float, latitude: float):
    """``(rows, columns)`` spanning ``radius_km`` from a cell, as a rectangle.

    A rectangle rather than the disc :mod:`ingestor.points` uses, because this
    one is applied to every pixel rather than to a handful of locations, and a
    rectangle is separable: a running maximum along the rows and then along the
    columns costs O(log r) passes over the array, where a disc costs O(r^2)
    gathers. The corners reach r*sqrt(2) instead of r, which for a band that is
    already a statement about "somewhere near here" is a rounding error on a
    radius chosen by taste.

    Longitude degrees are shorter than latitude ones, by more at 53 N than at
    50 N; without the cosine the rectangle would stretch east-west.
    """
    if radius_km <= 0:
        return 0, 0
    rows = int(math.ceil(radius_km / (abs(dlat) * _KM_PER_DEGREE)))
    lon_km = abs(dlon) * _KM_PER_DEGREE * math.cos(math.radians(latitude))
    return rows, int(math.ceil(radius_km / lon_km))


def pooled_cell_reach(radius_km: float, dlat: float, dlon: float, latitude: float,
                      factor: int):
    """``(rows, columns)`` on a grid pooled by ``factor``, counting the block.

    The trap this exists to avoid: pooling by maximum over an ``f x f`` block
    *is already a dilation*. A pooled cell holds the maximum of ``f`` fine
    cells, so it reaches half a block either side of its own centre before any
    dilation runs. Ask :func:`cell_reach` for a reach on the pooled cell size
    and that free half-block is spent twice - on KNMI's grid a 3 km radius came
    out as 2 pooled cells, which is a 5.0 x 4.9 km footprint wearing a 3 km
    label, and the band it produced was a fifth wider with its floor lifted off
    dry. That is the very failure :func:`spread_fields` is written to avoid.

    The footprint of pool(f) then dilate(r) is ``f * r + f / 2`` fine cells
    either side, so the reach that lands nearest the radius is
    ``round(fine / f - 0.5)``.

    Nearest rather than :func:`cell_reach`'s ceiling, and that is a deliberate
    break. Rounding up guarantees "never less than the radius", which costs at
    most one fine cell on the full grid but a whole block here - and over-
    covering is precisely what ruins the band, while under-covering by a few
    hundred metres does not. On the real grid this lands at 3.01 x 2.95 km for
    a 3 km radius, against the full-resolution reach's own 3.01 x 3.94 km.
    """
    if radius_km <= 0:
        return 0, 0
    if factor <= 1:
        return cell_reach(radius_km, dlat, dlon, latitude)
    rows = radius_km / (abs(dlat) * _KM_PER_DEGREE)
    lon_km = abs(dlon) * _KM_PER_DEGREE * math.cos(math.radians(latitude))
    columns = radius_km / lon_km
    step = lambda fine: max(0, int(round(fine / factor - 0.5)))
    return step(rows), step(columns)


def pooled_reach_km(reach, dlat: float, dlon: float, latitude: float, factor: int):
    """What :func:`pooled_cell_reach` actually covers, for the log line."""
    half = lambda cells: factor * cells + factor / 2 if factor > 1 else cells
    return (half(reach[0]) * abs(dlat) * _KM_PER_DEGREE,
            half(reach[1]) * abs(dlon) * _KM_PER_DEGREE
            * math.cos(math.radians(latitude)))


def _shift_into(target, values, offset: int, axis: int):
    """Write ``values``, moved along ``axis``, into ``target``.

    Into a caller-owned buffer rather than a fresh array, and only the vacated
    edge is cleared rather than the whole thing. Allocating and zero-filling a
    48 MiB member stack eight times per timestep, purely to blank memory about
    to be overwritten, was half the cost of the dilation.
    """
    filled = [slice(None)] * values.ndim
    source = [slice(None)] * values.ndim
    vacated = [slice(None)] * values.ndim
    if offset > 0:
        filled[axis] = slice(offset, None)
        source[axis] = slice(None, -offset)
        vacated[axis] = slice(None, offset)
    else:
        filled[axis] = slice(None, offset)
        source[axis] = slice(-offset, None)
        vacated[axis] = slice(offset, None)
    target[tuple(filled)] = values[tuple(source)]
    target[tuple(vacated)] = 0


def neighbourhood_maximum(values, reach: int, axis: int):
    """Running maximum over +-``reach`` cells along one axis.

    Doubling, not a sliding window: maximum over +-1, then that result over
    +-2, then +-4, and each pass doubles the span already covered. Ten cells
    take four passes instead of twenty-one comparisons, and the cost grows with
    the logarithm of the radius rather than with the radius, which is what makes
    a wider neighbourhood free to try.

    Zeros vacate at the domain edge, which is the identity for a maximum over
    rain rates - a cell near the border takes the maximum of the cells that
    exist, exactly as the point forecasts' disc clips rather than wraps.

    The two directions are folded in one at a time, in place. Written the
    obvious way - ``maximum(maximum(out, shift(+s)), shift(-s))`` - a pass holds
    five copies of a 48 MiB member stack at once, which on this container is the
    difference between fitting and being killed. One at a time is also correct:
    after the forward pass a cell already holds the maximum over ``[i-s, i]``,
    so the backward pass over that spans ``[i-s, i+s]``.
    """
    out = np.array(values, dtype=np.float32, copy=True)
    if reach <= 0:
        return out
    return _dilate(out, reach, axis, np.empty_like(out))


def _dilate(out, reach: int, axis: int, scratch):
    """:func:`neighbourhood_maximum` in place, over a buffer it is handed.

    Separate so a caller doing both axes pays for one copy and one scratch
    rather than two of each.
    """
    covered, span = 0, 1
    while covered < reach:
        step = min(span, reach - covered)
        for offset in (step, -step):
            _shift_into(scratch, out, offset, axis)
            np.maximum(out, scratch, out=out)
        covered += step
        span *= 2
    return out


def pool_members(members, factor: int):
    """Coarsen the two spatial axes by ``factor``, taking each block's maximum.

    A maximum, and only on the spatial axes, for a reason worth stating because
    the layer this feeds is built from *percentiles*: the percentiles are taken
    across members and are not touched here. What this coarsens is space, and
    in space the quantity at this point in the pipeline is already a
    neighbourhood maximum per member - :func:`spread_fields` dilates before it
    reduces. Maximum is idempotent and associative, so pooling by maximum and
    then dilating by a reach worked out for the coarser grid composes into
    exactly the same kind of object: "the most this member puts anywhere near
    here", over slightly larger cells.

    The alternatives are both wrong rather than merely different. A mean would
    dilute the peaks the band exists to describe. Plain decimation would drop
    them outright, since a shower's core need not sit on an even index. And
    pooling the *percentile fields* afterwards - taking the maximum of p10 -
    is wrong in a third way: maximum and percentile do not commute, and doing
    it that way lifts the band's floor off dry and widens it by around a
    tenth, which is the failure :func:`spread_fields` is written to avoid.

    Written as strided slices rather than a reshape. The obvious
    ``reshape(m, h//f, f, w//f, f).max(axis=(2, 4))`` reads the member stack
    along its fastest-moving axis in tiny hops and measured *slower* than not
    pooling at all - 158 ms against 136 ms on the full grid, where the slices
    below take 43 ms.

    A trailing row or column that does not fill a whole block is dropped: the
    grid it feeds is derived by :func:`pooled_axis`, which drops the same one.
    """
    if factor <= 1:
        return members
    values = np.asarray(members)
    rows = values.shape[-2] // factor * factor
    columns = values.shape[-1] // factor * factor
    values = values[..., :rows, :columns]

    pooled = values[..., 0::factor, 0::factor].copy()
    for row_offset in range(factor):
        for column_offset in range(factor):
            if row_offset or column_offset:
                np.maximum(pooled, values[..., row_offset::factor, column_offset::factor],
                           out=pooled)
    return pooled


def pooled_axis(values, factor: int):
    """The cell centres of the grid :func:`pool_members` produces.

    Each pooled cell covers ``factor`` source cells, so its centre is their
    mean - half a source cell off the first one, not on top of it. Getting this
    wrong would shift the whole spread layer against the rain it annotates.
    """
    if factor <= 1:
        return np.asarray(values, dtype=np.float64)
    axis = np.asarray(values, dtype=np.float64)
    whole = len(axis) // factor * factor
    return axis[:whole].reshape(-1, factor).mean(axis=1)


def spread_fields(members, reach_rows: int, reach_columns: int,
                  percentiles=SPREAD_PERCENTILES):
    """Percentiles of what each member puts *within reach* of every pixel.

    The map draws the probability-matched mean, which is a statement about the
    field: the pooled intensities of the whole ensemble, placed by the mean's
    spatial ranking. Percentiles taken at a single cell are a statement about
    that cell, and for showers they are dominated by the members disagreeing
    about *where* rather than *whether* - which is why the point forecasts'
    median sits at zero through a cycle the map paints rain in. A band built
    that way brackets a value it is not describing.

    Taking each member's maximum over a small neighbourhood first collapses the
    position disagreement into a spatial tolerance, so what comes out is "how
    hard could it rain within r of here, according to each member" - a field
    statement, like the one it accompanies. The radius is the whole trade:
    wider lifts the band's floor off dry but eventually lifts it past the field
    it describes. Measured over one cycle, the share of painted pixels whose
    value falls inside the band, against the share whose p25 is pinned at dry:

    ::

        radius   pmm inside band   p25 pinned dry   band width
        per-cell          94.0%            60.2%     3.08 mm/h
        3 km              90.6%            42.6%     4.86 mm/h
        10 km             82.6%            25.2%     7.49 mm/h
        20 km             66.3%            13.0%    10.99 mm/h

    Returned in the order given, so the caller can pack them without guessing.
    """
    near = np.array(members, dtype=np.float32, copy=True)
    scratch = np.empty_like(near)
    _dilate(near, reach_rows, 1, scratch)
    _dilate(near, reach_columns, 2, scratch)
    del scratch          # 48 MiB back before the sort asks for its own
    return _percentiles_of_sorted(near, percentiles)


def _percentiles_of_sorted(stack, percentiles):
    """Percentiles down axis 0, by sorting once instead of partitioning N times.

    ``np.percentile`` runs an independent partition per quantile, which for
    three quantiles over twenty members costs three passes where one sort would
    do. Sorting twenty values per column and reading off the interpolated
    positions is 3.1x faster on a full member stack, and matches numpy to 2e-6
    mm/h - float32 rounding in the interpolation, against a channel whose steps
    are 2.8% of the rate and source data quantised at 0.01 mm/h.

    Sorts ``stack`` in place: it is the dilated copy, which nothing else holds.
    Positions come from the member count rather than being written down for
    twenty, so a product that publishes a different ensemble size still gets
    the percentiles it asked for.
    """
    stack.sort(axis=0)
    count = stack.shape[0]
    fields = []
    for percentile in percentiles:
        position = percentile / 100 * (count - 1)
        lower = int(math.floor(position))
        upper = min(lower + 1, count - 1)
        weight = position - lower
        fields.append(stack[lower] if weight == 0 else
                      stack[lower] * (1 - weight) + stack[upper] * weight)
    return np.stack(fields).astype(np.float32)
