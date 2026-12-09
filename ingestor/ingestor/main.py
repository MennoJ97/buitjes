"""Poll KNMI, turn each published cycle into frames, publish a manifest.

Two sources share one timeline and one output grid:

* the seamless ensemble forecast, +5 min to +6 h (``nowcast`` / ``forecast``)
* the real-time radar composite for the recent past (``observed``)

The forecast defines the output grid, so observed frames can only be produced
once a forecast cycle has been seen. Frames from a different grid are discarded
rather than trusted, since the frontend stretches one canvas over one set of
corner coordinates.

The manifest is the contract with the Rust server, the web frontend and the
homepage widget. It is written last and atomically, so a reader either sees the
previous complete cycle or the new one, never a half-written mixture.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from dataclasses import replace
from types import SimpleNamespace

import numpy as np

from .blend import (
    BLANK_BETWEEN_WET_CELLS, REDUCER_LABELS, SPREAD_PERCENTILES, WET_MM_H,
    BlendFile, cell_reach, pool_members, pooled_axis, pooled_cell_reach,
    pooled_reach_km, reduce_members, repaired_steps, spread_fields,
)
from .config import Config
from .fallback import (
    HarmonieFile, RadarForecastFile, SplicedSource, is_model_parameter,
)
from .encode import (
    SPREAD_FLOOR_MM_H, decode_frame, encode_frame, encode_spread_frame, sample_frame,
)
from .knmi import KnmiClient, RateLimited
from .points import PERCENTILES, PointExtractor, current_conditions, summarise
from .radar import RadarFile, valid_time_from_filename
from .alerts import (
    AlertRunner, FallbackWatch, StallWatch, describe as describe_alert,
)
from .conditions import ATTRIBUTION as CONDITIONS_ATTRIBUTION, ConditionsSource
from .raster import MercatorResampler, StereographicResampler, TargetGrid
from . import gauges, plausibility, verify
from .health import FormatWatch, QualityWatch

log = logging.getLogger('ingestor')

MANIFEST_NAME = 'manifest.json'
GRID_NAME = 'grid.json'
FORECAST_PATTERN = re.compile(r'^p_(\d+)_(\d+)\.webp$')
OBSERVED_PATTERN = re.compile(r'^o_(\d+)\.webp$')
SPREAD_PATTERN = re.compile(r'^s_(\d+)_(\d+)\.webp$')

#: Keep observed frames a little past the display window so a browser still
#: loading the previous manifest does not start hitting 404s.
OBSERVED_GRACE_SECONDS = 900


def forecast_frame_name(reference_time: int, valid_time: int) -> str:
    # The reference time is part of the name so a re-forecast of the same valid
    # time gets a new URL: frames are served with immutable caching.
    return f'p_{reference_time}_{valid_time}.webp'


def spread_frame_name(reference_time: int, valid_time: int) -> str:
    # Same two stamps as the frame it accompanies, so the pair prunes together
    # and a re-forecast gets a new URL for both halves at once.
    return f's_{reference_time}_{valid_time}.webp'


def observed_frame_name(valid_time: int) -> str:
    # A measurement of a past instant does not change, so the valid time alone
    # identifies it - and the browser keeps it cached across forecast cycles.
    return f'o_{valid_time}.webp'


def write_atomic(directory: str, name: str, payload: bytes) -> None:
    handle, temporary = tempfile.mkstemp(dir=directory, prefix='.tmp-')
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(payload)
        os.replace(temporary, os.path.join(directory, name))
    except BaseException:
        os.unlink(temporary)
        raise


# ------------------------------------------------------------------ forecast


def _same_extent(one: MercatorResampler, other: MercatorResampler, tolerance: float) -> bool:
    return all(abs(getattr(one, edge) - getattr(other, edge)) <= tolerance
               for edge in ('west', 'east', 'south', 'north'))


def spread_plan(source, resampler: MercatorResampler, config: Config):
    """How the spread layer gets built: ``(factor, reach, resampler)``.

    The band is a statement about a neighbourhood - "how hard could it rain
    within SPREAD_RADIUS_KM of here" - so drawing it at the rain layer's own
    1 km is finer than the quantity means, and it was costing half of every
    cycle: the dilation over a full member stack, then a lossless WebP of three
    busy channels. Pooling the members first makes both cheaper by the square
    of the factor.

    The reach is worked out against the *pooled* cell size rather than divided
    down from the full-resolution one. Halving ``(3, 4)`` by integer division
    gives ``(1, 2)``, which is a 2 km radius wearing a 3 km label; recomputing
    gives ``(2, 2)``, and SPREAD_RADIUS_KM keeps meaning what it says.

    The two layers have to describe the same rectangle, because the frontend
    stretches both across one set of corner coordinates. The pooled grid is
    built from cell centres half a source cell in from the originals, which
    lands on the same outer edges when the crop starts on a whole block - the
    ordinary case, and exactly true for an uncropped domain. A crop that
    starts on an odd row would snap the pooled grid outward by up to one source
    cell and shift the band against the rain underneath it, so that case falls
    back to full resolution rather than publishing a layer that is quietly a
    kilometre out.
    """
    if config.spread_radius_km is None:
        return 1, None, None

    dlat = float(source.lat[1] - source.lat[0])
    dlon = float(source.lon[1] - source.lon[0])
    # The middle of the domain: longitude cells shrink towards the pole, so one
    # reach for all of them is a compromise, and the middle is least wrong.
    middle = float(source.lat[len(source.lat) // 2])

    factor = config.spread_downsample
    spread_resampler = resampler
    if factor > 1:
        try:
            candidate = MercatorResampler(
                pooled_axis(source.lat, factor), pooled_axis(source.lon, factor),
                (resampler.west, resampler.south, resampler.east, resampler.north),
                out_height=max(1, resampler.height // factor),
            )
        except (ValueError, IndexError) as error:
            # Pooled past the point where there is a grid left to resample onto
            # - a big factor against a small crop. Both types on purpose: a
            # factor that merely undershoots the two cells a resampler needs
            # raises ValueError, while one that empties the axis outright fails
            # earlier and differently. Nothing here is worth failing a cycle
            # over; the layer is a nicety and full resolution works.
            log.warning('spread: cannot pool %dx on this grid (%s); '
                        'publishing the spread layer at full resolution',
                        factor, error)
            candidate = None
        if candidate is not None and _same_extent(resampler, candidate, abs(dlon) / 10):
            spread_resampler = candidate
        else:
            if candidate is not None:
                log.warning(
                    'spread: a %dx pooled grid does not line up with the crop '
                    '(%s vs %s); publishing the spread layer at full resolution',
                    factor, resampler.target.signature(), candidate.target.signature(),
                )
            factor = 1

    # Counting the pooling block, which is itself a dilation - see
    # :func:`ingestor.blend.pooled_cell_reach` for what going without
    # that correction does to the band.
    reach = pooled_cell_reach(config.spread_radius_km, dlat, dlon, middle, factor)
    return factor, reach, spread_resampler


def published_steps(valid_times, reference_time: int, config: Config) -> set[int]:
    """The valid times worth a frame of their own.

    KNMI publishes 72 five-minute steps out to +6 h. The last two hours of that
    were half the bytes and most of the CPU of a cycle, and a five-minute
    cadence four hours out is a precision the blend does not have that far
    ahead - past the nowcast horizon it is essentially the hourly HARMONIE
    ensemble, and the intermediate steps are interpolation dressed as forecast.
    So: every step inside the full-cadence window, then one every
    ``tail_step_minutes`` after it.

    Walked against the stamps rather than derived from a modulus, so it holds
    up against a source cadence that is not five minutes and against a cycle
    with a gap already in it. What it promises is not a spacing it always
    achieves - it cannot fill a hole KNMI left, and a step dropped by
    :func:`ingestor.blend.repaired_steps` afterwards leaves one too. The
    promise is that it never passes over a step that would have made the
    spacing better: anything skipped is within one tail step of the step last
    kept, so keeping it could only have made the timeline denser than asked.
    """
    if config.tail_step_minutes <= 0:
        return set(valid_times)  # thinning switched off; publish everything
    window = reference_time + config.full_cadence_minutes * 60
    spacing = config.tail_step_minutes * 60
    kept, last = set(), None
    for valid_time in valid_times:
        if valid_time <= window or last is None or valid_time - last >= spacing:
            kept.add(valid_time)
            last = valid_time
    return kept


def radar_fetcher(client: KnmiClient, config: Config):
    """A ``fetch_radar`` for the plausibility check, bound to the KNMI client.

    The newest RTCOR file from MAX_RADAR_AGE_S before the reference time to
    its first step, resampled onto the grid asked for. Held in memory, not
    written as an observed frame: the grid it is asked for is the forecast's,
    and the observed set on disk must stay on the published one.
    """
    def fetch(reference_time: int, target: TargetGrid):
        oldest = reference_time - plausibility.MAX_RADAR_AGE_S
        names = client.newest_filenames(config.observed_dataset, config.observed_version, 6)
        usable = sorted(((valid_time_from_filename(n), n) for n in names
                         if valid_time_from_filename(n) is not None
                         and oldest <= valid_time_from_filename(n) <= reference_time + 300),
                        reverse=True)
        if not usable:
            return None
        valid_time, name = usable[0]
        with tempfile.TemporaryDirectory() as scratch:
            path = client.download(config.observed_dataset, config.observed_version,
                                   name, os.path.join(scratch, name))
            with RadarFile(path) as radar:
                resample = StereographicResampler(target, radar.proj4, radar.corners,
                                                  radar.columns, radar.rows, radar.pixel_size)
                values, measured = resample(*radar.rate_and_validity())
        return valid_time, values, measured
    return fetch


def build_forecast(path: str, config: Config, conditions=None, alert_runner=None,
                   client: KnmiClient | None = None):
    """Decode one forecast cycle into frames. Returns (frames, meta, grid).

    Weighs the first step against the radar before anything is written, and
    raises :class:`~ingestor.plausibility.ImplausibleCycle` instead of building
    a cycle whose units have gone wrong; run_once treats that like any cycle it
    cannot read. Here and not in build_from_source: the stand-in reaches that
    too, and its radar half *is* the radar.
    """
    with BlendFile(path) as source:
        log.info('forecast %s: reading %s', source.reference_time, source.reading)
        resampler = MercatorResampler(source.lat, source.lon, config.crop_bounds,
                                      config.output_height)
        try:
            ratio = plausibility.check_first_step(
                source, resampler, config,
                fetch_radar=radar_fetcher(client, config) if client is not None else None,
                previous=gauges.recent_guard_ratio(config, source.reference_time))
        except plausibility.ImplausibleCycle as error:
            # Kept, and KNMI's first hour parked for the gauges, *because* it
            # is refused: the guard judges by the radar, and the radar can be
            # the one that is wrong (2026-12-09). The gauges settle it later.
            gauges.record_guard(config, source.reference_time, 'refused',
                                error.ratio, str(error))
            gauges.remember_knmi(config, source, resampler)
            raise
        gauges.record_guard(config, source.reference_time,
                            'unjudged' if ratio is None else 'passed', ratio)
        gauges.remember_knmi(config, source, resampler)
        return build_from_source(source, config, conditions, alert_runner)


def build_from_source(source, config: Config, conditions=None, alert_runner=None):
    """Decode one already-open cycle into frames. Returns (frames, meta, grid).

    Split from :func:`build_forecast` so the deterministic stand-in in
    :mod:`ingestor.fallback` reaches exactly this code. It touches ``source``
    only through the interface :class:`~ingestor.blend.BlendFile` publishes, so
    the cadence, the point extraction, the frame naming and the manifest are
    the same work on either product rather than two versions that drift.
    """
    resampler = MercatorResampler(
        source.lat, source.lon, config.crop_bounds, config.output_height
    )
    log.info(
        'forecast %s: %d steps, %d members, output %dx%d',
        source.reference_time, len(source), source.member_count,
        resampler.width, resampler.height,
    )

    # Cells, not kilometres, and worked out once: the grid is regular, so
    # the reach is the same for every pixel and every timestep.
    factor, reach, spread_resampler = spread_plan(source, resampler, config)

    extractor = PointExtractor(
        config.widget_locations, source.lat, source.lon, config.neighbourhood_km,
        # So it can read the reduced field, which is cropped where its own
        # cells are indices into the full KNMI grid.
        crop_origin=resampler.origin,
        # And the band, which is on the spread layer's coarser grid.
        nearby_scale=factor,
    )

    if reach is not None:
        # The covered radius as well as the asked-for one: on a pooled grid
        # they round apart, and a band a kilometre wider than its label is
        # worth seeing in the log rather than inferring from the picture.
        covered = pooled_reach_km(
            reach, float(source.lat[1] - source.lat[0]),
            float(source.lon[1] - source.lon[0]),
            float(source.lat[len(source.lat) // 2]), factor)
        log.info('spread: %.1f km is %d x %d cells (covering %.1f x %.1f km) '
                 'on a %dx%d grid, %dx pooled',
                 config.spread_radius_km, *reach, *covered,
                 spread_resampler.width, spread_resampler.height, factor)

    nowcast_until = source.reference_time + config.nowcast_minutes * 60
    wanted = published_steps(source.valid_times, source.reference_time, config)
    if len(wanted) < len(source):
        log.info('cadence: every step to +%d min, then one every %d min '
                 '(%d of %d steps published)',
                 config.full_cadence_minutes, config.tail_step_minutes,
                 len(wanted), len(source))
    frames = []
    written = 0
    spread_written = 0
    estimated_steps = 0
    wet_anywhere = False
    # One read serves both outputs: the reduced field for the map and, while
    # the members are still in memory, the point samples. Timesteps KNMI
    # published without an ensemble behind them are stood in for or dropped
    # before they get here; see :func:`ingestor.blend.repaired_steps`.
    for valid_time, members, estimated in repaired_steps(source):
        # Every step, published or not, and only until the first rain: on a
        # wet day this costs one pass over one step.
        if not wet_anywhere:
            wet_anywhere = bool(members.any())
        # Before the reduction, the dilation and the two encodes, which is
        # all of the expensive work: a step nobody publishes should cost no
        # more than the read that proved it sound. The read itself stays -
        # a dead step is stood in for by the members either side of it in
        # the *source*, so those have to be looked at whether or not they
        # are published themselves.
        if valid_time not in wanted:
            continue
        # Cropped before reducing, not after: pmm pools every value it is
        # given, so the reduction has to see exactly what will be published
        # and nothing else.
        reduced = reduce_members(resampler.crop(members), config.ensemble_stat)
        # Computed once and used twice: the point documents sample it at
        # their own cells, the frames carry it for every pixel.
        # Pooled first, so the dilation and the sort run on a quarter of
        # the array at 2x. The maximum is the pool that belongs here: see
        # :func:`ingestor.blend.pool_members`. Percentiles are still taken
        # across members, inside spread_fields, and are not pooled at all.
        nearby = (spread_fields(pool_members(members, factor), *reach)
                  if reach else None)
        # Three outputs off one read: the members for the point
        # percentiles, the field they were reduced into, and the
        # neighbourhood band that makes a usable line at a location.
        extractor.observe(valid_time, members, field=reduced, nearby=nearby,
                          estimated=estimated)
        field = resampler(reduced)
        payload = encode_frame(field, config.max_precip)
        name = forecast_frame_name(source.reference_time, valid_time)
        write_atomic(config.frame_dir, name, payload)
        written += len(payload)
        frame = {
            't': valid_time,
            'kind': 'nowcast' if valid_time <= nowcast_until else 'forecast',
            'file': name,
        }
        if reach is not None:
            # Same members, still in memory: the spread costs a dilation and
            # a percentile rather than a second read of the file. Dilated
            # before the crop, so a pixel at the crop edge still sees the
            # neighbours that exist just outside it.
            spread = [spread_resampler(spread_resampler.crop(percentile))
                      for percentile in nearby]
            spread_payload = encode_spread_frame(spread, config.max_precip)
            spread_name = spread_frame_name(source.reference_time, valid_time)
            write_atomic(config.frame_dir, spread_name, spread_payload)
            spread_written += len(spread_payload)
            frame['spread'] = spread_name
        # Present only when true: a reader that has never heard of the flag
        # reads exactly what it read before, and one that has can say so.
        if estimated:
            frame['estimated'] = True
            estimated_steps += 1
        frames.append(frame)

    log.info('forecast %s: wrote %d frames, %.1f MiB%s%s',
             source.reference_time, len(frames), written / 1024 / 1024,
             f' + {spread_written / 1024 / 1024:.1f} MiB spread' if spread_written else '',
             f' ({estimated_steps} estimated)' if estimated_steps else '')
    # Against the steps meant for publication, not every step in the file:
    # one deliberately thinned away is not a gap anybody needs telling about.
    dropped = len(wanted) - len(frames)
    if dropped:
        log.warning('forecast %s: %d of %d steps had nothing to stand in for them '
                    'and are published as a gap in the timeline',
                    source.reference_time, dropped, len(wanted))
    if not wet_anywhere:
        note_dry_cycle(config, source.reference_time)

    publish_points(config, source, extractor, conditions, alert_runner)

    meta = {
        'reference_time': source.reference_time,
        # Taken from the source when it offers its own words. The stand-in in
        # :mod:`ingestor.fallback` is one deterministic run, and describing it
        # as a probability-matched mean of one member would be a sentence that
        # is technically true and entirely misleading.
        'product': getattr(source, 'product_label', None) or (
            f'{REDUCER_LABELS[config.ensemble_stat]} of '
            f'{source.member_count} ensemble members'),
        # Carried in meta rather than recomputed in publish(), which never sees
        # the source and so cannot tell which product it is labelling.
        'reducer': getattr(source, 'reducer_label', None)
        or REDUCER_LABELS[config.ensemble_stat],
        # What the second file on each frame holds, and how to read it. The
        # frames are useless without this: three bytes on a log scale say
        # nothing about which percentile or how far around each pixel.
        'spread': None if reach is None else {
            'radius_km': config.spread_radius_km,
            'percentiles': list(SPREAD_PERCENTILES),
            'channels': ['r', 'g', 'b'],
            'encoding': 'log8',
            'floor_mm_h': SPREAD_FLOOR_MM_H,
            'max_mm_h': config.max_precip,
            'shape': 'square',
            # The band's own raster size, which is not the manifest's when
            # the layer is pooled. Both cover the same corner coordinates,
            # so a shader sampling in normalised coordinates needs nothing
            # from this - but anything reading a *pixel* does, and reading
            # it at the rain layer's size lands somewhere else entirely.
            'width': spread_resampler.width,
            'height': spread_resampler.height,
            'downsample': factor,
        },
        # Coordinates too: a client that knows where the user clicked can
        # then pick the nearest published location without another request.
        'points': [
            {'name': location.name, 'lat': location.lat, 'lon': location.lon}
            for location in extractor.locations
        ],
    }
    # Last, once every frame of the cycle is on disk: from here on its frames
    # are held back from pruning until the radar has scored them.
    verify.record_cycle(config, source, meta, frames, extractor)
    gauges.remember_published(config, resampler.target, source.reference_time, FRAME_NAMES)
    return frames, meta, resampler.target


def note_dry_cycle(config: Config, reference_time: int):
    """Log what the radar saw when a whole cycle forecasts no rain anywhere.

    Log only, on purpose. A cycle that is zero everywhere is usually just a dry
    evening. It is also what a KNMI file that lost its contents would look like,
    and the radar can tell the two apart only up to a point. pySTEPS can set
    aside a radar picture with too little rain in it and let the model speak
    alone, so scattered showers under a dry forecast are sometimes KNMI's own
    call, and where KNMI draws that line is not known here. Rejecting cycles on
    a guess at it would drop good forecasts, the same kind of mistake as the
    one fixed on 24 September 2026. So this collects the numbers instead:
    INFO when the radar has a little rain, WARNING once it holds as much as
    :data:`~ingestor.blend.BLANK_BETWEEN_WET_CELLS` says real rain is.

    Reads the newest observed frame at or before the cycle's reference time,
    up to fifteen minutes back, off disk as :func:`measured_history` does.
    Frames are ~1 km pixels on the published crop, close enough to the blend's
    cells for one yardstick to serve both. Returns
    ``(frame_time, wet_pixels, peak_mm_h)``, or None when there was no frame
    to read.
    """
    candidates = [t for t in existing_observed_times(config)
                  if reference_time - 900 <= t <= reference_time]
    if not candidates:
        log.info('forecast %s: dry everywhere, no observed frame to compare it with',
                 reference_time)
        return None
    frame_time = max(candidates)
    path = os.path.join(config.frame_dir, observed_frame_name(frame_time))
    try:
        with open(path, 'rb') as handle:
            values, measured = decode_frame(handle.read(), config.max_precip)
    except (OSError, ValueError) as error:
        log.warning('forecast %s: dry everywhere; could not read %s (%s)',
                    reference_time, path, error)
        return None

    wet = measured & (values >= WET_MM_H)
    wet_pixels = int(np.count_nonzero(wet))
    peak = float(values[measured].max(initial=0.0))
    if wet_pixels >= BLANK_BETWEEN_WET_CELLS:
        log.warning('forecast %s: dry everywhere, but the radar at %d has %d wet '
                    'pixels peaking at %.1f mm/h', reference_time, frame_time,
                    wet_pixels, peak)
    elif wet_pixels:
        log.info('forecast %s: dry everywhere; the radar at %d has %d wet pixels '
                 'peaking at %.1f mm/h', reference_time, frame_time, wet_pixels, peak)
    return frame_time, wet_pixels, peak


def point_file_name(name: str) -> str:
    return f'point_{name}.json'


def current_file_name(name: str) -> str:
    return f'current_{name}.json'


def publish_points(config: Config, source, extractor: PointExtractor,
                   conditions=None, alert_runner=None) -> None:
    """Write one point forecast per configured location, and act on alert rules."""
    if not extractor:
        return

    for index, location in enumerate(extractor.locations):
        series = extractor.series_for(index)
        document = {
            'generated_at': int(time.time()),
            'reference_time': source.reference_time,
            'location': {'name': location.name, 'lat': location.lat, 'lon': location.lon},
            'precipitation': {
                'unit': 'mm/h',
                'members': source.member_count,
                'percentiles': list(PERCENTILES),
                # What each entry's `field` is, so a reader drawing it can name
                # it rather than calling every central number a median.
                'field_product': (getattr(source, 'reducer_label', None)
                                  or REDUCER_LABELS[config.ensemble_stat]),
                # What the `nearby_*` keys are a radius of. Absent with the
                # spread layer switched off, and so are the keys.
                'nearby_radius_km': config.spread_radius_km,
                # What `probability_nearby` in each entry is the radius of.
                'neighbourhood_km': extractor.neighbourhood_km,
                'series': series,
            },
            'summary': summarise(series, source.reference_time,
                                 extractor.neighbourhood_km, config.max_precip,
                                 members=source.member_count),
            'source': {
                # The stand-in names the two datasets it actually read, so a
                # saved point document still says where its numbers came from.
                'dataset': getattr(source, 'dataset_label', None) or config.dataset,
                'version': config.version,
                'fallback': bool(getattr(source, 'is_fallback', False)),
                'attribution': 'KNMI (CC BY 4.0)',
            },
        }

        blocks = conditions.for_location(location) if conditions else None
        if blocks:
            blocks = dict(blocks)
            outlook = blocks.get('precipitation_outlook')
            if outlook and series:
                # KNMI is better inside its own horizon, so the outlook only
                # covers what lies beyond it.
                knmi_ends = series[-1]['t']
                outlook['series'] = [
                    entry for entry in outlook['series'] if entry['t'] > knmi_ends
                ]
                if not outlook['series']:
                    blocks.pop('precipitation_outlook')
            document.update(blocks)
            document['conditions_source'] = {
                'model': conditions.model,
                'step': 'hourly',
                'percentiles': list(PERCENTILES),
                'attribution': CONDITIONS_ATTRIBUTION,
            }
        write_atomic(
            config.frame_dir, point_file_name(location.name), json.dumps(document).encode()
        )
        write_atomic(
            config.frame_dir, current_file_name(location.name),
            json.dumps(current_conditions(document)).encode(),
        )

        # After the write, not before: an alert that arrives while the forecast
        # it describes is still half-published sends the reader to a page that
        # disagrees with it.
        if alert_runner is not None:
            for event in alert_runner.consider(document):
                title, body = describe_alert(event, time.time())
                log.info('alert sent: %s — %s', title, body)

    if alert_runner is not None:
        alert_runner.save()

    log.info('point forecasts published for %s',
             ', '.join(location.name for location in extractor.locations))


# ------------------------------------------------------------------ observed


def wanted_observed_times(reference_time: int, config: Config) -> set[int]:
    """The 5-minute stamps the history window should contain."""
    if config.history_minutes <= 0:
        return set()
    latest = reference_time - (reference_time % 300)
    count = config.history_minutes // 5
    return {latest - step * 300 for step in range(count + 1)}


def existing_observed_times(config: Config) -> set[int]:
    found = set()
    for entry in os.listdir(config.frame_dir):
        match = OBSERVED_PATTERN.match(entry)
        if match:
            found.add(int(match.group(1)))
    return found


def fetch_observed(client: KnmiClient, config: Config, grid: TargetGrid,
                   reference_time: int):
    """Download and convert missing observed frames.

    Returns ``(added, still_missing)``, where ``still_missing`` counts only
    frames KNMI actually has. A stamp the platform never published — a radar
    outage, say — must not count as missing, or the loop would treat history as
    permanently incomplete and keep polling at the impatient interval forever.

    Only a few are fetched per cycle: each one costs an API call to resolve its
    download URL, and KNMI's rate limiting is strict enough that a dozen in a row
    reliably trips it. History therefore fills in over the first few cycles.
    """
    if config.history_minutes <= 0:
        return 0, 0

    missing = wanted_observed_times(reference_time, config) - existing_observed_times(config)
    if not missing:
        return 0, 0

    available = client.newest_filenames(
        config.observed_dataset, config.observed_version, config.history_minutes // 5 + 2
    )
    by_time = {
        valid_time_from_filename(name): name
        for name in available
        if valid_time_from_filename(name) is not None
    }
    candidates = sorted(
        ((t, name) for t, name in by_time.items() if t in missing),
        reverse=True,  # newest first: the most useful history
    )

    added = 0
    resampler = None
    for valid_time, filename in candidates[: config.observed_max_fetch]:
        with tempfile.TemporaryDirectory() as scratch:
            downloaded = client.download(
                config.observed_dataset, config.observed_version,
                filename, os.path.join(scratch, filename),
            )
            with RadarFile(downloaded) as source:
                if resampler is None:
                    resampler = StereographicResampler(
                        grid, source.proj4, source.corners,
                        source.columns, source.rows, source.pixel_size,
                    )
                    log.info('observed: radar covers %.0f%% of the output grid',
                             resampler.coverage * 100)
                rate, valid = source.rate_and_validity()
                field, measured = resampler(rate, valid)
                payload = encode_frame(field, config.max_precip, measured)
                write_atomic(config.frame_dir, observed_frame_name(source.valid_time), payload)
                added += 1

    still_missing = len(candidates) - added
    unavailable = len(missing) - len(candidates)
    log.info('observed: added %d frames (%d still to fetch%s)', added, still_missing,
             f', {unavailable} not published by KNMI' if unavailable else '')
    return added, still_missing


def observed_frames(config: Config, reference_time: int):
    """Manifest entries for the observed frames currently on disk."""
    wanted = wanted_observed_times(reference_time, config)
    present = sorted(t for t in existing_observed_times(config) if t in wanted)
    return [{'t': t, 'kind': 'observed', 'file': observed_frame_name(t)} for t in present]


def measured_history(config: Config, grid: TargetGrid, reference_time: int) -> dict:
    """The measured rain rate at each configured location, frame by frame.

    Read back off the published observed frames rather than sampled while they
    were being made. The frames are the record: they arrive out of order, they
    fill in over several cycles, and they survive a restart - so a store built
    alongside them would have to be kept in step with all of that, and would
    still start empty on a container that had just come up. Decoding thirteen
    small frames once a cycle costs a fraction of what encoding one of them
    does, and it makes this a pure function of what is on disk.

    Sampled at the location's own pixel and nowhere near it. The ensemble series
    beside this one publishes a neighbourhood because a neighbourhood is what
    twenty members are for; a measurement has no members, and the honest answer
    for one is what the radar saw here. `None` - a pixel no radar looked at - is
    published as a gap rather than as dry, the same call the frontend makes when
    it reads these frames itself.

    Returns ``{name: [{'t', 'measured'}, ...]}``, ascending, locations outside
    the published domain omitted.
    """
    if config.history_minutes <= 0 or not config.widget_locations:
        return {}

    names, pixels = [], []
    for location in config.widget_locations:
        pixel = grid.pixel_for(location.lon, location.lat)
        if pixel is None:
            # Not an error and not worth a warning every cycle: PointExtractor
            # has already refused any location outside the *forecast* domain, so
            # this is one inside it and outside the crop that gets published.
            continue
        names.append(location.name)
        pixels.append(pixel)
    if not pixels:
        return {}

    history = {name: [] for name in names}
    present = wanted_observed_times(reference_time, config) & existing_observed_times(config)
    for valid_time in sorted(present):
        path = os.path.join(config.frame_dir, observed_frame_name(valid_time))
        try:
            with open(path, 'rb') as handle:
                values = sample_frame(handle.read(), config.max_precip, pixels)
        except (OSError, ValueError) as error:
            # A frame pruned or rewritten under us costs one step, and a step
            # with no measurement is already what a gap in the series means.
            log.warning('observed: could not sample %s (%s)', path, error)
            continue
        for name, value in zip(names, values):
            if value is not None:
                history[name].append({'t': valid_time, 'measured': round(value, 2)})
    return history


def publish_measured_history(config: Config, grid: TargetGrid, reference_time: int) -> None:
    """Put the measured hour in front of the forecast in the point documents.

    Written here rather than in :func:`publish_points` because the two halves
    move on different clocks. The forecast half comes out of members that are
    only in memory while a cycle is being decoded, once every five minutes; the
    measured half is a radar frame that lands on its own schedule, sometimes
    with no forecast cycle behind it at all, and the newest one always arrives
    just *after* the cycle that published the document. Composing them together
    at publication time would leave a five-minute hole at exactly the join a
    reader looks at first - "is it raining now" - and would leave the answer
    frozen between forecast cycles.

    Only the measured prefix is touched. The summary, the alert evaluation and
    the `current_<name>.json` headline are the forecast's own and are not
    reconsidered: they answer questions about what is coming, and a document
    that grew an hour of history has not changed any of them.

    Idempotent by construction - the previous prefix is dropped before the new
    one goes on - so a document cannot collect the same hour twice as the window
    slides, and a cycle that publishes no new radar can run through this safely.
    """
    written = []
    for name, measured in measured_history(config, grid, reference_time).items():
        path = os.path.join(config.frame_dir, point_file_name(name))
        try:
            with open(path, 'rb') as handle:
                document = json.loads(handle.read())
        except (OSError, ValueError):
            continue  # no document for this location yet; the next cycle writes one
        # Only this cycle's document. An older one is about to be replaced, and
        # splicing the current hour onto a forecast that has already expired
        # would publish two different reference times in one series.
        if document.get('reference_time') != reference_time:
            continue
        block = document.get('precipitation')
        if not block:
            continue
        forecast = [entry for entry in block['series'] if 'measured' not in entry]
        block['series'] = measured + forecast
        write_atomic(config.frame_dir, point_file_name(name), json.dumps(document).encode())
        written.append(f'{name} {len(measured)}')

    # The step counts, because a short one is the visible symptom of history
    # that has not finished filling in - and the only place it shows.
    if written:
        log.info('measured history published: %s', ', '.join(written))


# ------------------------------------------------------------------ retention


def observable_since(config: Config, reference_time: int) -> int:
    """The oldest moment a radar frame can still be fetched for.

    :func:`fetch_observed` only looks inside the history window, so a moment
    older than this that has no frame on disk will never get one.
    """
    return reference_time - config.history_minutes * 60 - OBSERVED_GRACE_SECONDS


def oldest_observed_time(config: Config, reference_time: int) -> int:
    """The oldest observed frame :func:`prune` keeps.

    With verification on that is six hours back, not one. The radar at a
    cycle's own reference time is the "nothing moves" forecast its scores are
    compared against, and the cycle's last lead is six hours out. It is about
    a megabyte of small frames, and every reader except verification only looks
    inside the history window, so the extra frames are never published.
    """
    since = observable_since(config, reference_time)
    if verify.enabled(config):
        since = min(since, reference_time - verify.OBSERVED_KEEP_SECONDS)
    return since


def prune(config: Config, keep_references: set[int], reference_time: int,
          hold=frozenset()) -> None:
    """Remove frames nothing will read again.

    ``hold`` is a set of ``(reference, valid)`` forecast frames to keep past
    their cycle, because verification has not scored them yet. Their spread
    frames are held too.
    """
    oldest_observed = oldest_observed_time(config, reference_time)
    removed = 0
    for entry in os.listdir(config.frame_dir):
        forecast = FORECAST_PATTERN.match(entry) or SPREAD_PATTERN.match(entry)
        observed = OBSERVED_PATTERN.match(entry)
        stale = (
            (forecast and int(forecast.group(1)) not in keep_references
             and (int(forecast.group(1)), int(forecast.group(2))) not in hold)
            or (observed and int(observed.group(1)) < oldest_observed)
        )
        if stale:
            try:
                os.unlink(os.path.join(config.frame_dir, entry))
                removed += 1
            except FileNotFoundError:
                pass
    if removed:
        log.info('pruned %d stale frames', removed)


def existing_forecast_frames(config: Config) -> set[tuple[int, int]]:
    """Every ``(reference, valid)`` forecast frame on disk, current or held."""
    found = set()
    for entry in os.listdir(config.frame_dir):
        match = FORECAST_PATTERN.match(entry)
        if match:
            found.add((int(match.group(1)), int(match.group(2))))
    return found


#: How :mod:`ingestor.verify` finds a frame, without importing this module.
FRAME_NAMES = SimpleNamespace(forecast=forecast_frame_name, spread=spread_frame_name,
                              observed=observed_frame_name)


def known_reference_times(config: Config) -> set[int]:
    found = set()
    for entry in os.listdir(config.frame_dir):
        match = FORECAST_PATTERN.match(entry)
        if match:
            found.add(int(match.group(1)))
    return found


def primary_height(config: Config) -> int | None:
    """The row count of the last grid a *primary* cycle published, if known.

    Recorded so the stand-in can be built at the same resolution, which is what
    keeps a switchover from discarding the measured hour. Persisted rather than
    held in memory because the restart worth surviving is the one that happens
    mid-outage, when there is no primary cycle to relearn it from.
    """
    try:
        with open(os.path.join(config.frame_dir, GRID_NAME)) as handle:
            recorded = json.load(handle).get('primary_height')
    except (OSError, ValueError):
        return None
    return int(recorded) if recorded else None


def reconcile_grid(config: Config, grid: TargetGrid, primary: bool = False) -> None:
    """Drop observed frames if the output grid has changed under them.

    They are resampled onto the forecast's grid, so a changed domain would leave
    them silently misaligned rather than merely stale.

    ``primary`` says this grid came from the real product rather than the
    stand-in, and is the only thing that updates the remembered height. A
    stand-in that had to fall back to its native resolution must not overwrite
    the target it was trying to hit.
    """
    path = os.path.join(config.frame_dir, GRID_NAME)
    signature = grid.signature()
    recorded = primary_height(config)
    try:
        with open(path) as handle:
            previous = json.load(handle).get('signature')
    except (OSError, ValueError):
        previous = None

    if previous is not None and previous != signature:
        log.warning('output grid changed (%s -> %s); discarding observed frames',
                    previous, signature)
        for entry in os.listdir(config.frame_dir):
            if OBSERVED_PATTERN.match(entry):
                os.unlink(os.path.join(config.frame_dir, entry))

    height = grid.height if primary else recorded
    if previous != signature or height != recorded:
        write_atomic(config.frame_dir, GRID_NAME, json.dumps(
            {'signature': signature, 'primary_height': height}).encode())


# ------------------------------------------------------------------ loop


def knmi_datasets(config: Config) -> list[dict]:
    """The KNMI datasets this deployment reads, by name and version.

    Published alongside the human-readable `dataset` label because that label
    is prose — in fallback mode it is two names joined by a plus — and the
    About dialog builds dataset-page links out of it. Names and versions belong
    in their own field, where a client can slug them without guessing.
    """
    datasets = [{'dataset': config.dataset, 'version': config.version,
                 'kind': 'forecast'}]
    if config.history_minutes > 0:
        datasets.append({'dataset': config.observed_dataset,
                         'version': config.observed_version,
                         'kind': 'observed'})
    return datasets


def standby_datasets(config: Config) -> list[dict]:
    """The two the stand-in would splice, or none with the stand-in disabled.

    Listed whether or not it is currently on air: the About dialog says what
    happens when the ensemble goes quiet, which is worth reading *before* it
    does.
    """
    if not config.fallback_after:
        return []
    return [
        {'dataset': config.fallback_nowcast_dataset,
         'version': config.fallback_nowcast_version, 'kind': 'nowcast'},
        {'dataset': config.fallback_model_dataset,
         'version': config.fallback_model_version, 'kind': 'model'},
    ]


def publish(config: Config, grid: TargetGrid, meta: dict, frames: list) -> None:
    frames = sorted(frames, key=lambda frame: frame['t'])
    manifest = {
        'generated_at': int(time.time()),
        'reference_time': meta['reference_time'],
        'bounds': grid.bounds,
        'width': grid.width,
        'height': grid.height,
        'max_precip_mm_h': config.max_precip,
        'source': {
            'dataset': meta.get('dataset') or config.dataset,
            'version': config.version,
            # True only while the deterministic stand-in is on air. Clients
            # badge it rather than silently drawing a spreadless forecast that
            # looks like the real one having an unusually confident day.
            'fallback': bool(meta.get('fallback')),
            'product': meta['product'],
            # The same thing in two lengths on purpose. `product` names the
            # member count for the About dialog; `reducer` is what to call the
            # number itself, under a value in a tooltip where "of 20 ensemble
            # members" is noise. The point documents publish this short one too,
            # so a reader gets the same words whichever route they came by.
            'reducer': meta.get('reducer') or REDUCER_LABELS[config.ensemble_stat],
            'observed': config.observed_dataset if config.history_minutes > 0 else None,
            # Machine-readable companions to `dataset` / `observed` above: what
            # is being read now, and what stands in when it stops.
            'datasets': knmi_datasets(config),
            'standby': standby_datasets(config),
            'attribution': 'KNMI (CC BY 4.0)',
        },
        'points': meta.get('points', []),
        'spread': meta.get('spread'),
        'frames': frames,
    }
    write_atomic(config.frame_dir, MANIFEST_NAME, json.dumps(manifest).encode())


def _one_line(error, limit: int = 200) -> str:
    """An exception as one short line, for a phone notification."""
    text = f'{type(error).__name__}: {error}'.replace('\n', ' ')
    return text if len(text) <= limit else text[:limit - 1] + '…'


class State:
    def __init__(self):
        self.started_at: float = time.time()
        self.last_forecast_file: str | None = None
        self.forecast_frames: list = []
        self.meta: dict | None = None
        self.grid: TargetGrid | None = None
        self.published: tuple | None = None
        self.backfilling: bool = False
        # Tracked apart from `meta` because in fallback mode `meta` describes
        # the stand-in, which is always fresh — asking it how old the primary
        # is would answer "not old at all" and flap straight back.
        self.primary_reference: int | None = None
        self.fallback_active: bool = False
        self.last_fallback_run: str | None = None
        # The newest primary file, when it downloaded but could not be built.
        # Proof of an outage rather than a cold start; see primary_is_stale.
        self.primary_unreadable: str | None = None
        self.primary_problem: str | None = None  # why, in one line, for the alert
        # True when the file read fine and the radar check refused it: a
        # different outage from a file that cannot be read, and worded so.
        self.primary_refused: bool = False


def seconds_until_next_publication(config: Config, state: State, now: float) -> float:
    """How long to wait before it is worth asking KNMI for a new file.

    KNMI considers repeated blind polling abuse of the platform, so instead of a
    fixed interval this waits for the moment the next cycle is actually due:
    one source interval after the last one we ingested, plus the lag between a
    cycle's nominal time and its file appearing. Steady state is therefore one
    request per published file rather than several per file.
    """
    if state.meta is None:
        return 0.0  # nothing ingested yet; look immediately
    if state.backfilling:
        # History is still filling in, and that needs requests of its own.
        return config.poll_retry

    due = state.meta['reference_time'] + config.source_interval + config.publish_lag
    remaining = due - now
    # Already past due means the file is late; ask again politely rather than
    # hammering, since it will appear when it appears.
    return remaining if remaining > 0 else config.poll_retry


def latest_model_file(client: KnmiClient, config: Config) -> str | None:
    """The newest file for the one HARMONIE parameter the stand-in reads.

    A run publishes ~22 parameters at once, so the newest file overall is
    usually the wrong one. Asked for by page rather than by name because the
    run that is current changes hourly, and a guessed filename would be a
    request spent to learn nothing on the hour it is wrong.
    """
    names = client.newest_filenames(
        config.fallback_model_dataset, config.fallback_model_version, 100)
    for name in names:
        if is_model_parameter(name, config.fallback_model_parameter):
            return name
    log.warning('no %s file among the %d newest in %s',
                config.fallback_model_parameter, len(names),
                config.fallback_model_dataset)
    return None


def fallback_refine(config: Config, model_rows: int, target_height: int | None) -> int:
    """How many output cells per model cell, so the two products share a raster.

    The stand-in's model half is 2 km where the primary is ~1.4 km, so left
    alone it publishes a grid of a different size over the same corner
    coordinates — and :func:`reconcile_grid` rightly discards the measured hour
    every time the source changes, twice per outage.

    Refining the model's axes to the primary's row count removes that. It buys
    no detail in the model half and does not pretend to; what it buys is one
    grid across the switchover. The radar half is a real gain, being 1 km
    native. Only exact multiples are taken: a ratio that does not divide would
    land the cells somewhere between the two grids, which is worse than
    honestly publishing a different one.
    """
    if config.fallback_refine:
        return max(1, config.fallback_refine)
    if not target_height or model_rows <= 0:
        return 1
    if target_height % model_rows:
        log.info('fallback: primary grid is %d rows against the model\'s %d, '
                 'which is not a whole multiple; publishing at the model\'s own '
                 'resolution', target_height, model_rows)
        return 1
    return max(1, target_height // model_rows)


def fallback_sources(client: KnmiClient, config: Config):
    """The two files the stand-in would be built from, and their joint id.

    Resolved before anything is downloaded so a cycle whose inputs have not
    moved costs two listings rather than 8 MiB. That matters now the stand-in
    is refreshed on the radar's own five-minute cadence: the model half only
    changes hourly, so eleven cycles in twelve would otherwise re-fetch a file
    they already have.

    None when either half is unavailable.
    """
    radar_name = client.latest_filename(
        config.fallback_nowcast_dataset, config.fallback_nowcast_version)
    model_name = latest_model_file(client, config)
    if not radar_name or not model_name:
        return None
    return radar_name, model_name, f'{radar_name}+{model_name}'


def build_fallback(client: KnmiClient, config: Config, radar_name: str,
                   model_name: str, conditions=None, alert_runner=None):
    """Build one cycle from the deterministic stand-in.

    Returns ``(frames, meta, grid)``, or None when a download or decode fails —
    in which case the caller keeps holding the last good cycle, which is still
    better than publishing half a timeline.
    """
    label = f'{config.fallback_nowcast_dataset} + {config.fallback_model_dataset}'
    with tempfile.TemporaryDirectory() as scratch:
        radar_path = client.download(
            config.fallback_nowcast_dataset, config.fallback_nowcast_version,
            radar_name, os.path.join(scratch, radar_name))
        model_path = client.download(
            config.fallback_model_dataset, config.fallback_model_version,
            model_name, os.path.join(scratch, model_name))
        with RadarForecastFile(radar_path) as radar, \
                HarmonieFile(model_path, config.fallback_model_parameter) as model:
            refine = fallback_refine(config, len(model.lat), primary_height(config))
            source = SplicedSource(radar, model, config.fallback_horizon_minutes,
                                   refine=refine)
            source.dataset_label = label
            # The spread layer is forced off rather than computed from one
            # member: percentiles of a single value are that value three times,
            # which would draw a zero-width band and call it certainty. The
            # frontend already treats a missing spread block as "no band".
            frames, meta, grid = build_from_source(
                source, replace(config, spread_radius_km=None),
                conditions, alert_runner)
    meta['dataset'] = label
    meta['fallback'] = True
    return frames, meta, grid


def refresh_fallback(client: KnmiClient, config: Config, state: State,
                     conditions=None, alert_runner=None, stall=None,
                     watch=None) -> bool:
    """Publish the stand-in if its inputs have moved. True if it did."""
    sources = fallback_sources(client, config)
    if sources is None:
        return False
    radar_name, model_name, run_id = sources
    if run_id == state.last_fallback_run:
        return False  # the same two files; nothing to rebuild

    built = build_fallback(client, config, radar_name, model_name,
                           conditions, alert_runner)
    if built is None:
        return False

    frames, meta, grid = built
    if not state.fallback_active:
        quiet = (int(time.time() - state.primary_reference)
                 if state.primary_reference else None)
        log.warning('primary %s for %s; falling back to %s',
                    'unreadable' if state.primary_unreadable else 'quiet',
                    f'{quiet}s' if quiet else 'longer than the threshold',
                    meta['dataset'])
        # After the log and before the state flips, so the message is sent
        # exactly once per outage whatever the delivery does.
        if watch:
            watch.engaged(time.time(), meta['dataset'], quiet,
                          unreadable=state.primary_unreadable,
                          problem=state.primary_problem,
                          refused=state.primary_refused)
    state.last_fallback_run = run_id
    state.fallback_active = True
    state.forecast_frames, state.meta, state.grid = frames, meta, grid
    reconcile_grid(config, grid)
    # Counts as progress: the timeline is advancing again, and a stall alert
    # that keeps firing while a working stand-in is on air is telling the
    # reader about the wrong thing.
    if stall:
        stall.cycle(time.time())
    return True


def primary_is_stale(config: Config, state: State, now: float) -> bool:
    """Whether the primary has been quiet long enough to stand in for it."""
    if config.fallback_after <= 0:
        return False
    if state.primary_reference is None:
        # Never seen one. Only stand in once the process has been up long
        # enough that this is an outage rather than a cold start — unless the
        # newest file has already been read and could not be built, which
        # settles that it is an outage without waiting to find out.
        if state.primary_unreadable is not None:
            return True
        return state.meta is None and now - state.started_at > config.fallback_after
    return now - state.primary_reference > config.fallback_after


def forecast_check_due(config: Config, announced, quiet_since: float, now: float):
    """Whether to look at the forecast dataset, and the updated quiet clock.

    ``announced`` is the set of datasets the notification service named since
    the last wait; an empty set means the wait timed out with nothing published.

    The idle timeout on its own is a per-*connection* watchdog, and that is not
    the failure this has actually seen. ``announced`` covers both topics, and
    the radar one heartbeats every five minutes, so while the connection is up
    it is never empty — which means a forecast subscription that quietly stops
    delivering looks exactly like KNMI having nothing to say, and the forecast
    would never be looked at again. On 2026-09-07 that was the difference
    between "upstream is down" and "we stopped listening", and telling the two
    apart took a hand-run query against the files API.

    So the forecast dataset gets a clock of its own: once it has been quiet for
    the idle timeout, poll it directly whatever the radar topic is doing. One
    request per idle timeout is well inside what KNMI asks of a client, and it
    is the only thing that can distinguish the two failures.

    The clock resets whenever the forecast is checked, not only when KNMI
    announces it — otherwise a quiet dataset would be polled on every pass round
    the loop rather than once per timeout.
    """
    if not announced:
        return True, now  # the connection may be dead; a cycle proves it either way
    if config.dataset in announced:
        return True, now
    if now - quiet_since >= config.notification_idle_timeout:
        return True, now
    return False, quiet_since


def run_once(client: KnmiClient, config: Config, state: State, conditions=None,
             check_forecast: bool = True, alert_runner=None, stall=None,
             watch=None, formats=None) -> None:
    # A radar-only notification means the forecast cannot have moved, so looking
    # it up would spend a request to learn nothing.
    #
    # The stand-in is a different question and must not be gated behind that
    # one. How old the newest primary cycle is is already known here, from the
    # cycle itself — it needs no request to establish, so waiting for the
    # notification clock before acting on it just adds silence to an outage
    # that is already visible. It also caps the refresh rate: the radar that
    # just moved is the stand-in's own input, so this is exactly the moment it
    # has something new to say.
    if not check_forecast and state.grid is not None:
        if primary_is_stale(config, state, time.time()):
            refresh_fallback(client, config, state, conditions, alert_runner,
                             stall, watch)
        return update_observed(client, config, state)

    filename = client.latest_filename(config.dataset, config.version)
    if not filename:
        # Deliberately not a return. The primary is a pilot that KNMI says may
        # be "discontinued at any time without prior notice", and a dataset
        # withdrawn outright is exactly when the stand-in is most wanted —
        # bailing here would make the one unrecoverable failure the only one
        # the fallback cannot answer.
        log.warning('dataset %s has no files', config.dataset)

    built = None
    if filename and filename != state.last_forecast_file:
        log.info('new forecast cycle: %s', filename)
        with tempfile.TemporaryDirectory() as scratch:
            downloaded = client.download(
                config.dataset, config.version, filename, os.path.join(scratch, filename)
            )
            # Before the build, and whatever the build makes of it: a layout
            # change is worth a look even when it still decodes.
            if formats:
                try:
                    formats.observe(downloaded, filename)  # never raises; belt and braces
                except Exception:
                    log.exception('format watch failed')
            # Only the build is caught, not the download: a download that fails
            # is worth retrying next pass, a file that downloaded and cannot be
            # read will read the same way every time. On 2026-12-07 KNMI renamed
            # the variable, and letting that raise out of here skipped the
            # stand-in and the radar below it too, so the page went blank for
            # 15 hours while re-fetching the same 28 MB once a minute.
            try:
                built = build_forecast(downloaded, config, conditions, alert_runner,
                                       client=client)
            except RateLimited:
                raise  # the loop's back-off, not a property of the file
            except Exception:
                log.exception('forecast cycle %s could not be read; treating the '
                              'primary as missing until a readable one arrives', filename)
                state.last_forecast_file = filename
                state.primary_unreadable = filename
                state.primary_problem = _one_line(sys.exc_info()[1])
                state.primary_refused = isinstance(sys.exc_info()[1],
                                                   plausibility.ImplausibleCycle)

    if built is not None:
        frames, meta, grid = built
        state.last_forecast_file = filename
        state.primary_unreadable = None
        state.primary_problem = None
        state.primary_refused = False
        state.forecast_frames, state.meta, state.grid = frames, meta, grid
        reconcile_grid(config, grid, primary=True)
        # The transition the stall watch counts from, and deliberately down
        # here: a cycle that KNMI announced but that failed to download is not
        # progress, and marking it as such would keep resetting the clock
        # through exactly the failure worth being told about. Equally
        # deliberately not a notification — the subscription covers the radar
        # topic too, so it keeps ticking through a gap in *forecast*
        # publishing, which is the outage that started all this.
        if stall:
            stall.cycle(time.time())
        # Back on the real product: forget the stand-in so its next run is
        # rebuilt from scratch rather than compared against a stale id.
        state.primary_reference = meta['reference_time']
        if state.fallback_active:
            log.info('primary forecast is back; leaving the deterministic fallback')
            if watch:
                watch.restored(time.time(), config.dataset)
        state.fallback_active = False
        state.last_fallback_run = None

    # Deliberately not an `elif` on the branch above. A restart during an
    # outage ingests the newest primary file there is, which is the stale one —
    # and reading it is how its age becomes known at all. Chained, that pass
    # would publish a day-old forecast and then wait for the next radar
    # notification before standing in, so every restart served yesterday's
    # weather for five minutes. Both happen in one pass: the stale cycle is
    # built, dates the primary clock, and is immediately superseded.
    if primary_is_stale(config, state, time.time()):
        refresh_fallback(client, config, state, conditions, alert_runner,
                         stall, watch)

    if state.grid is None:
        return  # nothing published yet and no cycle to build one from

    update_observed(client, config, state)


def update_observed(client: KnmiClient, config: Config, state: State) -> None:
    """Top up observed history and republish if the frame list changed."""
    reference_time = state.meta['reference_time']
    _, still_missing = fetch_observed(client, config, state.grid, reference_time)
    state.backfilling = still_missing > 0

    observed = observed_frames(config, reference_time)
    # Only rewrite the manifest when the frame list actually changed, so a
    # quiet poll leaves the published state untouched.
    fingerprint = (reference_time, tuple(frame['file'] for frame in observed))
    if fingerprint != state.published:
        publish(config, state.grid, state.meta, observed + state.forecast_frames)
        state.published = fingerprint
        log.info('published manifest: %d observed + %d forecast frames',
                 len(observed), len(state.forecast_frames))
        # The same frames, in front of the same locations' forecasts. Under the
        # manifest write rather than beside it: this is exactly the moment the
        # observed window has changed, and the only moment a point document's
        # measured half can be out of date.
        publish_measured_history(config, state.grid, reference_time)

    # Before pruning, and every poll: a new radar frame is what scores the
    # forecasts that predicted it, and only a scored frame is free to go.
    hold = set()
    if verify.enabled(config):
        forecasts = existing_forecast_frames(config)
        verify.verify_observed(config, state.grid, forecasts,
                               existing_observed_times(config), FRAME_NAMES)
        hold = verify.pending(config, forecasts, observable_since(config, reference_time))
        # Gauges, after the radar scoring: they compare against the same radar
        # frames, and score the forecasts parked when their cycles were built.
        gauges.update(client, config, state.grid, FRAME_NAMES,
                      existing_observed_times(config))
        # At most once an hour; the accuracy page reads it.
        verify.publish_summary(config)

    keep = sorted(known_reference_times(config), reverse=True)[: config.keep_cycles]
    prune(config, set(keep), reference_time, hold)


def build_listener(config: Config):
    """The notification listener, or None when no notification key is set."""
    if not config.notification_api_key:
        return None
    try:
        from .notifications import NotificationListener, TOPIC_TEMPLATE, stable_client_id

        topics = [TOPIC_TEMPLATE.format(dataset=config.dataset, version=config.version)]
        if config.history_minutes > 0:
            topics.append(TOPIC_TEMPLATE.format(
                dataset=config.observed_dataset, version=config.observed_version))

        listener = NotificationListener(
            config.notification_api_key, topics,
            stable_client_id(config.frame_dir),
            config.notification_host, config.notification_port,
        )
        listener.start()
        return listener
    except Exception:
        log.exception('could not start the notification service; falling back to polling')
        return None


def main() -> None:
    logging.basicConfig(
        level=os.environ.get('LOG_LEVEL', 'INFO').upper(),
        format='%(asctime)s %(levelname)-7s %(name)s %(message)s',
    )
    config = Config.from_env()
    os.makedirs(config.frame_dir, exist_ok=True)
    client = KnmiClient(config.api_key)
    listener = build_listener(config)
    conditions = ConditionsSource(
        config.conditions_model, config.conditions_past_hours,
        config.conditions_forecast_hours, config.conditions_refresh,
    ) if config.widget_locations else None

    log.info('ingesting %s v%s into %s (history %d min from %s); discovery: %s',
             config.dataset, config.version, config.frame_dir,
             config.history_minutes, config.observed_dataset,
             'notification service' if listener else 'scheduled polling')
    if verify.enabled(config):
        if config.history_minutes > 0:
            log.info('verification: scoring forecasts against the radar into %s',
                     config.verify_dir)
        else:
            log.warning('verification: VERIFY_DIR is set but HISTORY_MINUTES is 0, '
                        'so there is no radar to score against')
    if config.widget_locations:
        log.info('point forecasts for %s; conditions: %s',
                 ', '.join(l.name for l in config.widget_locations),
                 config.conditions_model or 'disabled')

    alert_runner = AlertRunner.from_config(config)
    if alert_runner:
        log.info('alert rules: %s; delivery: %s',
                 ', '.join(rule.key for rule in config.alert_rules),
                 f'{config.alert_format} webhook' if config.alert_webhook else 'log only')

    stall = StallWatch.from_config(config)
    if stall:
        log.info('stall alert after %ds without a new forecast cycle', stall.threshold)

    watch = FallbackWatch.from_config(config)
    if watch:
        log.info('fallback alert on: both directions')

    quality = QualityWatch.from_config(config)
    if quality:
        log.info('quality alert on: 2-hour bias outside %g-%gx the radar',
                 QualityWatch.OUT_LOW, QualityWatch.OUT_HIGH)
    formats = FormatWatch.from_config(config)
    if formats:
        log.info('format alert on: %s', formats.path)

    state = State()
    if stall:
        # Start the clock at boot, so a process that never manages to ingest
        # anything reports that too, rather than waiting forever in silence.
        stall.cycle(time.time())
    continue_kwargs = {'check_forecast': True}
    forecast_quiet_since = time.time()
    while True:
        try:
            run_once(client, config, state, conditions,
                     alert_runner=alert_runner, stall=stall, watch=watch,
                     formats=formats, **continue_kwargs)
            continue_kwargs = {'check_forecast': True}
            delay = seconds_until_next_publication(config, state, time.time())
        except RateLimited as exc:
            delay = max(config.poll_retry, exc.retry_after)
            log.warning('%s', exc)
        except Exception:
            log.exception('ingest cycle failed')
            delay = config.poll_retry

        # Outside the try, and before the wait: a stall has to be noticed on
        # both the notification and the polling path, and on the cycles that
        # raised as much as the ones that came back empty.
        if stall:
            stall.check(time.time())
        # Same place and same reason: it has to run whatever the pass did.
        # Guarded, because unlike stall.check it reads a database, and a
        # monitoring hiccup must never take the ingest loop down with it.
        if quality and quality.due(time.time()):
            try:
                quality.check(time.time(), verify.recent_bias(config, time.time()))
            except Exception:
                log.exception('quality check failed')

        # With notifications there is nothing to wait *for* on a timer: sit on
        # the subscription until KNMI announces a file. The timeout is only a
        # safety net against a connection that died without saying so.
        if listener is not None and not state.backfilling:
            announced = listener.wait(config.notification_idle_timeout)
            quiet_for = time.time() - forecast_quiet_since
            check_forecast, forecast_quiet_since = forecast_check_due(
                config, announced, forecast_quiet_since, time.time())
            if not announced:
                log.warning('no notification for %ds; running a cycle anyway',
                            config.notification_idle_timeout)
            elif check_forecast and config.dataset not in announced:
                log.warning('no %s notification for %ds; polling it directly',
                            config.dataset, int(quiet_for))
            continue_kwargs['check_forecast'] = check_forecast
            continue

        # Jitter so a restart loop does not resynchronise onto the same second.
        time.sleep(delay + random.uniform(0, 5))


if __name__ == '__main__':
    main()
