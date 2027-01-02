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
    sampled_wall: float | None = None
    cpu_sampled_wall: float | None = None
    memory_sampled_wall: float | None = None
    swap_sampled_wall: float | None = None


@dataclass(frozen=True)
class VolumeInfo:
    target_id: str
    display_path: str
    mount_points: tuple[str, ...]
    free_bytes: int | None
    reason: str | None
    stable: bool
    mount_modes: tuple[tuple[str, str], ...] = ()
    inodes_total: int | None = None
    inodes_free: int | None = None
    inode_reason: str | None = None
    inode_checked: bool = False
    ext4_errors: int | None = None
    ext4_first_error_time: int | None = None
    ext4_last_error_time: int | None = None
    ext4_errors_reason: str | None = None
    ext4_first_reason: str | None = None
    ext4_last_reason: str | None = None
    ext4_checked: bool = False
    holder: str | None = None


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
    metrics: tuple[str, ...] = ('volume.free', 'volume.available')


@dataclass(frozen=True)
class KnownMount:
    """One mount-point series. `volume.mount_rw` uses 0 for read-only, not for absence."""

    target_id: str
    display_path: str
    volume_id: str | None
    value: float | None
    reason: str | None


class PsutilHost:
    """Second CPU sample is the first one stored. The priming read is not a measurement.

    The CPU window lives on this instance and moves only when CPU is actually
    sampled. Memory and swap are read only when those groups are requested.
    A sample that the collector could not store is rewound to the last kept
    window, without another CPU read.
    """

    def __init__(self, clock=None):
        self._cpu_baseline = None
        self._clock = clock

    def bind_clock(self, clock):
        """Use the collector clock for the stamp taken right after each host group read."""
        self._clock = clock

    def hold_cpu_window(self):
        """Remember the CPU baseline before a sample that may fail to store."""
        return self._cpu_baseline

    def rewind_cpu_window(self, held):
        """Restore the CPU baseline when that sample was not stored."""
        self._cpu_baseline = held

    def read(self):
        """Full host sample for callers that still expect CPU, memory and swap together."""
        return self.read_due(('cpu', 'memory', 'swap'))

    def read_due(self, groups):
        """Sample only the named host groups. CPU baseline advances only for ``cpu``."""
        wanted = {getattr(group, 'name', group) for group in groups}
        import psutil
        cpu_percent, cpu_ready, cpu_error = None, False, None
        sampled_wall = None
        cpu_sampled_wall = memory_sampled_wall = swap_sampled_wall = None
        if 'cpu' in wanted:
            cpu_percent, cpu_ready, cpu_error = self._sample_cpu(psutil)
            cpu_sampled_wall = self._clock_wall()
            sampled_wall = cpu_sampled_wall
        memory_total = memory_available = swap_total = swap_used = None
        memory_error = swap_error = None
        if 'memory' in wanted:
            try:
                memory = psutil.virtual_memory()
                memory_total, memory_available = int(memory.total), int(memory.available)
            except Exception:
                memory_error = 'source_error'
            memory_sampled_wall = self._clock_wall()
        if 'swap' in wanted:
            try:
                swap = psutil.swap_memory()
                swap_total, swap_used = int(swap.total), int(swap.used)
            except Exception:
                swap_error = 'source_error'
            swap_sampled_wall = self._clock_wall()
        if sampled_wall is None:
            sampled_wall = (
                swap_sampled_wall if swap_sampled_wall is not None else memory_sampled_wall)
        if sampled_wall is None:
            sampled_wall = self._clock_wall()
        return HostReading(
            cpu_percent, cpu_ready, cpu_error, memory_total, memory_available, memory_error,
            swap_total, swap_used, swap_error, sampled_wall,
            cpu_sampled_wall, memory_sampled_wall, swap_sampled_wall)

    def _clock_wall(self):
        """Wall clock immediately after one host group read. None keeps the caller stamp."""
        clock = self._clock
        if clock is None:
            return None
        try:
            wall = float(clock.wall())
        except Exception:
            return None
        if not math.isfinite(wall):
            return None
        return wall

    def _sample_cpu(self, psutil):
        try:
            from .rates import split_cpu_time
            busy, total = split_cpu_time(psutil.cpu_times())
            if not _finite_cpu_pair(busy, total):
                raise ValueError('cpu times')
        except Exception:
            return None, False, 'source_error'
        previous = self._cpu_baseline
        self._cpu_baseline = (busy, total)
        if previous is None:
            return None, False, None
        busy_before, total_before = previous
        busy_delta = busy - busy_before
        total_delta = total - total_before
        if busy_delta < 0 or total_delta <= 0 or busy_delta > total_delta:
            return None, True, None
        return 100.0 * busy_delta / total_delta, True, None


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


def mount_target(path):
    """Series id of one mount point. Several mounts of one volume stay distinct."""
    return 'mount:' + path


def plan_volume_observations(include, census, previous, known_mounts=()):
    """Decide volume rows for one successful or failed census.

    `previous` remembers the id together with every selected mount path, not only
    the display path. A known volume that disappears is closed once on that same
    id. Later polls do not append another zero. A path that is still listed in
    mountinfo but cannot be stated stays a gap, not `missing`.

    Inodes and the ext4 counter stay on the volume id. `volume.mount_rw` is one
    series per mount point, because flags of the same volume can differ. A gap on
    one volume does not drop the others. `known_mounts` closes a removed mount
    once; 0 remains read-only and is never used for absence.
    """
    known = tuple(_as_known(item) for item in previous)
    remembered = tuple(known_mounts)
    if not census.ok:
        reason = census.reason or 'enumeration_failed'
        points = [
            Observation(metric, None, reason, item.target_id, item.display_path, item.mount_paths)
            for item in known
            if not _confirmed_missing(item)
            for metric in _gap_metrics(item)]
        points.extend(
            Observation(
                'volume.mount_rw', None, reason, mount.target_id, mount.display_path, (),
                _mount_meta(mount.volume_id))
            for mount in remembered
            if not _mount_already_missing(mount))
        return tuple(points)
    points = []
    seen = set()
    covered = set(census.excluded)
    current_paths = set()
    for volume in census.volumes:
        seen.add(volume.target_id)
        covered.update(volume.mount_points)
        covered.add(volume.display_path)
        current_paths.update(volume.mount_points)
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
        points.extend(_filesystem_points(volume))
    owners = {}
    for item in known:
        for path in item.mount_paths:
            owners.setdefault(path, item.target_id)
    closing = set()
    for item in known:
        if item.target_id in seen or not _selected(include, item):
            continue
        if _confirmed_missing(item):
            continue
        closing.add(item.target_id)
        points.append(Observation(
            'volume.available', 0.0, 'missing', item.target_id, item.display_path, item.mount_paths))
        points.append(Observation(
            'volume.free', None, 'missing', item.target_id, item.display_path, item.mount_paths))
        for metric in _gap_metrics(item):
            if metric in ('volume.free', 'volume.available'):
                continue
            points.append(Observation(
                metric, None, 'missing', item.target_id, item.display_path, item.mount_paths))
    if include is not None:
        for path in include:
            if path in covered or path in owners:
                continue
            points.append(Observation('volume.available', 0.0, 'missing', f'path:{path}', path, (path,)))
            points.append(Observation('volume.free', None, 'missing', f'path:{path}', path, (path,)))
    wanted = None if include is None else set(include)
    for mount in remembered:
        if mount.display_path in current_paths or _mount_already_missing(mount):
            continue
        if not _mount_selected(wanted, mount, seen, closing):
            continue
        points.append(Observation(
            'volume.mount_rw', None, 'missing', mount.target_id, mount.display_path, (),
            _mount_meta(mount.volume_id)))
    return tuple(points)


def _filesystem_points(volume):
    """Inode, ext4 and per-mount mode rows. Unchecked facts add nothing."""
    points = []
    identity = (volume.target_id, volume.display_path, volume.mount_points)
    if volume.inode_checked:
        if volume.inode_reason or volume.inodes_total is None or volume.inodes_free is None:
            reason = volume.inode_reason or 'unreadable'
            points.append(Observation('volume.inodes_total', None, reason, *identity))
            points.append(Observation('volume.inodes_free', None, reason, *identity))
        else:
            points.append(Observation('volume.inodes_total', float(volume.inodes_total), None, *identity))
            points.append(Observation('volume.inodes_free', float(volume.inodes_free), None, *identity))
    if volume.ext4_checked:
        meta = {'fstype': 'ext4'}
        fields = (
            ('volume.ext4_errors', volume.ext4_errors, volume.ext4_errors_reason),
            ('volume.ext4_first_error_time', volume.ext4_first_error_time, volume.ext4_first_reason),
            ('volume.ext4_last_error_time', volume.ext4_last_error_time, volume.ext4_last_reason),
        )
        for metric, value, reason in fields:
            if reason or value is None:
                points.append(Observation(metric, None, reason or 'unavailable', *identity, meta))
            else:
                points.append(Observation(metric, float(value), None, *identity, meta))
    for path, mode in volume.mount_modes:
        points.append(Observation(
            'volume.mount_rw', 1.0 if mode == 'rw' else 0.0, None,
            mount_target(path), path, (),
            {'volume_id': volume.target_id, 'mode': mode}))
    return points


def _gap_metrics(item):
    extras = [
        metric for metric in item.metrics
        if metric not in ('volume.free', 'volume.available', 'volume.mount_rw')]
    return ('volume.free', 'volume.available', *extras)


def _mount_meta(volume_id):
    if not volume_id:
        return None
    return {'volume_id': volume_id}


def _mount_already_missing(mount):
    return mount.value is None and mount.reason == 'missing'


def _mount_selected(include, mount, current_ids, closing_ids):
    if include is None:
        return True
    if mount.display_path in include:
        return True
    if mount.volume_id and (mount.volume_id in current_ids or mount.volume_id in closing_ids):
        return True
    return False


def require_psutil(config, importer=None):
    """Fail at startup when a psutil-backed group is enabled and psutil is not installed.

    Volumes, SMART and PSI do not use psutil. SMART looks for ``smartctl`` at sample time.
    PSI reads Linux pressure files and does not import psutil.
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


def _finite_cpu_pair(busy, total):
    return (
        isinstance(busy, (int, float)) and isinstance(total, (int, float))
        and not isinstance(busy, bool) and not isinstance(total, bool)
        and math.isfinite(busy) and math.isfinite(total)
        and busy >= 0 and total >= 0
    )
