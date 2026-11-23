"""Three schedules. A slow Docker or service poll does not run on the host thread."""
import threading
import time

from ..log import ObserverLog
from .docker import DockerPoll
from .sources import ProcessList, ServiceReport, plan_tracked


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


def run_processes(config, stop, *, host, services, docker, clock, store, log=None, inline=False):
    log = log or ObserverLog(None)
    log.line(
        f'watch-dog-processes: start project={config.project_id} host={config.host_id} '
        f'database={config.storage.path}')
    jobs = {name: _Job() for name in ('tracked', 'census', 'docker')}
    next_due = {}
    now = clock.monotonic()
    if config.tracked.enabled:
        next_due['tracked'] = now
    if config.census.enabled:
        next_due['census'] = now
    if config.docker.enabled:
        next_due['docker'] = now
    while not stop.is_set():
        mono = clock.monotonic()
        wall = clock.wall()
        for name in ('tracked', 'census', 'docker'):
            if name not in next_due or mono + 1e-9 < next_due[name]:
                continue
            if not inline and jobs[name].busy():
                continue
            spec = _spec(config, name)
            next_due[name] = mono + spec.interval_seconds
            slot = slot_to_sample(wall, spec.interval_seconds, store.last_slot(name))
            if slot is None:
                continue
            work = _work(name, config, host, services, docker, store, slot, wall, spec, log)
            if inline:
                work()
            else:
                jobs[name].start(work)
        if not next_due:
            break
        delay = min(next_due.values()) - clock.monotonic()
        clock.sleep(0.05 if delay > 0.05 else max(delay, 0.01), stop)
        if inline and all(clock.monotonic() >= due for due in next_due.values()):
            # The injected clock advances inside sleep. Inline tests stop themselves.
            pass
    for job in jobs.values():
        job.join(2)


def _spec(config, name):
    if name == 'tracked':
        return config.tracked
    if name == 'census':
        return config.census
    return config.docker


def _work(name, config, host, services, docker, store, slot, wall, spec, log):
    if name == 'tracked':
        return lambda: _tracked(config, host, services, store, slot, wall, spec, log)
    if name == 'census':
        return lambda: _census(config, host, store, slot, wall, spec, log)
    return lambda: _docker(docker, store, slot, wall, spec, log)


def _tracked(config, host, services, store, slot, wall, spec, log):
    listed, report = _host_and_services(config, host, services, spec.timeout_seconds, log)
    groups, closed = plan_tracked(
        config.rules, listed.processes, report.starts_us,
        platform=config.platform, host_id=config.host_id, process_state=listed.state,
        service_state=report.state, cgroup_complete=listed.cgroup_complete,
        track_engine=config.docker.enabled)
    poll_state = _combined(listed.state, report.state, config)
    try:
        store.publish_tracked(
            slot, int(wall), listed.state, poll_state, listed.processes, groups, closed,
            tuple(rule.id for rule in config.enabled_rules()), config.docker.enabled,
            spec.interval_seconds, listed.detail or report.detail)
        store.expire(int(wall))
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
        store.expire(int(wall))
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
        store.expire(int(wall))
    except Exception:
        log.line('watch-dog-processes: docker sample was not stored')


def _host_and_services(config, host, services, timeout, log):
    try:
        listed = host.list_processes(timeout)
    except Exception:
        listed = ProcessList('unavailable', (), False, 'source_error')
        log.line('watch-dog-processes: tracked process list failed')
    units = [rule.systemd_unit for rule in config.enabled_rules() if rule.systemd_unit]
    if config.docker.enabled and config.platform == 'linux':
        units.append('docker.service')
    units = tuple(dict.fromkeys(units))
    if config.platform == 'linux' and units:
        try:
            report = services.lookup(units, timeout)
        except Exception:
            report = ServiceReport('unavailable', {}, 'service_lookup_failed')
            log.line('watch-dog-processes: service lookup failed')
    else:
        report = ServiceReport('ok', {}, None)
    return listed, report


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
        self._thread = threading.Thread(target=target, name='watch-dog-processes', daemon=True)
        self._thread.start()
        return True

    def join(self, timeout):
        if self._thread is not None:
            self._thread.join(timeout)
