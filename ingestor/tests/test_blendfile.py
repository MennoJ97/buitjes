"""Tests for reading both layouts KNMI has published the blend in.

Run inside the ingestor image, which has no pytest:

    docker compose run --rm --entrypoint python ingestor -m tests.test_blendfile

Until December 2026 each cycle held ``precip_intensity``, a rate in mm/h. On
2026-12-07 KNMI replaced it with ``precip_accum``: the depth (kg m-2, i.e. mm)
that falls during each 5-minute step, packed as uint16 with a 0.01 scale. Every
cycle after that raised a KeyError and the page lost its forecast. On 2026-12-08
the file moved to CF-1.12: lat/lon became latitude/longitude and a time_bounds
variable now states the interval each value is summed over.

The files here are written with h5py the way KNMI lays them out (packed
integers, a fill value, a ``seconds since`` time axis), so what is under test is
the decoding that runs in production, not a stub of it.
"""

import os
import sys
import tempfile

import h5py
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from ingestor import blend  # noqa: E402
from ingestor.blend import BlendFile, step_seconds  # noqa: E402

failures = []


def check(name, condition, detail=''):
    if condition:
        print(f'  ok   {name}')
    else:
        print(f'  FAIL {name} {detail}')
        failures.append(name)


FILL = 65535
UNITS = b'seconds since 2026-12-08 07:20:00'
REF = 1796714400  # 2026-12-08 07:20:00 UTC


def write(path, name, packed, scale, units, offsets=(300, 600, 900),
          coords=('lat', 'lon'), bounds=None, conventions=None):
    """One cycle: 2 members, len(offsets) steps, a 3x4 grid."""
    with h5py.File(path, 'w') as f:
        if conventions is not None:
            f.attrs['Conventions'] = conventions
        f[coords[0]] = np.array([50.0, 51.0, 52.0])
        f[coords[1]] = np.array([3.0, 4.0, 5.0, 6.0])
        if bounds is not None:
            f['time_bounds'] = np.asarray(bounds, dtype=np.int64)
        f['time'] = np.array(offsets, dtype=np.int64)
        f['time'].attrs['units'] = UNITS
        v = f.create_dataset(name, data=np.asarray(packed, dtype=np.uint16))
        v.attrs['scale_factor'] = np.array([scale])
        v.attrs['add_offset'] = np.array([0.0])
        v.attrs['_FillValue'] = np.array([FILL], dtype=np.uint16)
        if units is not None:
            v.attrs['units'] = units


def packed_cycle(steps=3):
    data = np.zeros((2, steps, 3, 4), dtype=np.uint16)
    data[0, 0, 1, 2] = 10    # 0.10 mm in 5 minutes -> 1.2 mm/h
    data[1, 0, 1, 2] = 25    # 0.25 mm -> 3.0 mm/h
    data[0, 1, 0, 0] = FILL  # outside the radar's reach
    return data


with tempfile.TemporaryDirectory() as scratch:
    print('the current layout: precip_accum, mm per 5-minute step')

    path = os.path.join(scratch, 'accum.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2')
    with BlendFile(path) as source:
        rain = source.members(0)
        check('a depth per 5 minutes is read out as a rate per hour',
              np.isclose(rain[0, 1, 2], 1.2) and np.isclose(rain[1, 1, 2], 3.0),
              rain[:, 1, 2])
        check('dry stays exactly zero', rain[0, 0, 0] == 0.0)
        check('the fill value is dry, not 655 mm in 5 minutes',
              source.members(1)[0, 0, 0] == 0.0)
        check('the time axis is read as before',
              source.reference_time == REF
              and source.valid_times == [REF + 300, REF + 600, REF + 900],
              source.valid_times)
        check('and the member count', source.member_count == 2)

    print('the CF-1.12 layout of 2026-12-08: latitude/longitude and time_bounds')

    path = os.path.join(scratch, 'cf112.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2',
          coords=('latitude', 'longitude'),
          bounds=[[0, 300], [300, 600], [600, 900]], conventions=b'CF-1.12')
    with BlendFile(path) as source:
        rain = source.members(0)
        check('the renamed coordinates are read',
              list(source.lat) == [50.0, 51.0, 52.0] and len(source.lon) == 4)
        # The labels say 5-minute sums, and they are what is read. For one
        # night (77a6fca) CF-1.12 was read as rates on the strength of one bad
        # evening, and the next morning published a tenth of the rain.
        check('CF-1.12 precip_accum is read by its labels, as 5-minute sums',
              np.isclose(rain[0, 1, 2], 1.2) and np.isclose(rain[1, 1, 2], 3.0),
              rain[:, 1, 2])
        check('and says so, for the log', 'x12' in source.reading, source.reading)

    # The override itself still works, should a layout ever earn one.
    blend.RATE_DESPITE_METADATA = ('CF-1.12',)
    try:
        with BlendFile(path) as source:
            check('a layout listed in RATE_DESPITE_METADATA is read as rates',
                  np.isclose(source.members(0)[0, 1, 2], 0.10), source.members(0)[:, 1, 2])
            check('and the log line says the labels were overruled',
                  'although the metadata says' in source.reading, source.reading)
    finally:
        blend.RATE_DESPITE_METADATA = ()

    # time_bounds is KNMI saying the interval outright, so it wins over the
    # spacing of the axis: here the steps are 5 minutes apart but each one is
    # a 10-minute sum, and reading the spacing would double every rate.
    path = os.path.join(scratch, 'bounds.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2',
          bounds=[[-300, 300], [0, 600], [300, 900]])
    with BlendFile(path) as source:
        check('the interval comes from time_bounds when the file has it',
              np.isclose(source.members(0)[0, 1, 2], 0.6), source.members(0)[:, 1, 2])

    path = os.path.join(scratch, 'badbounds.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2',
          bounds=[[0, 300], [300, 900], [900, 1200]])
    try:
        BlendFile(path)
        refused = False
    except ValueError:
        refused = True
    check('uneven time_bounds are refused too', refused)

    path = os.path.join(scratch, 'nocoords.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2', coords=('y', 'x'))
    try:
        BlendFile(path)
        message = None
    except KeyError as exc:
        message = str(exc)
    check('a third coordinate name is refused, naming what the file holds',
          message is not None and "'y'" in message, message)

    print('the old layout: precip_intensity, already mm/h')

    path = os.path.join(scratch, 'rate.nc')
    write(path, 'precip_intensity', packed_cycle(), 0.01, b'mm/h')
    with BlendFile(path) as source:
        rain = source.members(0)
        check('a rate is read as it is, not multiplied by twelve',
              np.isclose(rain[0, 1, 2], 0.10) and np.isclose(rain[1, 1, 2], 0.25),
              rain[:, 1, 2])

    print('refusing what cannot be converted safely')

    path = os.path.join(scratch, 'neither.nc')
    write(path, 'precipitation_amount', packed_cycle(), 0.01, b'kg m-2')
    try:
        BlendFile(path)
        message = None
    except KeyError as exc:
        message = str(exc)
    check('a third variable name is refused, naming what the file holds',
          message is not None and 'precipitation_amount' in message, message)

    path = os.path.join(scratch, 'units.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2 s-1')
    try:
        BlendFile(path)
        refused = False
    except ValueError:
        refused = True
    check('an accumulation in other units is refused rather than misscaled', refused)

    path = os.path.join(scratch, 'uneven.nc')
    write(path, 'precip_accum', packed_cycle(), 0.01, b'kg m-2', offsets=(300, 600, 1200))
    try:
        BlendFile(path)
        refused = False
    except ValueError:
        refused = True
    check('an uneven time axis is refused, since the divisor would be a guess', refused)

    check('the step comes from the axis, not an assumption',
          step_seconds([600, 1200, 1800]) == 600)

    # The file must be closed on the way out of a refusal, or every refused
    # cycle leaks an HDF5 handle on a file in a deleted temp directory.
    path = os.path.join(scratch, 'neither.nc')
    try:
        BlendFile(path)
    except KeyError:
        pass
    with h5py.File(path, 'r+') as f:  # h5py refuses r+ on a file still open 'r'
        reopened = 'precipitation_amount' in f
    check('a refused file is closed again', reopened)


print()
if failures:
    print(f'{len(failures)} check(s) failed: {", ".join(failures)}')
    sys.exit(1)
print('all blendfile tests passed')
