"""Host counters and the decision of which volume observations to store."""
from dataclasses import dataclass
import math

from .config import MetricsConfigError


@dataclass(frozen=True)
class Observation:
    metric: str
    value: float | None
    reason: str | None
    target_id: str = 'host'
    display_path: str = 'host'
    mount_points: tuple[str, ...] = ()
    metadata: dict | None = None


@dataclass(frozen=True)
class HostReading:
    cpu_percent: float | None = None
    cpu_ready: bool = False
    cpu_error: str | None = None
    memory_total: int | None = None
    memory_available: int | None = None
    memory_error: str | None = None
    swap_total: int | None = None
    swap_used: int | None = None
    swap_error: str | None = None


@dataclass(frozen=True)
class VolumeInfo:
    target_id: str
    display_path: str
    mount_points: tuple[str, ...]
    free_bytes: int | None
    reason: str | None
    stable: bool


@dataclass(frozen=True)
class VolumeCensus:
    ok: bool
    reason: str | None
    volumes: tuple[VolumeInfo, ...]
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class KnownVolume:
    """A volume series remembered from the previous successful poll."""

    target_id: str
    display_path: str
    mount_paths: tuple[str, ...]
    available: float | None
    reason: str | None


class PsutilHost:
    """Second CPU sample is the first one stored. The priming read is not a measurement."""

    def __init__(self):
        self._cpu_primed = False

    def read(self):
        import psutil
        cpu_percent, cpu_ready, cpu_error = None, False, None
        try:
            cpu_percent = psutil.cpu_percent(interval=None)
        except Exception:
            cpu_error = 'source_error'
        else:
            if self._cpu_primed:
                cpu_ready = True
            else:
                self._cpu_primed = True
        memory_total = memory_available = swap_total = swap_used = None
        memory_error = swap_error = None
        try:
            memory = psutil.virtual_memory()
            memory_total, memory_available = int(memory.total), int(memory.available)
        except Exception:
            memory_error = 'source_error'
        try:
            swap = psutil.swap_memory()
            swap_total, swap_used = int(swap.total), int(swap.used)
        except Exception:
            swap_error = 'source_error'
        return HostReading(
            cpu_percent, cpu_ready, cpu_error, memory_total, memory_available, memory_error,
            swap_total, swap_used, swap_error)


def read_volumes(include):
    import os
    if os.name == 'nt':
        from .volumes_windows import census_windows
        return census_windows(include)
    from .volumes_linux import census_linux
    return census_linux(include)


def host_observations(reading):
    items = []
    if reading.cpu_error:
        items.append(Observation('cpu.utilization', None, 'source_error'))
    elif reading.cpu_ready:
        cpu = _number(reading.cpu_percent)
        if cpu is None or cpu < 0 or cpu > 100:
            items.append(Observation('cpu.utilization', None, 'invalid_reading'))
        else:
            items.append(Observation('cpu.utilization', cpu, None))
    if reading.memory_error:
        items.extend(_failed('memory.available', 'memory.used', 'source_error'))
    else:
        total, available = _bytes(reading.memory_total), _bytes(reading.memory_available)
        if total is None or available is None or available > total:
            items.extend(_failed('memory.available', 'memory.used', 'invalid_reading'))
        else:
            items.append(Observation('memory.available', available, None))
            items.append(Observation('memory.used', total - available, None))
    if reading.swap_error:
        items.append(Observation('swap.used', None, 'source_error'))
    else:
        total, used = _bytes(reading.swap_total), _bytes(reading.swap_used)
        if total is None or used is None or used > total:
            items.append(Observation('swap.used', None, 'invalid_reading'))
        else:
            items.append(Observation('swap.used', used, None))
    return tuple(items)


def plan_volume_observations(include, census, previous):
    """Decide volume rows for one successful or failed census.

    `previous` remembers the id together with every selected mount path, not only
    the display path. A known volume that disappears is closed once on that same
    id. Later polls do not append another zero. A path that is still listed in
    mountinfo but cannot be stated stays a gap, not `missing`.
    """
    known = tuple(_as_known(item) for item in previous)
    if not census.ok:
        reason = census.reason or 'enumeration_failed'
        return tuple(
            Observation(metric, None, reason, item.target_id, item.display_path, item.mount_paths)
            for item in known
            if not _confirmed_missing(item)
            for metric in ('volume.free', 'volume.available'))
    points = []
    seen = set()
    covered = set(census.excluded)
    for volume in census.volumes:
        seen.add(volume.target_id)
        covered.update(volume.mount_points)
        covered.add(volume.display_path)
        mounts = volume.mount_points
        if volume.reason is not None or volume.free_bytes is None:
            reason = volume.reason or 'unreadable'
            points.append(Observation('volume.free', None, reason, volume.target_id, volume.display_path, mounts))
            points.append(Observation('volume.available', None, reason, volume.target_id, volume.display_path, mounts))
        else:
            points.append(Observation(
                'volume.free', float(volume.free_bytes), None, volume.target_id, volume.display_path, mounts))
            points.append(Observation(
                'volume.available', 1.0, None, volume.target_id, volume.display_path, mounts))
    owners = {}
    for item in known:
        for path in item.mount_paths:
            owners.setdefault(path, item.target_id)
    for item in known:
        if item.target_id in seen or not _selected(include, item):
            continue
        if _confirmed_missing(item):
            continue
        points.append(Observation(
            'volume.available', 0.0, 'missing', item.target_id, item.display_path, item.mount_paths))
        points.append(Observation(
            'volume.free', None, 'missing', item.target_id, item.display_path, item.mount_paths))
    if include is not None:
        for path in include:
            if path in covered or path in owners:
                continue
            points.append(Observation('volume.available', 0.0, 'missing', f'path:{path}', path, (path,)))
            points.append(Observation('volume.free', None, 'missing', f'path:{path}', path, (path,)))
    return tuple(points)


def require_psutil(config, importer=None):
    """Fail at startup when a psutil-backed group is enabled and psutil is not installed.

    Volumes and SMART do not use psutil. SMART looks for ``smartctl`` at sample time.
    """
    needed = [
        group.name for group in config.groups
        if group.enabled and group.name in (
            'cpu', 'memory', 'swap', 'disk', 'swap_activity', 'network', 'cores', 'temperature')]
    if not needed:
        return
    importer = importer or __import__
    try:
        importer('psutil')
    except ImportError:
        names = ', '.join(needed)
        raise MetricsConfigError(
            f'psutil is required for {names}; install the metrics extra: uv sync --locked --extra metrics') from None


def _confirmed_missing(item):
    return item.available == 0 and item.reason == 'missing'


def _as_known(item):
    if isinstance(item, KnownVolume):
        return item
    target, display = item
    paths = (display,) if display else ()
    return KnownVolume(target, display, paths, None, None)


def _selected(include, item):
    if include is None:
        return True
    wanted = set(include)
    return item.display_path in wanted or bool(wanted.intersection(item.mount_paths))


def _failed(left, right, reason):
    return (Observation(left, None, reason), Observation(right, None, reason))


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _bytes(value):
    number = _number(value)
    if number is None or number < 0 or int(number) != number:
        return None
    return number
