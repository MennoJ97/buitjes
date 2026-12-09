"""Watching what reaches the map, and what KNMI sends, rather than any one step.

Two alerts, both built on 7-9 December 2026, when the published forecast was
wrong for about fifteen hours without a single notification. Three different
things went wrong in turn - KNMI changed the file layout twice without notice,
a units decision was taken on one unrepresentative evening, and the radar check
went blind while it refused cycles - and each guard there was looked at its
own cause. Nothing looked at the result.

* :class:`QualityWatch` looks at the result. The verification database already
  scores every published frame against the radar; this reads the last two hours
  of it and says when the forecast's rain is far outside anything a working
  forecast produces. It does not care why, which is the point: the next failure
  will not be one of the three above.

* :class:`FormatWatch` looks at the input. It keeps a fingerprint of the
  forecast file's structure and says when it changes, even when the file still
  decodes - which is the moment a human should look, before anything trusts the
  new layout. It cannot see values drifting inside an unchanged layout; that is
  what QualityWatch is for.

Both deliver to the fallback alert's webhook (the stall topic by default):
this is news about the pipeline, not the weather.
"""

from __future__ import annotations

import json
import logging
import os
import re

import numpy as np

from .alerts import Notifier

log = logging.getLogger('ingestor.health')


class QualityWatch:
    """Says when the published forecast's rain is far from the radar's.

    Thresholds from the six weeks before the December 2026 changes: the 2-hour
    bias at 5-30 min leads ran 0.51-3.77 over 5,048 rainy cycles, so OUT_LOW /
    OUT_HIGH would never have fired there. They would have fired on both
    incidents of that week - 0.27 by 22:00 on 8 December (a tenth of the rain
    by morning) and 9.5x that evening. Inside [BACK_LOW, BACK_HIGH] it counts
    as recovered; the gap between the two pairs keeps a bias hovering at a
    threshold from notifying every five minutes.

    Latched like the other watches, and not persisted: a restart during a bad
    spell says so again, which is the honest reading.
    """

    OUT_LOW, OUT_HIGH = 0.4, 5.0
    BACK_LOW, BACK_HIGH = 0.5, 4.0
    #: The database is read at most this often: scores land once per radar frame.
    INTERVAL_SECONDS = 300

    def __init__(self, notifier: Notifier):
        self.notifier = notifier
        self.state: str | None = None   # None, 'dry' or 'wet'
        self.last_read: float | None = None

    @classmethod
    def from_config(cls, config) -> 'QualityWatch | None':
        if (not config.fallback_webhook or not getattr(config, 'verify_dir', '')
                or getattr(config, 'quality_alert', 1) <= 0):
            return None
        return cls(Notifier(config.fallback_webhook, config.fallback_format,
                            config.fallback_auth))

    def due(self, now: float) -> bool:
        return self.last_read is None or now - self.last_read >= self.INTERVAL_SECONDS

    def check(self, now: float, reading: dict | None) -> str | None:
        """Act on one reading from verify.recent_bias. Returns what it sent."""
        self.last_read = now
        if reading is None:
            return None  # too little rain or too few cycles: no verdict, keep the latch
        bias = reading['bias']
        if bias < self.OUT_LOW:
            verdict = 'dry'
        elif bias > self.OUT_HIGH:
            verdict = 'wet'
        elif self.state and self.BACK_LOW <= bias <= self.BACK_HIGH:
            verdict = None
        else:
            return None  # in the normal range, or between the two pairs
        if verdict == self.state:
            return None

        if verdict is None:
            log.info('forecast quality back in range: %.2fx the radar over 2 h', bias)
            self.notifier.deliver(
                'Forecast back in range',
                f'Over the last 2 h the published forecast held {bias:.2f}x the rain '
                f'the radar measured at 5-30 min ahead.',
                tags='white_check_mark', payload={'bias': bias, 'quality': 'ok'})
            self.state = None
            return 'ok'

        what = ('far too little' if verdict == 'dry' else 'far too much')
        stand_in = reading.get('fallback_share') or 0
        source = (' (mostly the fallback)' if stand_in > 0.5 else '')
        log.warning('forecast quality out of range: %.2fx the radar over 2 h (%d cycles)',
                    bias, reading['cycles'])
        self.notifier.deliver(
            f'Forecast shows {what} rain',
            f'Over the last 2 h the published forecast{source} held {bias:.2f}x the '
            f'rain the radar measured at 5-30 min ahead ({reading["cycles"]} cycles); '
            f'a working forecast stays within about 0.5-3.8x. That is more likely '
            f'a units or format problem than weather - check the ingestor log for '
            f'"plausibility" and "reading".',
            tags='warning', payload={'bias': bias, 'quality': verdict})
        self.state = verdict
        return verdict


#: Attributes that describe a file's structure. Left out: the HDF5/netCDF
#: bookkeeping, which changes with library versions and says nothing about
#: what the numbers mean.
_IGNORED_ATTRS = {'DIMENSION_LIST', 'REFERENCE_LIST', '_Netcdf4Coordinates',
                  '_Netcdf4Dimid', 'CLASS', 'NAME', '_NCProperties'}
_SINCE = re.compile(r'(\w+ since) \d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?')


def _plain(value):
    if isinstance(value, bytes):
        value = value.decode(errors='replace')
    if isinstance(value, str):
        # Every cycle has its own reference time in its units; the form is
        # what matters, not the date.
        return _SINCE.sub(r'\1 <reference>', value)
    array = np.asarray(value)
    if array.dtype.kind in 'SUO':
        return [_plain(v) for v in array.ravel().tolist()]
    if array.size == 1:
        item = array.ravel()[0].item()
        return round(item, 9) if isinstance(item, float) else item
    return [round(v, 9) if isinstance(v, float) else v for v in array.ravel().tolist()]


def fingerprint(path: str) -> dict:
    """The structure of one forecast file, flattened to ``{key: value}``.

    Names, shapes, types and descriptive attributes - everything that would
    change if KNMI changed what the file means or how it is laid out, nothing
    that changes from one cycle to the next.
    """
    import h5py

    flat = {}
    with h5py.File(path, 'r') as handle:
        for key, value in handle.attrs.items():
            if key not in _IGNORED_ATTRS:
                flat[f'/@{key}'] = _plain(value)

        def visit(name, item):
            if isinstance(item, h5py.Dataset):
                flat[f'{name}:shape'] = list(item.shape)
                flat[f'{name}:dtype'] = str(item.dtype)
            for key, value in item.attrs.items():
                if key not in _IGNORED_ATTRS:
                    flat[f'{name}@{key}'] = _plain(value)

        handle.visititems(visit)
    return flat


def _owner(key: str) -> str:
    """The variable a fingerprint key belongs to ('/' for the file itself)."""
    if key.startswith('/@'):
        return '/'
    return key.split('@', 1)[0].split(':', 1)[0]


def describe_change(old: dict, new: dict, limit: int | None = 8) -> list[str]:
    """What changed between two fingerprints, one short line each.

    A variable that went or came is one line, not one per attribute, so a
    rename (lat -> latitude) reads as the two lines it is; attributes are only
    itemised for variables in both files, where they are the news.
    """
    old_vars = {_owner(k) for k in old}
    new_vars = {_owner(k) for k in new}
    lines = [f'- {name}' for name in sorted(old_vars - new_vars)]
    lines += [f'+ {name}' + (f' {new[name + ":shape"]}' if name + ':shape' in new else '')
              for name in sorted(new_vars - old_vars)]
    shared = old_vars & new_vars
    for key in sorted(k for k in set(old) | set(new) if _owner(k) in shared):
        if key not in new:
            lines.append(f'- {key}')
        elif key not in old:
            lines.append(f'+ {key} = {_short(new[key])}')
        elif old[key] != new[key]:
            lines.append(f'~ {key}: {_short(old[key])} -> {_short(new[key])}')
    if limit is not None and len(lines) > limit:
        lines = lines[:limit] + [f'... and {len(lines) - limit} more (ingestor log)']
    return lines


def _short(value, width: int = 48) -> str:
    text = json.dumps(value) if not isinstance(value, str) else value
    return text if len(text) <= width else text[:width - 1] + '…'


class FormatWatch:
    """Says when KNMI changes the forecast file's structure.

    The fingerprint lives beside the frames, so a change that lands while the
    ingestor is down is still noticed on the first cycle after it comes back.
    The first file ever seen is recorded silently. A file that cannot even be
    opened says nothing here: run_once's unreadable path already handles and
    announces that, and a half-read fingerprint would only record noise.
    """

    FILE_NAME = 'knmi-format.json'

    def __init__(self, notifier: Notifier | None, frame_dir: str):
        self.notifier = notifier
        self.path = os.path.join(frame_dir, self.FILE_NAME)

    @classmethod
    def from_config(cls, config) -> 'FormatWatch | None':
        if getattr(config, 'format_alert', 1) <= 0:
            return None
        notifier = (Notifier(config.fallback_webhook, config.fallback_format,
                             config.fallback_auth) if config.fallback_webhook else None)
        return cls(notifier, config.frame_dir)

    def observe(self, path: str, filename: str) -> list[str] | None:
        """Fingerprint one downloaded cycle. Returns the change, if there was one.

        Never raises. It runs in run_once ahead of the build, and an exception
        out of here would abandon the cycle unrecorded - re-downloading the same
        file every pass and publishing nothing, which is the outage of
        2026-12-07 all over again, caused by the thing meant to report it.
        """
        try:
            return self._observe(path, filename)
        except Exception:
            log.exception('format: watch failed on %s; the cycle carries on', filename)
            return None

    def _observe(self, path: str, filename: str) -> list[str] | None:
        try:
            current = fingerprint(path)
        except Exception as error:
            log.info('format: could not fingerprint %s (%s)', filename, error)
            return None
        known = self._load()

        if known is not None and known['fingerprint'] == current:
            # Same layout: only remember the newest file in it, so a change
            # can name the window it happened in - and retry a notice that
            # did not get through when the change was found.
            pending = self._deliver(known.get('pending'))
            self._save(current, known.get('since', known.get('file')), filename, pending)
            return None
        if known is None:
            self._save(current, filename, filename, None)
            log.info('format: recorded the layout of %s (%d keys)', filename, len(current))
            return None

        previous = known.get('file')
        change = describe_change(known['fingerprint'], current, limit=None)
        log.warning('format: KNMI changed the forecast file layout between %s and %s:\n  %s',
                    previous, filename, '\n  '.join(change))
        notice = {
            'title': 'KNMI changed the forecast file format',
            'body': (f'{filename} is laid out differently from {previous}:\n'
                     + '\n'.join(describe_change(known['fingerprint'], current))
                     + '\nThe ingestor still reads and checks it, but look before trusting '
                       'the numbers: twice in December 2026 a change like this altered '
                       'what the values mean.'),
            'payload': {'file': filename, 'previous': previous},
        }
        # Saved with the notice still pending until it has been delivered: a
        # layout change happens once, and a message lost to a webhook outage
        # would otherwise never be sent at all. Unlike the stall and fallback
        # alerts this retries - it is one message, not one per cycle.
        self._save(current, filename, filename, self._deliver(notice))
        return change

    def _load(self) -> dict | None:
        try:
            with open(self.path) as handle:
                known = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            log.warning('format: unreadable %s (%s); starting afresh', self.path, error)
            return None
        if not isinstance(known, dict) or not isinstance(known.get('fingerprint'), dict):
            log.warning('format: %s holds no fingerprint; starting afresh', self.path)
            return None
        return known

    def _deliver(self, notice: dict | None) -> dict | None:
        """Send a notice. Returns it if it still has to go, else None."""
        if not notice or self.notifier is None:
            return notice
        delivered = self.notifier.deliver(notice['title'], notice['body'], tags='warning',
                                          payload=notice.get('payload'))
        if not delivered:
            log.warning('format: notice not delivered; will retry next cycle')
            return notice
        return None

    def _save(self, current: dict, since: str | None, filename: str,
              pending: dict | None) -> None:
        """``since``: the first file in this layout; ``file``: the newest."""
        temporary = self.path + '.tmp'
        with open(temporary, 'w') as handle:
            json.dump({'since': since, 'file': filename, 'fingerprint': current,
                       'pending': pending}, handle, indent=1, sort_keys=True)
        os.replace(temporary, self.path)
