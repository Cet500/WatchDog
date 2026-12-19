"""Host-wide Linux PSI. One read of each pressure file, no cgroup walk."""
import math
from pathlib import Path
import sys

from .config import SERIES_BY_GROUP
from .sources import Observation

_RESOURCES = ('cpu', 'memory', 'io')
_MODES = {
    'cpu': ('some',),
    'memory': ('some', 'full'),
    'io': ('some', 'full'),
}
_AVERAGES = ('avg10', 'avg60', 'avg300')
_KEYS = frozenset((*_AVERAGES, 'total'))
_DUPLICATE = object()


def parse_pressure(resource: str, text: str) -> tuple[Observation, ...]:
    """Fixed observations for one PSI file.

    A missing mode or field is ``unavailable``. A damaged field is
    ``source_error`` and leaves its neighbours alone. A repeated mode line
    makes that mode ambiguous. System CPU ``full`` is not a series.
    """
    modes = _MODES.get(resource)
    if modes is None:
        raise ValueError(resource)
    lines = {mode: [] for mode in modes}
    for raw in text.splitlines():
        parts = raw.split()
        if not parts or parts[0] not in lines:
            continue
        lines[parts[0]].append(parts[1:])
    points = []
    for mode in modes:
        found = lines[mode]
        ambiguous = len(found) > 1
        fields = None if ambiguous or not found else _fields(found[0])
        for key in (*_AVERAGES, 'total'):
            metric = _metric(resource, mode, key)
            if ambiguous:
                points.append(Observation(metric, None, 'source_error'))
                continue
            if fields is None or key not in fields:
                points.append(Observation(metric, None, 'unavailable'))
                continue
            raw_value = fields[key]
            if raw_value is _DUPLICATE:
                points.append(Observation(metric, None, 'source_error'))
                continue
            value, reason = _number(key, raw_value)
            points.append(Observation(metric, value, reason))
    return tuple(points)


def read_pressure(root: Path = Path('/proc/pressure')) -> tuple[Observation, ...]:
    """Read cpu, memory and io once. Other platforms return ``unsupported`` without reading."""
    if sys.platform != 'linux':
        return tuple(
            Observation(metric, None, 'unsupported')
            for metric in SERIES_BY_GROUP['pressure'])
    root = Path(root)
    points = []
    for resource in _RESOURCES:
        points.extend(_read_resource(root / resource, resource))
    return tuple(points)


def _read_resource(path, resource):
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return _failed(resource, 'unavailable')
    except PermissionError:
        return _failed(resource, 'permission_denied')
    except OSError:
        return _failed(resource, 'source_error')
    except UnicodeError:
        return _failed(resource, 'source_error')
    return parse_pressure(resource, text)


def _failed(resource, reason):
    prefix = f'pressure.{resource}.'
    return tuple(
        Observation(metric, None, reason)
        for metric in SERIES_BY_GROUP['pressure']
        if metric.startswith(prefix))


def _fields(tokens):
    found = {}
    for token in tokens:
        key, sep, raw = token.partition('=')
        if sep != '=' or key not in _KEYS:
            continue
        if key in found:
            found[key] = _DUPLICATE
            continue
        found[key] = raw
    return found


def _metric(resource, mode, key):
    suffix = 'total_seconds' if key == 'total' else key
    return f'pressure.{resource}.{mode}.{suffix}'


def _number(key, raw):
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None, 'source_error'
    if not math.isfinite(number):
        return None, 'source_error'
    if key == 'total':
        if number < 0:
            return None, 'source_error'
        return number / 1_000_000, None
    if number < 0 or number > 100:
        return None, 'source_error'
    return number, None
