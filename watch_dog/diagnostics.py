"""Last-publication collector diagnostics beside SQLite, never inside it."""
from collections import deque
from contextlib import suppress
from pathlib import Path
import json
import math
import os
import re
import stat
import tempfile
import threading
import time

from . import __version__
from .model import parse_stamp, stamp, utc_now
from .versions import collector_versions

SCHEMA = 'watch_dog.diagnostics.v1'
COLLECTORS = frozenset(('core', 'metrics', 'processes'))
STATUSES = frozenset(('running', 'stopped', 'error'))
SOURCES = frozenset(('git', 'package', 'build_sha', 'direct_url', 'archive'))
STALE_SECONDS = 180
PUBLISH_SECONDS = 60
HEARTBEAT_SECONDS = 0.05
WINDOW = 256
MAX_BYTES = 8192
MAX_JSON_DEPTH = 8
_HEX = re.compile(r'^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$')
_VERSION = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._+!-]{0,127}')
_EMPTY_DURATION = {'last': None, 'mean': None, 'max': None, 'p95': None}
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_BINARY', 0)
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_NONBLOCK', 0)
)


def _utc_now():
    return utc_now()


def _mono():
    return time.monotonic()


def snapshot_path(database):
    base = Path(database)
    try:
        base = base.resolve()
    except (OSError, RuntimeError):
        pass
    return Path(str(base) + '.diagnostics.json')


def _blank(collector, state):
    return {
        'schema': SCHEMA, 'collector': collector, 'state': state, 'writer': None,
        'updated_at': None, 'uptime_seconds': None, 'cycles': None,
        'skipped_intervals': None, 'write_errors': None, 'duration_ms': None,
    }


def _has_controls(value):
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def valid_version(value):
    return type(value) is str and _VERSION.fullmatch(value) is not None


def _clean_version(value):
    if valid_version(value):
        return value
    return __version__ if valid_version(__version__) else 'unknown'


def _clean_commit(value):
    if type(value) is str and _HEX.fullmatch(value) is not None:
        return value.lower()
    return None


def _clean_source(value):
    if type(value) is str and value in SOURCES:
        return value
    return 'package'


def _load_build():
    fallback = {
        'version': _clean_version(__version__),
        'git_commit': None,
        'source': 'package',
        'dirty': None,
    }
    try:
        from .build_info import build_info
        info = build_info()
    except Exception:
        return fallback
    if type(info) is not dict:
        return fallback
    dirty = info.get('dirty')
    if dirty is not None and type(dirty) is not bool:
        dirty = None
    return {
        'version': _clean_version(info.get('version')),
        'git_commit': _clean_commit(info.get('git_commit')),
        'source': _clean_source(info.get('source')),
        'dirty': dirty,
    }


def _require_collector(collector):
    if collector not in COLLECTORS:
        raise ValueError('collector must be core, metrics or processes')
    return collector


def _p95(samples):
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[index]


def _pairs(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError('duplicate key')
        data[key] = value
    return data


def _reject_constant(value):
    raise ValueError(value)


def _exceeds_depth(text, limit=MAX_JSON_DEPTH):
    depth = 0
    in_string = False
    escape = False
    for char in text:
        if in_string:
            if escape:
                escape = False
            elif char == '\\':
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in '{[':
            depth += 1
            if depth > limit:
                return True
        elif char in '}]' and depth:
            depth -= 1
    return False


def _read_regular(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
        return False
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except OSError:
        return False
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_size > MAX_BYTES:
            return False
        data = os.read(fd, MAX_BYTES + 1)
    except OSError:
        return False
    finally:
        os.close(fd)
    if not data or len(data) > MAX_BYTES:
        return False
    return data


def _finite(value):
    return type(value) in (int, float) and not isinstance(value, bool) and math.isfinite(value)


def _nonneg_int(value):
    return type(value) is int and value >= 0


def _stamp_field(value):
    if type(value) is not str or not value or _has_controls(value):
        raise ValueError('stamp')
    return parse_stamp(value)


def _parse_writer(writer):
    if type(writer) is not dict:
        raise ValueError('writer')
    version, commit = writer.get('version'), writer.get('git_commit')
    source, dirty = writer.get('source'), writer.get('dirty')
    pid, started = writer.get('pid'), writer.get('started_at')
    if not valid_version(version):
        raise ValueError('version')
    # Older v1 snapshots have no component metadata. Never fill gaps from
    # the reading CLI, which may have been upgraded since the writer started.
    component = writer.get('component_version')
    storage = writer.get('storage_schema')
    reader = writer.get('reader_contract')
    if component is not None and not (
        valid_version(component) and re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}', component)
    ):
        raise ValueError('component_version')
    if storage is not None and (type(storage) is not str or not re.fullmatch(r'[0-9]{1,16}', storage)):
        raise ValueError('storage_schema')
    if reader is not None and (type(reader) is not str or not re.fullmatch(r'v[0-9]{1,16}', reader)):
        raise ValueError('reader_contract')
    if commit is not None:
        if type(commit) is not str or _HEX.fullmatch(commit) is None:
            raise ValueError('git_commit')
        commit = commit.lower()
    if source not in SOURCES:
        raise ValueError('source')
    if dirty is not None and type(dirty) is not bool:
        raise ValueError('dirty')
    if type(pid) is not int or pid <= 0:
        raise ValueError('pid')
    started_at = _stamp_field(started)
    return {
        'version': version, 'git_commit': commit, 'source': source, 'dirty': dirty,
        'component_version': component, 'storage_schema': storage, 'reader_contract': reader,
        'pid': pid, 'started_at': stamp(started_at),
    }, started_at


def _parse_duration(value, cycles):
    if type(value) is not dict:
        raise ValueError('duration_ms')
    parsed = {}
    for key in ('last', 'mean', 'max', 'p95'):
        item = value.get(key)
        if cycles == 0:
            if item is not None:
                raise ValueError(key)
            parsed[key] = None
            continue
        if not _finite(item) or item < 0:
            raise ValueError(key)
        parsed[key] = float(item)
    if cycles and parsed['last'] > parsed['max']:
        raise ValueError('last')
    if cycles and parsed['mean'] > parsed['max']:
        raise ValueError('mean')
    if cycles and parsed['p95'] > parsed['max']:
        raise ValueError('p95')
    return parsed


def _parse_snapshot(raw, collector):
    text = raw.decode('utf-8')
    if text.startswith('\ufeff') or _exceeds_depth(text):
        raise ValueError('payload')
    data = json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    if type(data) is not dict:
        raise ValueError('object')
    if data.get('schema') != SCHEMA or data.get('collector') != collector:
        raise ValueError('schema')
    status = data.get('status')
    if status not in STATUSES:
        raise ValueError('status')
    writer, started_at = _parse_writer(data.get('writer'))
    updated_at = _stamp_field(data.get('updated_at'))
    uptime = data.get('uptime_seconds')
    cycles = data.get('cycles')
    skipped = data.get('skipped_intervals')
    errors = data.get('write_errors')
    if not _finite(uptime) or uptime < 0:
        raise ValueError('uptime')
    if not _nonneg_int(cycles) or not _nonneg_int(skipped) or not _nonneg_int(errors):
        raise ValueError('counters')
    duration = _parse_duration(data.get('duration_ms'), cycles)
    if started_at > updated_at:
        raise ValueError('started_at')
    return {
        'status': status, 'writer': writer, 'updated_at': stamp(updated_at),
        'updated': updated_at, 'uptime_seconds': float(uptime), 'cycles': cycles,
        'skipped_intervals': skipped, 'write_errors': errors, 'duration_ms': duration,
    }


def _owned_snapshot(path, collector):
    try:
        raw = _read_regular(path)
        if raw is None:
            return True
        if raw is False:
            return False
        _parse_snapshot(raw, collector)
    except Exception:
        return False
    return True


def _publish(path, collector, payload):
    if not _owned_snapshot(path, collector):
        raise OSError('snapshot path is not replaceable')
    encoded = json.dumps(payload, ensure_ascii=True, separators=(',', ':'), sort_keys=True, allow_nan=False)
    data = encoded.encode('utf-8')
    if len(data) > MAX_BYTES:
        raise OSError('snapshot is too large')
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=str(path.parent))
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError('short write')
            view = view[written:]
        os.close(fd)
        fd = None
        if not _owned_snapshot(path, collector):
            raise OSError('snapshot path is not replaceable')
        os.replace(tmp, path)
        tmp = None
    finally:
        if fd is not None:
            os.close(fd)
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def read_diagnostics(database, collector):
    collector = _require_collector(collector)
    try:
        path = snapshot_path(database)
        raw = _read_regular(path)
        if raw is None:
            return _blank(collector, 'missing')
        if raw is False:
            return _blank(collector, 'invalid')
        parsed = _parse_snapshot(raw, collector)
        now = _utc_now()
        if parsed['updated'] > now:
            state = 'clock_invalid'
        elif parsed['status'] == 'stopped':
            state = 'stopped'
        elif parsed['status'] == 'error':
            state = 'error'
        elif (now - parsed['updated']).total_seconds() > STALE_SECONDS:
            state = 'stale'
        else:
            state = 'fresh'
        return {
            'schema': SCHEMA, 'collector': collector, 'state': state,
            'writer': parsed['writer'], 'updated_at': parsed['updated_at'],
            'uptime_seconds': parsed['uptime_seconds'], 'cycles': parsed['cycles'],
            'skipped_intervals': parsed['skipped_intervals'],
            'write_errors': parsed['write_errors'], 'duration_ms': parsed['duration_ms'],
        }
    except Exception:
        return _blank(collector, 'invalid')


def _throttled(now, last, interval):
    if last is None:
        return False
    delta = now - last
    return 0 <= delta < interval


class Diagnostics:
    def __init__(self, database, collector):
        self.database = Path(database)
        self.collector = _require_collector(collector)
        self.path = snapshot_path(self.database)
        self._lock = threading.Lock()
        self._closed = True
        self._started_mono = None
        self._started_at = None
        self._started_utc = None
        self._writer = None
        self._cycles = 0
        self._skipped = 0
        self._write_errors = 0
        self._duration_mean = 0.0
        self._duration_last = None
        self._duration_max = None
        self._window = deque(maxlen=WINDOW)
        self._status = 'running'
        self._first_cycle_published = False
        self._last_attempt = None
        self._last_beat = None

    def __enter__(self):
        with self._lock:
            self._closed = False
            self._started_mono = _mono()
            self._started_utc = _utc_now()
            self._started_at = stamp(self._started_utc)
            build = _load_build()
            self._writer = {
                'version': build['version'], 'git_commit': build['git_commit'],
                'source': build['source'], 'dirty': build['dirty'],
                **collector_versions(self.collector),
                'pid': os.getpid(), 'started_at': self._started_at,
            }
            self._status = 'running'
            self._publish_locked(force=True)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            with self._lock:
                self._status = 'error' if exc_type is not None else 'stopped'
                self._closed = True
                self._publish_locked(force=True)
        except Exception:
            if exc_type is None:
                raise
        return False

    def cycle(self, duration_seconds, *, skipped=0):
        if type(duration_seconds) not in (int, float) or isinstance(duration_seconds, bool):
            raise ValueError('duration_seconds must be a finite number')
        if not math.isfinite(duration_seconds) or duration_seconds < 0:
            raise ValueError('duration_seconds must be a finite number')
        if type(skipped) is not int or skipped < 0:
            raise ValueError('skipped must be a non-negative int')
        duration_ms = float(duration_seconds) * 1000.0
        if not math.isfinite(duration_ms):
            raise ValueError('duration in milliseconds must be finite')
        with self._lock:
            if self._closed:
                return
            self._cycles += 1
            self._skipped += skipped
            self._duration_mean += (duration_ms - self._duration_mean) / self._cycles
            self._duration_last = duration_ms
            self._duration_max = duration_ms if self._duration_max is None else max(self._duration_max, duration_ms)
            self._window.append(duration_ms)
            force = not self._first_cycle_published
            self._first_cycle_published = True
            self._publish_locked(force=force)

    def write_error(self):
        with self._lock:
            if self._closed:
                return
            self._write_errors += 1
            self._publish_locked(force=False)

    def heartbeat(self):
        if self._closed:
            return
        now = _mono()
        if _throttled(now, self._last_beat, HEARTBEAT_SECONDS):
            return
        with self._lock:
            if self._closed:
                return
            now = _mono()
            if _throttled(now, self._last_beat, HEARTBEAT_SECONDS):
                return
            self._last_beat = now
            self._publish_locked(force=False)

    def _duration_payload(self):
        if self._cycles == 0:
            return dict(_EMPTY_DURATION)
        return {
            'last': self._duration_last, 'mean': self._duration_mean,
            'max': self._duration_max, 'p95': _p95(self._window),
        }

    def _payload(self):
        uptime = 0.0 if self._started_mono is None else max(0.0, _mono() - self._started_mono)
        updated = _utc_now()
        if self._started_utc is not None and updated < self._started_utc:
            updated = self._started_utc
        return {
            'schema': SCHEMA, 'collector': self.collector, 'status': self._status,
            'writer': None if self._writer is None else dict(self._writer),
            'updated_at': stamp(updated), 'uptime_seconds': uptime,
            'cycles': self._cycles, 'skipped_intervals': self._skipped,
            'write_errors': self._write_errors, 'duration_ms': self._duration_payload(),
        }

    def _publish_locked(self, force):
        now = _mono()
        if not force and _throttled(now, self._last_attempt, PUBLISH_SECONDS):
            return
        self._last_attempt = now
        try:
            _publish(self.path, self.collector, self._payload())
        except (OSError, ValueError, OverflowError):
            pass


class WriterDiagnostics:
    """Isolate failures of optional telemetry from the collector and its cleanup.

    Enter only under the SQLite writer lock. Passing None disables diagnostics.
    Errors in the body of the with statement still reach the caller.
    """

    def __init__(self, database, collector):
        self.database = database
        self.collector = collector
        self._active = None

    def __enter__(self):
        if self.database is not None:
            with suppress(Exception):
                self._active = Diagnostics(self.database, self.collector).__enter__()
                return self
        return None

    def __exit__(self, exc_type, exc, tb):
        if self._active is not None:
            with suppress(Exception):
                self._active.__exit__(exc_type, exc, tb)
        return False

    def cycle(self, seconds, *, skipped=0):
        with suppress(Exception):
            self._active.cycle(seconds, skipped=skipped)

    def heartbeat(self):
        with suppress(Exception):
            self._active.heartbeat()

    def write_error(self):
        with suppress(Exception):
            self._active.write_error()
