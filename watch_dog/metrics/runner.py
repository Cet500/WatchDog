"""Collection loop. Volume polls, SMART and rollup never run on the thread that samples CPU."""
from pathlib import Path
import math
import sqlite3
import threading
import time

from ..diagnostics import WriterDiagnostics
from ..log import ObserverLog
from .config import GROUPS, SERIES_BY_GROUP, effective_stages
from .extended import ExtendedSources
from .sources import Observation, host_observations, plan_volume_observations, require_psutil
from .storage import MetricsStorageError, unix_microseconds

_STORE_WRITE_ERRORS = (MetricsStorageError, sqlite3.Error)

_HOST_GROUPS = frozenset({'cpu', 'memory', 'swap'})
_FAST_GROUPS = frozenset({'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure'})
# All due fast groups of one cycle share a commit. Including swap_activity keeps
# GROUPS order inside the batch and avoids flushing disk into a lone transaction.
# A later hung read still publishes already collected polls after this delay.
_COMBINE_FAST_GROUPS = frozenset({'disk', 'swap_activity', 'network', 'cores', 'pressure', 'temperature'})
_FAST_BATCH_DELAY = 0.25
_SLOW_GROUPS = frozenset({'volumes', 'smart'})
_combined_fallback_noted = False
if set(GROUPS) != _HOST_GROUPS | _FAST_GROUPS | _SLOW_GROUPS:
    raise RuntimeError('a metrics group has no poll path')
if _COMBINE_FAST_GROUPS != _FAST_GROUPS:
    raise RuntimeError('fast combine set drifted from fast poll groups')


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


def _overdue_periods(mono, due, interval):
    """Full missed periods of one planned group since its due instant."""
    if interval <= 0:
        return 0
    late = mono - due
    if late <= 0:
        return 0
    return int(late // interval)


def _locked_writer_database(store):
    """Database path of an open writer store that still holds its lock.

    Dummy test stores without an open working database are ignored so a sidecar
    is not created beside a missing journal.
    """
    try:
        conn = getattr(store, 'conn', None)
        lock = getattr(store, '_lock', None)
        if conn is None or lock is None:
            return None
        if getattr(lock, 'file', None) is None:
            return None
        path = store.config.storage.path
        path = Path(path)
        if not path.is_file():
            return None
    except Exception:
        return None
    return path


_WRITE_METHODS = ('commit_poll', 'commit_polls', 'rollup')


class _StoreWrites:
    """Count a failed outer store write once; nested calls stay on the original."""

    def __init__(self, store, diag):
        self._store = store
        self._diag = diag

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        if name not in _WRITE_METHODS or not callable(attr):
            return attr
        diag = self._diag

        def counted(*args, **kwargs):
            try:
                return attr(*args, **kwargs)
            except Exception:
                diag.write_error()
                raise

        return counted


def run_metrics(config, stop, *, host, volumes, clock, store, log=None, rollup_pause=None, extended=None,
                combine_fast=True):
    require_psutil(config)
    extended = ExtendedSources(clock) if extended is None else extended
    bind = getattr(extended, 'bind_clock', None)
    if bind is not None:
        bind(clock)
    bind_host = getattr(host, 'bind_clock', None)
    if bind_host is not None:
        bind_host(clock)
    log = log or ObserverLog(None)
    log_profile(config, log)
    with WriterDiagnostics(_locked_writer_database(store), 'metrics') as diag:
        _run_metrics_schedule(
            config, stop, host=host, volumes=volumes, clock=clock,
            store=_StoreWrites(store, diag) if diag is not None else store,
            log=log, rollup_pause=rollup_pause, extended=extended,
            combine_fast=combine_fast, diag=diag)


def _run_metrics_schedule(config, stop, *, host, volumes, clock, store, log, rollup_pause,
                          extended, combine_fast, diag):
    volume_job, smart_job, rollup_job = _Job(), _Job(), _Job()
    now = clock.monotonic()
    next_due = {group.name: now for group in config.groups if group.enabled}
    next_rollup = now
    while not stop.is_set():
        mono = clock.monotonic()
        wall = clock.wall()
        skipped = 0
        worked = False
        host_due = [
            group for group in config.groups
            if group.enabled and group.name in _HOST_GROUPS
            and mono + 1e-9 >= next_due.get(group.name, mono + 1)]
        if host_due:
            worked = True
            for group in host_due:
                skipped += _overdue_periods(mono, next_due.get(group.name, mono), group.interval_seconds)
            _store_host_polls(store, host_due, host, wall, log, clock=clock)
            for group in host_due:
                next_due[group.name] = mono + group.interval_seconds
        if combine_fast:
            due_fast = []
            for group in config.groups:
                if not group.enabled or group.name not in _FAST_GROUPS:
                    continue
                if mono + 1e-9 < next_due.get(group.name, mono + 1):
                    continue
                due_fast.append(group)
            if due_fast:
                worked = True
                for group in due_fast:
                    skipped += _overdue_periods(
                        mono, next_due.get(group.name, mono), group.interval_seconds)
                poll_fast_groups(store, due_fast, extended, config, wall, log, clock=clock)
                for group in due_fast:
                    next_due[group.name] = mono + group.interval_seconds
        else:
            for group in config.groups:
                if not group.enabled or group.name not in _FAST_GROUPS:
                    continue
                if mono + 1e-9 < next_due.get(group.name, mono + 1):
                    continue
                worked = True
                skipped += _overdue_periods(
                    mono, next_due.get(group.name, mono), group.interval_seconds)
                _poll_extended(store, group, extended, config, wall, log, clock=clock)
                next_due[group.name] = mono + group.interval_seconds
        volumes_group = config.group('volumes')
        if volumes_group.enabled and mono + 1e-9 >= next_due.get('volumes', mono + 1):
            worked = True
            skipped += _overdue_periods(
                mono, next_due.get('volumes', mono), volumes_group.interval_seconds)
            slot = slot_to_sample(wall, volumes_group.interval_seconds, store.cursor('volumes'))
            next_due['volumes'] = mono + volumes_group.interval_seconds
            if slot is not None and not _start_volumes(
                    volume_job, store, config, slot, wall, volumes, log, clock=clock):
                skipped += 1
                store.commit_poll(
                    'volumes', slot, volumes_group.interval_seconds, int(wall), (),
                    observed_at_us=unix_microseconds(wall))
        smart_group = config.group('smart')
        if smart_group.enabled and mono + 1e-9 >= next_due.get('smart', mono + 1):
            worked = True
            skipped += _overdue_periods(
                mono, next_due.get('smart', mono), smart_group.interval_seconds)
            slot = slot_to_sample(wall, smart_group.interval_seconds, store.cursor('smart'))
            next_due['smart'] = mono + smart_group.interval_seconds
            if slot is not None and not _start_smart(
                    smart_job, store, config, slot, wall, extended, log, clock=clock):
                skipped += 1
                store.commit_poll(
                    'smart', slot, smart_group.interval_seconds, int(wall), (),
                    observed_at_us=unix_microseconds(wall))
        if not rollup_job.busy() and mono + 1e-9 >= next_rollup:
            rollup_job.start(lambda: _safe_rollup(store, clock, log, rollup_pause))
            next_rollup = mono + 5
        if diag is not None:
            if worked:
                duration = clock.monotonic() - mono
                if duration < 0:
                    duration = 0.0
                diag.cycle(duration, skipped=skipped)
            else:
                diag.heartbeat()
        delay = min(next_due.values(), default=mono + 5) - clock.monotonic()
        clock.sleep(0.2 if delay > 0.2 else max(delay, 0.01), stop)
    volume_job.join(1)
    smart_job.join(1)
    rollup_job.join(1)


def _poll_host(store, groups, host, wall, log, clock=None):
    _store_host_polls(store, groups, host, wall, log, clock=clock)


def _store_host_polls(store, groups, host, wall, log, clock=None):
    """Sample due host groups and keep the CPU window only after a stored CPU poll.

    The commit result is taken from the write attempt itself. The collector does
    not read the cursor or sample CPU again to confirm storage.
    """
    held, can_rewind = _hold_host_cpu(host)
    polls = _host_polls(store, groups, host, wall, log, clock=clock)
    sampled_cpu = any(poll[0] == 'cpu' for poll in polls)
    stored = set()
    try:
        _commit_polls(store, polls, log, stored_out=stored)
    finally:
        if sampled_cpu and can_rewind and 'cpu' not in stored:
            _rewind_host_cpu(host, held)


def _hold_host_cpu(host):
    hold = getattr(host, 'hold_cpu_window', None)
    if not callable(hold):
        return None, False
    return hold(), True


def _rewind_host_cpu(host, held):
    rewind = getattr(host, 'rewind_cpu_window', None)
    if callable(rewind):
        rewind(held)


def _hold_cores(extended):
    hold = getattr(extended, 'hold_cores_window', None)
    if not callable(hold):
        return None, False
    return hold(), True


def _rewind_cores(extended, held):
    rewind = getattr(extended, 'rewind_cores_window', None)
    if callable(rewind):
        rewind(held)


def _sample_wall(clock, wall, *stamps):
    """Use a group stamp first, then a shared source stamp or the completion time."""
    for stamp in stamps:
        if type(stamp) in (float, int) and math.isfinite(stamp):
            return stamp
    if clock is not None:
        try:
            now = float(clock.wall())
            if math.isfinite(now):
                return now
        except Exception:
            pass
    return wall


def _host_polls(store, groups, host, wall, log, clock=None):
    due = []
    for group in groups:
        slot = slot_to_sample(wall, group.interval_seconds, store.cursor(group.name))
        if slot is not None:
            due.append((group, slot))
    if not due:
        return []
    try:
        reading = _sample_host(host, tuple(group for group, _slot in due))
    except Exception:
        reading = None
        log.line('watch-dog-metrics: host sample failed')
    polls = []
    for group, slot in due:
        if reading is None:
            observations = tuple(
                Observation(metric, None, 'source_error') for metric in SERIES_BY_GROUP[group.name])
            sample_wall = _sample_wall(clock, wall)
        else:
            wanted = set(SERIES_BY_GROUP[group.name])
            observations = tuple(item for item in host_observations(reading) if item.metric in wanted)
            sample_wall = _sample_wall(
                clock, wall, getattr(reading, f'{group.name}_sampled_wall', None),
                getattr(reading, 'sampled_wall', None))
        polls.append((
            group.name, slot, group.interval_seconds, int(sample_wall), observations,
            {'observed_at_us': unix_microseconds(sample_wall)}))
    return polls


def _sample_host(host, groups):
    """Prefer a group-aware reader so CPU is not sampled on a memory-only poll.

    Test doubles that only implement ``read()`` keep the previous call.
    """
    read_due = getattr(host, 'read_due', None)
    if callable(read_due):
        return read_due(tuple(group.name for group in groups))
    return host.read()


def poll_fast_groups(store, groups, extended, config, wall, log, *, combine=True, clock=None):
    """Collect due fast groups, then store. combine=False restores per-group commits.

    Reads stay off the write transaction. Slow volume/SMART jobs are not started
    or joined here. Compatible fast groups already collected for this cycle share
    one commit; group order follows config.GROUPS. If a later fast read stalls,
    already collected polls are stored about 250 ms after the first ready poll.
    """
    groups = tuple(groups)
    pending = []
    batch = None
    stored = set()
    held_cores, can_rewind_cores = None, False
    if combine and sum(1 for group in groups if group.name in _COMBINE_FAST_GROUPS) >= 2:
        batch = _FastBatch(store, log, _FAST_BATCH_DELAY, stored)

    def flush():
        if pending:
            _commit_polls(store, tuple(pending), log, stored_out=stored)
            pending.clear()

    try:
        for group in groups:
            if group.name not in _FAST_GROUPS:
                continue
            if combine and group.name in _COMBINE_FAST_GROUPS:
                if group.name == 'cores':
                    held_cores, can_rewind_cores = _hold_cores(extended)
                poll = _extended_poll(store, group, extended, config, wall, log, clock=clock)
                if poll is not None:
                    if batch is not None:
                        batch.add(poll)
                    else:
                        pending.append(poll)
                continue
            if batch is not None:
                batch.finish()
                batch = None
            else:
                flush()
            _poll_extended(store, group, extended, config, wall, log, clock=clock)
        if batch is not None:
            batch.finish()
            batch = None
        else:
            flush()
    finally:
        if batch is not None:
            batch.abort()
            batch = None
        if can_rewind_cores and 'cores' not in stored:
            _rewind_cores(extended, held_cores)


class _FastBatch:
    """Hold combined fast polls and publish them if a later source stalls."""

    def __init__(self, store, log, delay, stored=None):
        self._store = store
        self._log = log
        self._delay = delay
        self._lock = threading.Lock()
        self._pending = []
        self._timer = None
        self._error = None
        self._closed = False
        self.stored = set() if stored is None else stored

    def add(self, poll):
        with self._lock:
            self._raise_locked()
            self._pending.append(poll)
            self._arm_locked()

    def finish(self):
        self._shutdown(flush=True, propagate=True)

    def abort(self):
        self._shutdown(flush=False, propagate=False)

    def _shutdown(self, flush, propagate):
        with self._lock:
            self._closed = True
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
            timer.join()
        if propagate:
            with self._lock:
                self._raise_locked()
        if flush:
            self._flush()

    def _arm_locked(self):
        if self._closed or not self._pending or self._timer is not None:
            return
        timer = threading.Timer(self._delay, self._on_timer)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _on_timer(self):
        try:
            self._flush()
        except Exception as exc:
            with self._lock:
                if self._error is None:
                    self._error = exc
        finally:
            with self._lock:
                if self._timer is threading.current_thread():
                    self._timer = None
                if not self._closed and self._error is None:
                    self._arm_locked()

    def _flush(self):
        with self._lock:
            if not self._pending:
                return
            polls = tuple(self._pending)
            self._pending.clear()
        _commit_polls(self._store, polls, self._log, stored_out=self.stored)

    def _raise_locked(self):
        if self._error is not None:
            raise self._error


def _poll_extended(store, group, extended, config, wall, log, clock=None):
    held, can_rewind = (None, False)
    if group.name == 'cores':
        held, can_rewind = _hold_cores(extended)
    poll = _extended_poll(store, group, extended, config, wall, log, clock=clock)
    if poll is None:
        return
    stored = set()
    try:
        _commit_polls(store, (poll,), log, stored_out=stored)
    finally:
        if can_rewind and 'cores' not in stored:
            _rewind_cores(extended, held)


def _extended_poll(store, group, extended, config, wall, log, clock=None):
    if group.name == 'disk':
        return _disk_poll(store, group, extended, config, wall, log, clock=clock)
    slot = slot_to_sample(wall, group.interval_seconds, store.cursor(group.name))
    if slot is None:
        return None
    counter_reader = getattr(extended, 'read_counters', None) if group.name == 'network' else None
    targets = {} if counter_reader is not None else None
    census_ok = True
    sampled = None
    try:
        if counter_reader is None:
            observations = tuple(extended.read(group.name, config, wall))
        else:
            poll = counter_reader(group.name, config, wall)
            observations, targets = poll.observations, poll.targets
            sampled = getattr(poll, 'sampled_wall', None)
    except Exception:
        census_ok = False
        observations = _extended_errors(group.name)
        log.line(f'watch-dog-metrics: {group.name} sample failed')
    sample_wall = _sample_wall(clock, wall, sampled)
    return (
        group.name, slot, group.interval_seconds, int(sample_wall), observations, {
            'census_ok': census_ok,
            'counter_targets': targets,
            'device_sightings': None,
            'observed_at_us': unix_microseconds(sample_wall),
        })


def _disk_poll(store, group, extended, config, wall, log, clock=None):
    """Read disk counters first, then bind the slot to that sample.

    Cursor and diskstats may stall. The published slot follows the wall clock
    taken with the counters, not the cycle start and not a stamp from before
    the wait. A repeated or rolled-back slot is not stored, and the rate book
    stays on the last published baseline.
    """
    sample_wall = wall
    capture = None
    poll = None
    targets = {}
    census_ok = True
    device_sightings = None
    observations = None
    capture_disk = getattr(extended, 'capture_disk', None)
    observe_disk = getattr(extended, 'observe_disk', None)
    if capture_disk is None or observe_disk is None:
        # Legacy readers update their own baseline during read_counters.
        # Avoid consuming a duplicate slot and pass a fresh timestamp.
        cursor = store.cursor(group.name)
        wall = _sample_wall(clock, wall)
        if slot_to_sample(wall, group.interval_seconds, cursor) is None:
            return None
    try:
        if capture_disk is not None and observe_disk is not None:
            capture = capture_disk(config, wall)
            sampled = getattr(capture, 'sampled_wall', None)
            if sampled is not None:
                sample_wall = sampled
            elif clock is not None:
                sample_wall = _sample_wall(clock, wall)
        else:
            counter_reader = getattr(extended, 'read_counters', None)
            if counter_reader is None:
                observations = tuple(extended.read(group.name, config, wall))
                targets = None
                if clock is not None:
                    sample_wall = _sample_wall(clock, wall)
            else:
                poll = counter_reader(group.name, config, wall)
                observations, targets = poll.observations, poll.targets
                device_sightings = tuple(getattr(poll, 'devices', ()) or ())
                sampled = getattr(poll, 'sampled_wall', None)
                if sampled is not None:
                    sample_wall = sampled
                elif clock is not None:
                    sample_wall = _sample_wall(clock, wall)
    except Exception:
        census_ok = False
        capture = None
        device_sightings = None
        observations = _extended_errors(group.name)
        targets = {}
        log.line(f'watch-dog-metrics: {group.name} sample failed')
        if clock is not None:
            sample_wall = _sample_wall(clock, sample_wall)
    cursor = store.cursor(group.name)
    slot = slot_to_sample(sample_wall, group.interval_seconds, cursor)
    if slot is None:
        return None
    begin = getattr(extended, 'begin_disk_slot', None)
    if begin is not None:
        begin(cursor, slot)
        if capture is None and not census_ok:
            extended.reset_disk_rates()
    if capture is not None:
        try:
            poll = observe_disk(capture)
            observations, targets = poll.observations, poll.targets
            device_sightings = tuple(getattr(poll, 'devices', ()) or ())
        except Exception:
            census_ok = False
            device_sightings = None
            observations = _extended_errors(group.name)
            targets = {}
            log.line(f'watch-dog-metrics: {group.name} sample failed')
    return (
        group.name, slot, group.interval_seconds, int(sample_wall), observations, {
            'census_ok': census_ok,
            'counter_targets': targets,
            'device_sightings': device_sightings,
            'observed_at_us': unix_microseconds(sample_wall),
        })


def _commit_polls(store, polls, log, stored_out=None):
    """Store polls and return the group names whose write succeeded.

    ``stored_out`` is updated as each group is confirmed, including when a later
    sqlite3.Error aborts the remaining writes. Combined sqlite3.Error leaves it
    empty because that transaction rolls back as a whole.
    """
    global _combined_fallback_noted
    if not polls:
        return frozenset()
    stored = set() if stored_out is None else stored_out
    commit_many = getattr(store, 'commit_polls', None)
    if commit_many is not None and len(polls) > 1:
        try:
            commit_many(polls)
            _combined_fallback_noted = False
            names = frozenset(poll[0] for poll in polls)
            stored.update(names)
            return names
        except MetricsStorageError:
            _note_combined_fallback(log, polls)
    for group, slot, interval, observed_at, observations, options in polls:
        try:
            store.commit_poll(
                group, slot, interval, observed_at, observations,
                census_ok=options.get('census_ok', True),
                counter_targets=options.get('counter_targets'),
                smart_targets=options.get('smart_targets'),
                device_sightings=options.get('device_sightings'),
                volume_placements=options.get('volume_placements'),
                observed_at_us=options.get('observed_at_us'))
            stored.add(group)
        except MetricsStorageError:
            log.line(f'watch-dog-metrics: {group} sample was not stored')
    return frozenset(stored)


def _note_combined_fallback(log, polls):
    """One safe line per combined-commit incident. No paths, values or exception text."""
    global _combined_fallback_noted
    if _combined_fallback_noted:
        return
    names = ','.join(str(poll[0]) for poll in polls)
    log.line(
        f'watch-dog-metrics: combined commit failed for {names}; storing groups separately')
    _combined_fallback_noted = True


def _extended_errors(group):
    if group == 'network':
        return tuple(
            Observation(metric, None, 'source_error', f'net-group:{target}', label)
            for target, label in (('external', 'External'), ('docker', 'Docker'))
            for metric in SERIES_BY_GROUP[group] if metric.startswith('net.group.'))
    if group == 'temperature':
        return ()
    return tuple(Observation(metric, None, 'source_error') for metric in SERIES_BY_GROUP[group])


def _slow_sample_wall(clock, wall):
    """Wall clock after a volumes/SMART read returns.

    The slot stays the cycle slot chosen before the background job. The stored
    observation time is the collector clock after that slow read, not the tick
    start and not a guessed instant inside the wait. Without a clock the
    caller stamp is kept.
    """
    if clock is None:
        return wall
    return _sample_wall(clock, wall)


def _start_smart(job, store, config, slot, wall, extended, log, clock=None):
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
        sample_wall = _slow_sample_wall(clock, wall)
        denied = sum(point.metric == 'smart.passed' and point.reason == 'permission_denied'
                     for point in observations)
        if denied:
            log.line(f'watch-dog-metrics: smart permission_denied on {denied} device(s)')
        try:
            store.commit_poll('smart', slot, interval, int(sample_wall), observations,
                              census_ok=census_ok, smart_targets=targets,
                              observed_at_us=unix_microseconds(sample_wall))
        except _STORE_WRITE_ERRORS:
            log.line('watch-dog-metrics: smart sample was not stored')

    return job.start(work)


def _start_volumes(job, store, config, slot, wall, volumes, log, clock=None):
    interval = config.group('volumes').interval_seconds
    include = config.volume_include

    def work():
        try:
            census = volumes(include)
        except Exception:
            from .sources import VolumeCensus
            census = VolumeCensus(False, 'enumeration_failed', ())
            log.line('watch-dog-metrics: volume enumeration failed')
        sample_wall = _slow_sample_wall(clock, wall)
        try:
            previous = store.volume_memory()
            known_mounts = store.mount_memory() if hasattr(store, 'mount_memory') else ()
            observations = plan_volume_observations(include, census, previous, known_mounts)
            placements = None
            if census.ok:
                placements = tuple(
                    (item.target_id, item.mount_points, item.holder) for item in census.volumes)
            store.commit_poll(
                'volumes', slot, interval, int(sample_wall), observations,
                census_ok=census.ok, volume_placements=placements,
                observed_at_us=unix_microseconds(sample_wall))
        except _STORE_WRITE_ERRORS:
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
