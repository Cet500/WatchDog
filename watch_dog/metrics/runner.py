"""Collection loop. Volume polls, SMART and rollup never run on the thread that samples CPU."""
import threading
import time

from ..log import ObserverLog
from .config import GROUPS, SERIES_BY_GROUP, effective_stages
from .extended import ExtendedSources
from .sources import HostReading, Observation, host_observations, plan_volume_observations, require_psutil
from .storage import MetricsStorageError

_HOST_GROUPS = frozenset({'cpu', 'memory', 'swap'})
_FAST_GROUPS = frozenset({'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure'})
_SLOW_GROUPS = frozenset({'volumes', 'smart'})
if set(GROUPS) != _HOST_GROUPS | _FAST_GROUPS | _SLOW_GROUPS:
    raise RuntimeError('a metrics group has no poll path')


def slot_to_sample(wall_time, interval, last_slot):
    """Current UTC slot. Slots skipped while the process was down are left empty."""
    slot = int(wall_time) // interval * interval
    if last_slot is not None and slot <= last_slot:
        return None
    return slot


def log_profile(config, log):
    for group in config.groups:
        if not group.enabled:
            log.line(f'watch-dog-metrics: {group.name}: disabled')
            continue
        profile = effective_stages(group.interval_seconds, config.storage.stages)
        rendered = ', '.join(
            f'age={stage.start_age_seconds}s step={stage.bucket_seconds}s' for stage in profile)
        for metric in SERIES_BY_GROUP[group.name]:
            log.line(f'watch-dog-metrics: {metric}: {rendered}')
    log.line(
        f'watch-dog-metrics: retention={config.storage.retention_seconds}s database={config.storage.path}')


class SystemClock:
    def monotonic(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def sleep(self, seconds, stop):
        stop.wait(seconds)


def run_metrics(config, stop, *, host, volumes, clock, store, log=None, rollup_pause=None, extended=None):
    require_psutil(config)
    extended = ExtendedSources() if extended is None else extended
    log = log or ObserverLog(None)
    log_profile(config, log)
    volume_job = _Job()
    smart_job = _Job()
    rollup_job = _Job()
    now = clock.monotonic()
    next_due = {group.name: now for group in config.groups if group.enabled}
    next_rollup = now
    while not stop.is_set():
        mono = clock.monotonic()
        wall = clock.wall()
        host_due = [
            group for group in config.groups
            if group.enabled and group.name in _HOST_GROUPS
            and mono + 1e-9 >= next_due.get(group.name, mono + 1)]
        if host_due:
            _poll_host(store, host_due, host, wall, log)
            for group in host_due:
                next_due[group.name] = mono + group.interval_seconds
        for group in config.groups:
            if not group.enabled or group.name not in _FAST_GROUPS:
                continue
            if mono + 1e-9 < next_due.get(group.name, mono + 1):
                continue
            _poll_extended(store, group, extended, config, wall, log)
            next_due[group.name] = mono + group.interval_seconds
        volumes_group = config.group('volumes')
        if volumes_group.enabled and mono + 1e-9 >= next_due.get('volumes', mono + 1):
            slot = slot_to_sample(wall, volumes_group.interval_seconds, store.cursor('volumes'))
            next_due['volumes'] = mono + volumes_group.interval_seconds
            if slot is not None and not _start_volumes(
                    volume_job, store, config, slot, wall, volumes, log):
                store.commit_poll('volumes', slot, volumes_group.interval_seconds, int(wall), ())
        smart_group = config.group('smart')
        if smart_group.enabled and mono + 1e-9 >= next_due.get('smart', mono + 1):
            slot = slot_to_sample(wall, smart_group.interval_seconds, store.cursor('smart'))
            next_due['smart'] = mono + smart_group.interval_seconds
            if slot is not None and not _start_smart(
                    smart_job, store, config, slot, wall, extended, log):
                store.commit_poll('smart', slot, smart_group.interval_seconds, int(wall), ())
        if not rollup_job.busy() and mono + 1e-9 >= next_rollup:
            rollup_job.start(lambda: _safe_rollup(store, clock, log, rollup_pause))
            next_rollup = mono + 5
        delay = min(next_due.values(), default=mono + 5) - clock.monotonic()
        clock.sleep(0.2 if delay > 0.2 else max(delay, 0.01), stop)
    volume_job.join(1)
    smart_job.join(1)
    rollup_job.join(1)


def _poll_host(store, groups, host, wall, log):
    try:
        reading = host.read()
    except Exception:
        reading = None
        log.line('watch-dog-metrics: host sample failed')
    observed = int(wall)
    for group in groups:
        slot = slot_to_sample(wall, group.interval_seconds, store.cursor(group.name))
        if slot is None:
            continue
        if reading is None:
            observations = tuple(
                Observation(metric, None, 'source_error') for metric in SERIES_BY_GROUP[group.name])
        else:
            wanted = set(SERIES_BY_GROUP[group.name])
            observations = tuple(item for item in host_observations(reading) if item.metric in wanted)
        try:
            store.commit_poll(group.name, slot, group.interval_seconds, observed, observations)
        except MetricsStorageError:
            log.line(f'watch-dog-metrics: {group.name} sample was not stored')


def _poll_extended(store, group, extended, config, wall, log):
    slot = slot_to_sample(wall, group.interval_seconds, store.cursor(group.name))
    if slot is None:
        return
    counter_reader = getattr(extended, 'read_counters', None) if group.name in ('disk', 'network') else None
    targets = {} if counter_reader is not None else None
    census_ok = True
    device_sightings = None
    try:
        if counter_reader is None:
            observations = tuple(extended.read(group.name, config, wall))
        else:
            poll = counter_reader(group.name, config, wall)
            observations, targets = poll.observations, poll.targets
            if group.name == 'disk':
                device_sightings = tuple(getattr(poll, 'devices', ()) or ())
    except Exception:
        census_ok = False
        device_sightings = None
        observations = _extended_errors(group.name)
        log.line(f'watch-dog-metrics: {group.name} sample failed')
    try:
        store.commit_poll(
            group.name, slot, group.interval_seconds, int(wall), observations,
            census_ok=census_ok, counter_targets=targets, device_sightings=device_sightings)
    except MetricsStorageError:
        log.line(f'watch-dog-metrics: {group.name} sample was not stored')


def _extended_errors(group):
    if group == 'network':
        return tuple(
            Observation(metric, None, 'source_error', f'net-group:{target}', label)
            for target, label in (('external', 'External'), ('docker', 'Docker'))
            for metric in SERIES_BY_GROUP[group] if metric.startswith('net.group.'))
    if group == 'temperature':
        return ()
    return tuple(Observation(metric, None, 'source_error') for metric in SERIES_BY_GROUP[group])


def _start_smart(job, store, config, slot, wall, extended, log):
    interval = config.group('smart').interval_seconds

    def work():
        targets = None
        census_ok = True
        try:
            reader = getattr(extended, 'read_smart', None)
            if reader is None:
                observations = tuple(extended.read('smart', config, wall))
            else:
                poll = reader()
                observations = poll.observations
                census_ok = poll.targets is not None
                targets = poll.targets or frozenset()
        except Exception:
            observations = (Observation('smart.passed', None, 'source_error', 'host', 'smartctl'),)
            targets, census_ok = frozenset(), False
            log.line('watch-dog-metrics: smart sample failed')
        denied = sum(point.metric == 'smart.passed' and point.reason == 'permission_denied'
                     for point in observations)
        if denied:
            log.line(f'watch-dog-metrics: smart permission_denied on {denied} device(s)')
        try:
            store.commit_poll('smart', slot, interval, int(wall), observations,
                              census_ok=census_ok, smart_targets=targets)
        except MetricsStorageError:
            log.line('watch-dog-metrics: smart sample was not stored')

    return job.start(work)


def _start_volumes(job, store, config, slot, wall, volumes, log):
    interval = config.group('volumes').interval_seconds
    include = config.volume_include

    def work():
        try:
            census = volumes(include)
        except Exception:
            from .sources import VolumeCensus
            census = VolumeCensus(False, 'enumeration_failed', ())
            log.line('watch-dog-metrics: volume enumeration failed')
        try:
            previous = store.volume_memory()
            known_mounts = store.mount_memory() if hasattr(store, 'mount_memory') else ()
            observations = plan_volume_observations(include, census, previous, known_mounts)
            placements = None
            if census.ok:
                placements = tuple(
                    (item.target_id, item.mount_points, item.holder) for item in census.volumes)
            store.commit_poll(
                'volumes', slot, interval, int(wall), observations,
                census_ok=census.ok, volume_placements=placements)
        except MetricsStorageError:
            log.line('watch-dog-metrics: volume sample was not stored')

    return job.start(work)


def _safe_rollup(store, clock, log, pause):
    try:
        if pause is not None:
            pause()
        store.rollup(int(clock.wall()))
    except Exception:
        log.line('watch-dog-metrics: rollup failed')


class _Job:
    def __init__(self):
        self._thread = None

    def busy(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self, target):
        if self.busy():
            return False
        self._thread = threading.Thread(target=target, name='watch-dog-metrics', daemon=True)
        self._thread.start()
        return True

    def join(self, timeout):
        if self._thread is not None:
            self._thread.join(timeout)
