"""Three schedules. A slow Docker or service poll does not run on the host thread.

Subscription modes keep the full walk off the tracked tick. The presence loop
owns startup, recovery, mixed intervals, and a coalesced manual reconcile.
"""
from dataclasses import replace
import sys
import threading
import time

from ..diagnostics import WriterDiagnostics
from ..log import ObserverLog
from .docker import DockerPoll
from .presence import KernelEvent, PresenceBook, ReconcileResult, reconcile
from .sources import ProcessList, ServiceReport, plan_tracked, process_identity
from .storage import BATCH_LIMIT


def slot_to_sample(wall_time, interval, last_slot):
    slot = int(wall_time) // interval * interval
    if last_slot is not None and slot <= last_slot:
        return None
    return slot


class SystemClock:
    def monotonic(self):
        return time.monotonic()

    def wall(self):
        return time.time()

    def sleep(self, seconds, stop):
        stop.wait(seconds)


# A burst of kernel events or a one-second poll should not scan the entire
# retained history on every write. A full batch can still make progress sooner.
_EXPIRE_PERIOD_SECONDS = 30
_EXPIRE_DRAIN_SECONDS = 1.0


def _expire_period(config):
    period = _EXPIRE_PERIOD_SECONDS
    if not (config.census.enabled and config.census.mode in ('subscriber', 'mixed')):
        # A scanner with only slow polls doesn't need extra cleanup wakeups.
        sources = (config.tracked, config.census, config.docker)
        period = max(period, min(s.interval_seconds for s in sources if s.enabled))
    storage = config.storage
    return min(period, storage.snapshot_retention_seconds, storage.event_retention_seconds,
               storage.sample_retention_seconds)


def _holds_writer_lock(store):
    """True only when a real ProcessesStore still holds its WriterLock."""
    lock = getattr(store, '_lock', None)
    return lock is not None and getattr(lock, 'file', None) is not None


class _CycleMeter:
    """Count missed full intervals of one planned source after this run started."""

    def __init__(self):
        self._last_slot = {}

    def take(self, name, slot, interval):
        previous = self._last_slot.get(name)
        self._last_slot[name] = slot
        if previous is None or interval <= 0:
            return 0
        missed = (slot - previous) // interval - 1
        return missed if missed > 0 else 0


class _ExpirePass:
    """Periodic retention. One bounded pass; leftover rows wait at least 1 s."""

    def __init__(self, store, log, period, diag=None):
        self.store = store
        self.log = log
        self.period = float(period)
        self.lock = threading.Lock()
        self.next_due = None
        self.diag = diag

    def due(self, mono):
        with self.lock:
            return self.next_due is None or mono + 1e-9 >= self.next_due

    def run(self, clock):
        pause = _EXPIRE_DRAIN_SECONDS
        try:
            removed = self.store.expire(int(clock.wall()), BATCH_LIMIT)
            if removed < BATCH_LIMIT:
                pause = self.period
        except Exception:
            self.log.line('watch-dog-processes: history cleanup failed')
            if self.diag is not None:
                self.diag.write_error()
        finally:
            with self.lock:
                self.next_due = clock.monotonic() + pause


class _RunStore:
    """Let external polls time out, but drain publications already queued for SQLite."""

    def __init__(self, store):
        self._store = store
        self._condition = threading.Condition()
        self._pending = 0
        self._closed = False
        self.diagnostics = None

    def __getattr__(self, name):
        if not name.startswith('publish_'):
            return getattr(self._store, name)

        def publish(*args, **kwargs):
            with self._condition:
                if self._closed:
                    # An external poll returned after its shutdown grace period.
                    return False
                self._pending += 1
            try:
                # False means the slot was already filled: a check outcome, not a write error.
                return getattr(self._store, name)(*args, **kwargs)
            except Exception:
                if self.diagnostics is not None:
                    self.diagnostics.write_error()
                raise
            finally:
                with self._condition:
                    self._pending -= 1
                    if not self._pending:
                        self._condition.notify_all()

        return publish

    def drain(self):
        with self._condition:
            self._closed = True
            self._condition.wait_for(lambda: not self._pending)


class _RunSession:
    """Stop, join and drain all publications before closing diagnostics."""

    def __init__(self, store, stop, diagnostics):
        self.store = store
        self.stop = stop
        self.store.diagnostics = diagnostics
        self.pump = None
        self.presence_thread = None
        self.jobs = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if not self.stop.is_set():
                self.stop.set()
            for name, job in self.jobs.items():
                # Only the cleanup job has no external calls.
                job.join(None if name == 'expire' else 2)
            if self.presence_thread is not None:
                self.presence_thread.join(2)
            self.store.drain()
            if self.pump is not None:
                self.pump.close()
        except BaseException:
            if exc_type is None:
                raise
        finally:
            self.store.diagnostics = None
        return False


def run_processes(config, stop, *, host, services, docker, clock, store, log=None, inline=False,
                  reconcile_request=None, presence=None, cgroup_io=None):
    log = log or ObserverLog(None)
    store = _RunStore(store)
    log.line(
        f'watch-dog-processes: start project={config.project_id} host={config.host_id} '
        f'database={config.storage.path} census={config.census.mode}')
    reconcile_request = reconcile_request or threading.Event()
    subscribed = config.census.enabled and config.census.mode in ('subscriber', 'mixed')
    book = PresenceBook() if subscribed else None
    database = config.storage.path if _holds_writer_lock(store) else None
    with (WriterDiagnostics(database, 'processes') as diagnostics,
          _RunSession(store, stop, diagnostics) as session):
        pump = None
        if subscribed:
            pump = _PresencePump(
                config, host, store, book, presence if presence is not None else _default_source(),
                reconcile_request, log)
            session.pump = pump
            if not inline:
                session.presence_thread = threading.Thread(
                    target=pump.run, args=(clock, stop), name='watch-dog-presence', daemon=True)
                session.presence_thread.start()
        session.jobs = {name: _Job() for name in ('tracked', 'census', 'docker', 'expire')}
        _run_schedules(config, stop, host, services, docker, clock, store, log, inline,
                       reconcile_request, book, pump, session.jobs, cgroup_io, diagnostics)


def _run_schedules(config, stop, host, services, docker, clock, store, log, inline,
                   reconcile_request, book, pump, jobs, cgroup_io, diagnostics=None):
    expire = _ExpirePass(store, log, _expire_period(config), diagnostics)
    meter = _CycleMeter()
    next_due = {}
    now = clock.monotonic()
    if config.tracked.enabled:
        next_due['tracked'] = now
    if config.census.enabled and config.census.mode == 'scanner':
        next_due['census'] = now
    if config.docker.enabled:
        next_due['docker'] = now
    while not stop.is_set():
        mono = clock.monotonic()
        wall = clock.wall()
        if pump is not None and inline:
            pump.turn(clock, stop)
        if (config.census.enabled and config.census.mode == 'scanner' and reconcile_request.is_set()
                and not jobs['census'].busy()):
            pending = slot_to_sample(wall, config.census.interval_seconds, store.last_slot('census'))
            reconcile_request.clear()
            if pending is not None:
                next_due['census'] = mono
        for name in ('tracked', 'census', 'docker'):
            if name not in next_due or mono + 1e-9 < next_due[name]:
                continue
            if not inline and jobs[name].busy():
                continue
            spec = _spec(config, name)
            next_due[name] = mono + spec.interval_seconds
            last_slot = store.last_slot(name)
            slot = slot_to_sample(wall, spec.interval_seconds, last_slot)
            if slot is None:
                # Restarting in a filled slot or waking just before a wall-clock
                # boundary must not postpone the next sample by a full period.
                remaining = last_slot + spec.interval_seconds - wall
                next_due[name] = mono + min(spec.interval_seconds, max(.01, remaining))
                continue
            skipped = meter.take(name, slot, spec.interval_seconds)
            work = _work(name, config, host, services, docker, store, slot, wall, spec, log, book,
                         cgroup_io)
            timed = _timed_cycle(clock, diagnostics, work, skipped)
            if inline:
                timed()
            else:
                jobs[name].start(timed)
        # Check for completion before reading the deadline set by that job.
        if not stop.is_set() and not jobs['expire'].busy() and expire.due(mono):
            if inline:
                expire.run(clock)
            else:
                jobs['expire'].start(lambda: expire.run(clock))
        if diagnostics is not None:
            diagnostics.heartbeat()
        if not next_due and pump is None:
            break
        delay = min(next_due.values()) - clock.monotonic() if next_due else 0.05
        clock.sleep(0.05 if delay > 0.05 else max(delay, 0.01), stop)


def _spec(config, name):
    if name == 'tracked':
        return config.tracked
    if name == 'census':
        return config.census
    return config.docker


def _work(name, config, host, services, docker, store, slot, wall, spec, log, book, cgroup_io=None):
    if name == 'tracked':
        return lambda: _tracked(config, host, services, store, slot, wall, spec, log, book, cgroup_io)
    if name == 'census':
        return lambda: _census(config, host, store, slot, wall, spec, log)
    return lambda: _docker(docker, store, slot, wall, spec, log)


def _timed_cycle(clock, diag, work, skipped):
    def run():
        started = clock.monotonic()
        try:
            work()
        finally:
            if diag is not None:
                diag.cycle(max(0.0, clock.monotonic() - started), skipped=skipped)
    return run


def _tracked(config, host, services, store, slot, wall, spec, log, book, cgroup_io=None):
    if book is None:
        listed, report = _host_and_services(config, host, services, spec.timeout_seconds, log)
        published = listed.processes
        host_enumeration = True
    else:
        listed, report, published = _tracked_from_presence(
            config, host, services, book, spec.timeout_seconds, log)
        host_enumeration = False
    groups, closed = plan_tracked(
        config.rules, listed.processes, report.starts_us,
        platform=config.platform, host_id=config.host_id, process_state=listed.state,
        service_state=report.state, cgroup_complete=listed.cgroup_complete,
        track_engine=config.docker.enabled)
    poll_state = _combined(listed.state, report.state, config)
    readings = ()
    if config.cgroup_io.enabled:
        from .cgroup_io import collect_cgroup_io, default_source
        try:
            readings = collect_cgroup_io(
                groups, listed.processes, host_id=config.host_id, platform=config.platform,
                enabled=True, control_groups=getattr(report, 'control_groups', None),
                source=cgroup_io if cgroup_io is not None else default_source(),
                cgroup_complete=listed.cgroup_complete, service_state=report.state)
        except Exception:
            from .cgroup_io import CgroupIoReading, systemd_unit_of
            readings = tuple(
                CgroupIoReading(draft.identity_key, draft.kind, 'source_error', 'source_error')
                for draft in groups if systemd_unit_of(draft))
            log.line('watch-dog-processes: cgroup io.stat read failed')
    try:
        store.publish_tracked(
            slot, int(wall), listed.state, poll_state, published, groups, closed,
            tuple(rule.id for rule in config.enabled_rules()), config.docker.enabled,
            spec.interval_seconds, listed.detail or report.detail,
            host_enumeration=host_enumeration, cgroup_io=readings)
    except Exception:
        log.line('watch-dog-processes: tracked sample was not stored')


def _census(config, host, store, slot, wall, spec, log):
    try:
        listed = host.list_processes(spec.timeout_seconds)
    except Exception:
        listed = ProcessList('unavailable', (), False, 'source_error')
        log.line('watch-dog-processes: census process list failed')
    try:
        store.publish_census(slot, int(wall), listed.state, listed.processes, listed.detail)
    except Exception:
        log.line('watch-dog-processes: census sample was not stored')


def _docker(docker, store, slot, wall, spec, log):
    try:
        poll = docker.collect(spec.timeout_seconds, spec.max_inflight)
    except Exception:
        poll = DockerPoll('unavailable', (), 'source_error', False)
        log.line('watch-dog-processes: docker poll failed')
    try:
        store.publish_docker(slot, int(wall), poll, spec.interval_seconds)
    except Exception:
        log.line('watch-dog-processes: docker sample was not stored')


def _tracked_from_presence(config, host, services, book, timeout, log):
    """Counters come from the instances the presence set already named. No full walk.

    The third value is only the instances whose counters were read. Publishing the
    whole presence set would record a host enumeration and could revive an exit.
    """
    snap = book.snapshot()
    report = _service_report(config, services, timeout, log)
    listed = snap
    sampled_facts = ()
    if snap.processes and hasattr(host, 'sample_processes'):
        groups, _closed = plan_tracked(
            config.rules, snap.processes, report.starts_us,
            platform=config.platform, host_id=config.host_id, process_state=snap.state,
            service_state=report.state, cgroup_complete=snap.cgroup_complete,
            track_engine=config.docker.enabled)
        keys = {key for group in groups for key in group.member_keys}
        # A service may enter its cgroup after fork/exec. MainPID is only
        # a sampling hint: sample_processes checks birth time and reads the
        # current unit, then _tracked replans membership from those facts.
        main_pids = set(report.main_pids.values())
        hint = main_pids.union(_unattributed_descendants(snap.processes, main_pids))
        wanted = tuple(
            fact for fact in snap.processes
            if fact.pid in hint or process_identity(config.host_id, fact) in keys)
        if wanted:
            try:
                sampled = host.sample_processes(wanted, timeout)
            except Exception:
                sampled = ProcessList('partial', (), False, 'source_error')
                log.line('watch-dog-processes: tracked sample failed')
            sampled_facts = tuple(sampled.processes)
            by_key = {process_identity(config.host_id, fact): fact for fact in sampled_facts}
            merged = tuple(
                by_key.get(process_identity(config.host_id, fact), fact) for fact in snap.processes)
            state = snap.state
            if sampled.state != 'ok' and state == 'ok':
                state = 'partial'
            listed = ProcessList(
                state, merged, snap.cgroup_complete and sampled.cgroup_complete,
                snap.detail or sampled.detail)
    if report.main_pids:
        # Never attach the previous generation to an unconfirmed MainPID.
        # Only merged facts matched by both PID and birth time can confirm it.
        confirmed = {(fact.unit, fact.pid, fact.started_us) for fact in sampled_facts}
        missing = set(report.main_pids)
        for fact in listed.processes:
            if (report.main_pids.get(fact.unit) == fact.pid
                    and (fact.unit, fact.pid, fact.started_us) in confirmed):
                missing.discard(fact.unit)
        if missing:
            merged = tuple(
                replace(fact, unit=None) if fact.unit in missing else fact
                for fact in listed.processes)
            state = 'partial' if listed.state == 'ok' else listed.state
            listed = ProcessList(state, merged, False, listed.detail or 'main_pid_unconfirmed')
    return listed, report, sampled_facts


def _unattributed_descendants(processes, root_pids):
    """Children of MainPID that still have no unit. One parent index, no /proc walk."""
    if not root_pids:
        return
    by_pid = {}
    children = {}
    for fact in processes:
        by_pid[fact.pid] = fact
        if fact.ppid is not None:
            children.setdefault(fact.ppid, []).append(fact)
    seen = set(root_pids)
    stack = list(root_pids)
    while stack:
        pid = stack.pop()
        parent = by_pid.get(pid)
        if parent is None:
            continue
        for child in children.get(pid, ()):
            if child.pid in seen:
                continue
            if child.started_us < parent.started_us:
                continue
            seen.add(child.pid)
            stack.append(child.pid)
            if child.unit is None:
                yield child.pid


def _host_and_services(config, host, services, timeout, log):
    try:
        listed = host.list_processes(timeout)
    except Exception:
        listed = ProcessList('unavailable', (), False, 'source_error')
        log.line('watch-dog-processes: tracked process list failed')
    report = _service_report(config, services, timeout, log)
    return listed, report


def _service_report(config, services, timeout, log):
    units = [rule.systemd_unit for rule in config.enabled_rules() if rule.systemd_unit]
    if config.docker.enabled and config.platform == 'linux':
        units.append('docker.service')
    units = tuple(dict.fromkeys(units))
    if config.platform == 'linux' and units:
        try:
            return services.lookup(units, timeout)
        except Exception:
            log.line('watch-dog-processes: service lookup failed')
            return ServiceReport('unavailable', {}, 'service_lookup_failed')
    return ServiceReport('ok', {}, None)


class _PresencePump:
    """One owner for the event stream and the full walks a subscription allows."""

    def __init__(self, config, host, store, book, source, reconcile_request, log):
        self.config = config
        self.host = host
        self.store = store
        self.book = book
        self.source = source
        self.reconcile_request = reconcile_request
        self.log = log
        self.spec = config.census
        self.ready = False
        self.attempts = 0
        self.next_retry = 0
        self.started_scan = False
        self.mixed_due = None
        self.last_heartbeat = 0
        self._gap_open = None
        self._baselined = False
        self._baseline_ready = False
        self._restart_last = None
        self._deferred = None
        self._storage_failed_at = None
        self._write_blocked = False
        self._seed_baseline()

    def _seed_baseline(self):
        reader = getattr(self.store, 'live_processes', None)
        if reader is None:
            return
        facts = tuple(reader())
        marker = getattr(self.store, 'last_observed', None)
        if marker is not None:
            self._restart_last = marker('presence')
        if facts:
            self.book.replace(ReconcileResult(facts, (), False, 'starting'))

    def run(self, clock, stop):
        while not stop.is_set():
            self.turn(clock, stop)
            stop.wait(0.05)

    def turn(self, clock, stop):
        if stop.is_set():
            return
        now = int(clock.wall())
        if not self._flush(now):
            return
        if not self.ready:
            if self.attempts and clock.monotonic() < self.next_retry:
                self._maybe_mixed(clock)
                return
            self.attempts += 1
            try:
                ok = bool(self.source.start())
            except Exception:
                ok = False
                self.log.line('watch-dog-processes: event source failed to start')
            if not self.started_scan:
                walk_ok = self._sync(clock)
                if self._write_blocked:
                    return
                self.started_scan = True
            elif ok:
                walk_ok = self._sync(clock)
                if self._write_blocked:
                    return
            else:
                walk_ok = False
            if ok:
                self.ready = True
                self.attempts = 0
                if walk_ok:
                    # _sync published the walk's observation time before returning.
                    self._close_gap(self.last_heartbeat)
            else:
                detail = getattr(self.source, 'detail', None) or 'event_source_unavailable'
                self.next_retry = clock.monotonic() + min(30, 2 ** min(self.attempts, 4))
                self._open_gap(now, detail)
            return
        try:
            events = tuple(self.source.poll())
        except Exception:
            events = (KernelEvent('lost', at=now),)
            self.log.line('watch-dog-processes: event source failed')
        if any(event.kind == 'lost' for event in events):
            self.ready = False
            self._open_gap(now, 'event_loss')
            return
        if events:
            result = reconcile(self.book.snapshot().processes, None, events, now)
            if not self._commit(result, now, heartbeat=False):
                return
            if result.detail == 'ambiguous_event':
                self._open_gap(now, 'ambiguous_event')
                self.reconcile_request.set()
        if self.reconcile_request.is_set():
            self.reconcile_request.clear()
            self._sync(clock)
            if self.reconcile_request.is_set():
                self.reconcile_request.clear()
                self._sync(clock)
        else:
            self._maybe_mixed(clock)
        if self._deferred is not None or self._write_blocked:
            return
        if now - self.last_heartbeat >= self.spec.interval_seconds:
            snap = self.book.snapshot()
            self._publish(now, (), snap.state, snap.detail, heartbeat=True)

    def close(self):
        closer = getattr(self.source, 'close', None)
        if closer is not None:
            closer()

    def _maybe_mixed(self, clock):
        if self.spec.mode != 'mixed':
            return
        if self.mixed_due is None:
            self.mixed_due = clock.monotonic() + self.spec.interval_seconds
        if clock.monotonic() + 1e-9 < self.mixed_due:
            return
        self.mixed_due = clock.monotonic() + self.spec.interval_seconds
        self._sync(clock)

    def _sync(self, clock):
        """Walk, then fold the queue. Return whether this walk was complete."""
        if not self._baselined:
            if self._restart_last is not None and self._gap_open is None:
                if not self._open_gap(self._restart_last, 'restart'):
                    return False
            self._baselined = True
        try:
            listed = self.host.list_processes(self.spec.timeout_seconds)
        except Exception:
            listed = ProcessList('unavailable', (), False, 'source_error')
            self.log.line('watch-dog-processes: presence walk failed')
        try:
            queued = tuple(self.source.poll())
        except Exception:
            queued = (KernelEvent('lost', at=int(clock.wall())),)
        now = int(clock.wall())
        if any(event.kind == 'lost' for event in queued):
            self.ready = False
            if not self._open_gap(now, 'event_loss'):
                return False
            queued = tuple(event for event in queued if event.kind != 'lost')
            if listed.state == 'ok':
                listed = ProcessList('partial', listed.processes, False, 'event_loss')
        previous = self.book.snapshot().processes
        result = reconcile(previous, listed, queued, now)
        walk_ok = result.complete and self.ready
        if not self._commit(result, now, heartbeat=True):
            return False
        if result.complete:
            self._baseline_ready = True
        elif not self._baseline_ready:
            self.reconcile_request.set()
        if walk_ok:
            self._close_gap(now)
        return result.complete

    def _commit(self, result, now, *, heartbeat):
        if self._gap_open is not None:
            result = ReconcileResult(result.facts, result.changes, False, self._gap_open[1])
        state = 'ok' if result.complete else ('unavailable' if not result.facts else 'partial')
        return self._confirm(
            now, result.changes, state, result.detail, heartbeat or bool(result.changes),
            None, result, self._gap_open)

    def _confirm(self, now, changes, state, detail, heartbeat, gap, book, gap_open):
        """Move the in-memory set only after SQLite accepts the same sample."""
        if not self._publish(now, changes, state, detail, heartbeat=heartbeat, gap=gap):
            self._deferred = (changes, state, detail, heartbeat, gap, book, gap_open)
            return False
        self._deferred = None
        self.book.replace(book)
        self._gap_open = gap_open
        return True

    def _flush(self, now):
        if self._deferred is None:
            return True
        changes, state, detail, heartbeat, gap, book, gap_open = self._deferred
        return self._confirm(now, changes, state, detail, heartbeat, gap, book, gap_open)

    def _publish(self, now, changes, state, detail, *, heartbeat, gap=None):
        outage = None
        if self._storage_failed_at is not None:
            outage = (self._storage_failed_at, now)
        if not changes and not heartbeat and gap is None and state == 'ok' and outage is None:
            return True
        try:
            accepted = self.store.publish_presence(
                now, changes, state=state, detail=detail, gap=gap, heartbeat=heartbeat, outage=outage)
            if accepted is False:
                return False
            self.last_heartbeat = now
            self._storage_failed_at = None
            self._write_blocked = False
            return True
        except Exception:
            if self._storage_failed_at is None:
                self._storage_failed_at = now
            self._write_blocked = True
            self.log.line('watch-dog-processes: presence sample was not stored')
            return False

    def _open_gap(self, now, reason):
        if self._gap_open is not None:
            return True
        snap = self.book.snapshot()
        book = ReconcileResult(snap.processes, (), False, reason)
        return self._confirm(now, (), 'partial', reason, True, (now, None, reason), book, (now, reason))

    def _close_gap(self, now):
        if self._gap_open is None:
            return True
        gap = (self._gap_open[0], now, self._gap_open[1])
        snap = self.book.snapshot()
        book = ReconcileResult(snap.processes, (), True, None)
        return self._confirm(now, (), 'ok', None, True, gap, book, None)


def _default_source():
    if sys.platform == 'win32':
        from .windows_events import WindowsEventSource
        return WindowsEventSource()
    from .linux_events import LinuxEventSource
    return LinuxEventSource()


def _combined(process_state, service_state, config):
    needs_services = config.platform == 'linux' and any(
        rule.systemd_unit for rule in config.enabled_rules())
    if config.docker.enabled and config.platform == 'linux':
        needs_services = True
    if process_state == 'unavailable':
        return 'unavailable'
    if process_state == 'partial' or (needs_services and service_state != 'ok'):
        return 'partial'
    return 'ok'


class _Job:
    def __init__(self):
        self._thread = None

    def busy(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self, target):
        if self.busy():
            return False
        thread = threading.Thread(target=target, name='watch-dog-processes', daemon=True)
        thread.start()
        self._thread = thread
        return True

    def join(self, timeout):
        if self._thread is not None:
            self._thread.join(timeout)
