"""Process facts, grouping, and counter deltas.

Threads belong to the process metric. They do not become instances.
Network bytes of a host process stay unavailable: this package has no
attribution source that is both per-process and reliable.
Group memory is the sum of the resident set of confirmed members.
Shared pages are counted once per member. It is not proportional set size.
"""
from dataclasses import dataclass, field, replace
import os
import sys
import time

from .config import ProcessesConfigError


ENGINE_RULE = 'docker-engine'
_WINDOWS_ENGINE_NAMES = frozenset({'dockerd.exe', 'com.docker.service'})
# psutil's create_time() is a float. At current Unix times that float and an
# integer FILETIME conversion disagree by about a microsecond.
START_TOLERANCE_US = 20


def same_start(left, right):
    """True when two start times are one instance, including clock rounding."""
    return (
        isinstance(left, int) and isinstance(right, int) and not isinstance(left, bool)
        and not isinstance(right, bool) and abs(left - right) <= START_TOLERANCE_US)


@dataclass(frozen=True)
class ProcessFact:
    pid: int
    started_us: int
    name: str
    executable: str | None = None
    ppid: int | None = None
    threads: int | None = None
    cpu_seconds: float | None = None
    memory_bytes: int | None = None
    read_bytes: int | None = None
    write_bytes: int | None = None
    disk_confirmed: bool = False
    cgroup: str | None = None
    unit: str | None = None


@dataclass(frozen=True)
class ProcessList:
    state: str
    processes: tuple
    cgroup_complete: bool = True
    detail: str | None = None


@dataclass(frozen=True)
class ServiceReport:
    state: str
    starts_us: dict
    detail: str | None = None
    main_pids: dict = field(default_factory=dict)
    control_groups: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GroupDraft:
    rule_id: str
    identity_key: str
    name: str
    started_us: int | None
    root_pid: int | None
    member_keys: tuple
    complete: bool
    kind: str = 'group'


@dataclass(frozen=True)
class CounterSnapshot:
    cpu_seconds: float | None = None
    cpu_at: int | None = None
    read_bytes: int | None = None
    write_bytes: int | None = None
    rx_bytes: int | None = None
    tx_bytes: int | None = None
    read_at: int | None = None
    write_at: int | None = None
    rx_at: int | None = None
    tx_at: int | None = None


@dataclass(frozen=True)
class SampleDraft:
    cpu_percent: float | None
    cpu_state: str
    memory_bytes: int | None
    memory_state: str
    read_bytes: int | None
    read_state: str
    write_bytes: int | None
    write_state: str
    rx_bytes: int | None
    rx_state: str
    tx_bytes: int | None
    tx_state: str
    coverage: str
    counters: CounterSnapshot
    cpu_from: int | None = None
    cpu_to: int | None = None
    disk_from: int | None = None
    disk_to: int | None = None
    net_from: int | None = None
    net_to: int | None = None
    read_from: int | None = None
    read_to: int | None = None
    write_from: int | None = None
    write_to: int | None = None
    rx_from: int | None = None
    rx_to: int | None = None
    tx_from: int | None = None
    tx_to: int | None = None


def process_identity(host_id, fact):
    return f'process:{host_id}:{fact.pid}:{fact.started_us}'


def plan_tracked(rules, processes, services, *, platform, host_id, process_state,
                 service_state, cgroup_complete, track_engine):
    """Return group drafts and the rule ids whose absence this poll can confirm."""
    groups = []
    closed = []
    starts = services or {}
    for rule in rules:
        if not rule.enabled:
            continue
        if platform == 'linux' and rule.systemd_unit:
            found, authoritative = _linux_rule(
                rule, processes, starts, host_id, process_state, service_state, cgroup_complete)
            # A unit confirmed in this lookup may close its previous generation
            # even when a later unit failed. Presence in starts is confirmation
            # only for a partial lookup. unavailable, a leftover start, an unseen
            # unit, a partial process list, or an incomplete cgroup scan is not
            # absence and must not close or refresh that generation.
            can_close = (
                process_state == 'ok' and cgroup_complete
                and _linux_unit_confirmed(rule.systemd_unit, starts, service_state))
        elif platform == 'win32' and rule.executable:
            found, authoritative = _windows_rule(rule, processes, host_id, process_state)
            can_close = authoritative
        else:
            continue
        groups.extend(found)
        if can_close:
            closed.append(rule.id)
    if track_engine:
        found, engine_closed = _engine(
            processes, starts, platform=platform, host_id=host_id,
            process_state=process_state, service_state=service_state,
            cgroup_complete=cgroup_complete)
        groups.extend(found)
        closed.extend(engine_closed)
    return tuple(groups), tuple(closed)


def fold_members(members, previous_by_key, now, *, complete, require_disk, require_network):
    """Sum confirmed members. A gap or a missing counter stays distinguishable from zero."""
    drafts = []
    counters = {}
    for key, fact in members:
        draft, snapshot = _one_member(
            previous_by_key.get(key), fact, now,
            require_disk=require_disk, require_network=require_network)
        drafts.append(draft)
        counters[key] = snapshot
    if not drafts:
        empty = SampleDraft(None, 'unavailable', None, 'unavailable', None, 'unavailable',
                             None, 'unavailable', None, 'unavailable', None, 'unavailable',
                             'unavailable' if complete else 'partial', CounterSnapshot())
        return empty, counters
    cpu, cpu_state, cpu_from, cpu_to = _combine_measured(
        [(item.cpu_percent, item.cpu_state, item.cpu_from, item.cpu_to) for item in drafts], complete)
    memory, memory_state = _combine([(item.memory_bytes, item.memory_state) for item in drafts], complete)
    read, read_state, read_from, read_to = _combine_measured(
        [(item.read_bytes, item.read_state, item.read_from, item.read_to) for item in drafts], complete)
    write, write_state, write_from, write_to = _combine_measured(
        [(item.write_bytes, item.write_state, item.write_from, item.write_to) for item in drafts], complete)
    disk_from, disk_to = _shared_window((read_from, read_to), (write_from, write_to), read_state, write_state)
    rx, rx_state, rx_from, rx_to = _combine_measured(
        [(item.rx_bytes, item.rx_state, item.rx_from, item.rx_to) for item in drafts], complete)
    tx, tx_state, tx_from, tx_to = _combine_measured(
        [(item.tx_bytes, item.tx_state, item.tx_from, item.tx_to) for item in drafts], complete)
    net_from, net_to = _shared_window((rx_from, rx_to), (tx_from, tx_to), rx_state, tx_state)
    coverage = _coverage(
        complete, cpu_state, memory_state, read_state, write_state, rx_state, tx_state,
        require_disk=require_disk or any(item.read_state != 'unavailable' or item.write_state != 'unavailable' for item in drafts),
        require_network=require_network)
    return SampleDraft(
        cpu, cpu_state, memory, memory_state, read, read_state, write, write_state,
        rx, rx_state, tx, tx_state, coverage, CounterSnapshot(),
        cpu_from, cpu_to, disk_from, disk_to, net_from, net_to,
        read_from, read_to, write_from, write_to, rx_from, rx_to, tx_from, tx_to), counters


def _one_member(previous, fact, now, *, require_disk, require_network):
    previous = previous or CounterSnapshot()
    cpu, cpu_state, cpu_seconds, cpu_at = _cpu(previous, fact.cpu_seconds, now)
    memory, memory_state = (fact.memory_bytes, 'ok') if fact.memory_bytes is not None else (None, 'unavailable')
    disk_on = fact.disk_confirmed or require_disk
    read, read_state, read_bytes, read_at, read_from, read_to = _direction(
        previous.read_bytes, previous.read_at, fact.read_bytes, now, disk_on)
    write, write_state, write_bytes, write_at, write_from, write_to = _direction(
        previous.write_bytes, previous.write_at, fact.write_bytes, now, disk_on)
    rx, rx_state, rx_bytes, rx_at, rx_from, rx_to = _direction(
        previous.rx_bytes, previous.rx_at, None, now, require_network)
    tx, tx_state, tx_bytes, tx_at, tx_from, tx_to = _direction(
        previous.tx_bytes, previous.tx_at, None, now, require_network)
    snapshot = CounterSnapshot(
        cpu_seconds, cpu_at, read_bytes, write_bytes, rx_bytes, tx_bytes,
        read_at, write_at, rx_at, tx_at)
    cpu_from, cpu_to = _bounds(cpu_state, previous.cpu_at, now)
    disk_from, disk_to = _shared_window((read_from, read_to), (write_from, write_to), read_state, write_state)
    net_from, net_to = _shared_window((rx_from, rx_to), (tx_from, tx_to), rx_state, tx_state)
    return SampleDraft(
        cpu, cpu_state, memory, memory_state, read, read_state, write, write_state,
        rx, rx_state, tx, tx_state, 'complete', snapshot,
        cpu_from, cpu_to, disk_from, disk_to, net_from, net_to,
        read_from, read_to, write_from, write_to, rx_from, rx_to, tx_from, tx_to), snapshot


def fold_container(previous, observation, now):
    """One container. None fields are unavailable, not zeros. The first counter is a gap."""
    previous = previous or CounterSnapshot()
    cpu, cpu_state, cpu_seconds, cpu_at = _cpu(previous, observation.cpu_seconds, now)
    if observation.memory_bytes is None:
        memory, memory_state = None, 'unavailable'
    else:
        memory, memory_state = observation.memory_bytes, 'ok'
    read, read_state, read_bytes, read_at, read_from, read_to = _direction(
        previous.read_bytes, previous.read_at, observation.read_bytes, now, True)
    write, write_state, write_bytes, write_at, write_from, write_to = _direction(
        previous.write_bytes, previous.write_at, observation.write_bytes, now, True)
    rx, rx_state, rx_bytes, rx_at, rx_from, rx_to = _direction(
        previous.rx_bytes, previous.rx_at, observation.rx_bytes, now, True)
    tx, tx_state, tx_bytes, tx_at, tx_from, tx_to = _direction(
        previous.tx_bytes, previous.tx_at, observation.tx_bytes, now, True)
    coverage = _coverage(
        True, cpu_state, memory_state, read_state, write_state, rx_state, tx_state,
        require_disk=True, require_network=True)
    snapshot = CounterSnapshot(
        cpu_seconds, cpu_at, read_bytes, write_bytes, rx_bytes, tx_bytes,
        read_at, write_at, rx_at, tx_at)
    cpu_from, cpu_to = _bounds(cpu_state, previous.cpu_at, now)
    disk_from, disk_to = _shared_window((read_from, read_to), (write_from, write_to), read_state, write_state)
    net_from, net_to = _shared_window((rx_from, rx_to), (tx_from, tx_to), rx_state, tx_state)
    return SampleDraft(
        cpu, cpu_state, memory, memory_state, read, read_state, write, write_state,
        rx, rx_state, tx, tx_state, coverage, snapshot,
        cpu_from, cpu_to, disk_from, disk_to, net_from, net_to,
        read_from, read_to, write_from, write_to, rx_from, rx_to, tx_from, tx_to)


def _cpu(previous, current, now):
    if current is None:
        return None, 'unavailable', previous.cpu_seconds, previous.cpu_at
    if previous.cpu_seconds is None or previous.cpu_at is None or now <= previous.cpu_at or current < previous.cpu_seconds:
        return None, 'gap', current, now
    elapsed = now - previous.cpu_at
    return (current - previous.cpu_seconds) / elapsed * 100.0, 'ok', current, now


def _direction(old, old_at, new, now, confirmed):
    """One counter. A missing reading keeps the previous baseline and does not move its clock."""
    if not confirmed or new is None:
        return None, 'unavailable', old, old_at, None, None
    if old is None or old_at is None or now <= old_at or new < old:
        return None, 'gap', new, now, None, None
    return new - old, 'ok', new, now, old_at, now


def _bounds(state, start, end):
    if state == 'ok' and isinstance(start, int) and isinstance(end, int) and end > start:
        return start, end
    return None, None


def _shared_window(left, right, left_state, right_state):
    """A shared interval exists only when both directions were measured on that same interval."""
    measured = {'ok', 'partial'}
    if left_state not in measured or right_state not in measured:
        return None, None
    if left != right or any(edge is None for edge in (*left, *right)):
        return None, None
    return left


def _combine_measured(parts, membership_complete):
    if not parts:
        return None, 'unavailable', None, None
    states = [state for _, state, _, _ in parts]
    if all(state == 'unavailable' for state in states):
        return None, 'unavailable', None, None
    if all(state == 'gap' for state in states):
        return None, 'gap', None, None
    measured = [(value, start, end) for value, state, start, end in parts if state == 'ok']
    if not measured:
        if any(state == 'gap' for state in states):
            return None, 'gap', None, None
        return None, 'unavailable', None, None
    windows = {(start, end) for _, start, end in measured}
    if len(windows) != 1 or any(start is None or end is None for start, end in windows):
        return None, 'gap', None, None
    start, end = windows.pop()
    total = sum(value for value, _, _ in measured)
    if all(state == 'ok' for state in states):
        return total, 'ok' if membership_complete else 'partial', start, end
    return total, 'partial', start, end


def _combine(parts, membership_complete):
    if not parts:
        return None, 'unavailable'
    states = [state for _, state in parts]
    if all(state == 'unavailable' for state in states):
        return None, 'unavailable'
    if all(state == 'ok' for state in states):
        total = sum(value for value, _ in parts)
        return total, 'ok' if membership_complete else 'partial'
    if all(state == 'gap' for state in states):
        return None, 'gap'
    ok = [value for value, state in parts if state == 'ok']
    if ok:
        return sum(ok), 'partial'
    if any(state == 'gap' for state in states):
        return None, 'gap'
    return None, 'unavailable'


def _coverage(complete, cpu, memory, read, write, rx, tx, *, require_disk, require_network):
    states = [cpu, memory]
    if require_disk or read != 'unavailable' or write != 'unavailable':
        states.extend((read, write))
    if require_network or rx != 'unavailable' or tx != 'unavailable':
        states.extend((rx, tx))
    if all(state == 'unavailable' for state in states):
        return 'unavailable' if complete else 'partial'
    if not complete or any(state == 'partial' for state in states):
        return 'partial'
    return 'complete'


def _linux_unit_confirmed(unit, starts, service_state):
    """True only when this lookup actually confirmed the unit.

    A successful lookup confirms every requested unit, including a stopped one.
    A partial lookup confirms only units present in starts. unavailable, or a
    leftover start kept after a failed lookup, confirms nothing.
    """
    if service_state == 'ok':
        return True
    return service_state == 'partial' and unit in (starts or {})


def _linux_rule(rule, processes, starts, host_id, process_state, service_state, cgroup_complete):
    authoritative = process_state == 'ok' and service_state == 'ok' and cgroup_complete
    if not _linux_unit_confirmed(rule.systemd_unit, starts, service_state):
        return [], False
    start = starts.get(rule.systemd_unit)
    if start is None:
        return [], authoritative
    token, started = _generation(start)
    members = [item for item in processes if item.unit == rule.systemd_unit]
    root = min((item.pid for item in members), default=None)
    draft = GroupDraft(
        rule.id,
        f'group:{host_id}:{rule.id}:systemd:{rule.systemd_unit}:{token}',
        rule.systemd_unit,
        started,
        root,
        tuple(process_identity(host_id, item) for item in members),
        authoritative,
    )
    return [draft], authoritative


def _generation(start):
    """A planner token is the generation. A lookup pair is (InvocationID, start microseconds)."""
    if isinstance(start, tuple):
        token, started = start
        return token, started if isinstance(started, int) else None
    return start, start if isinstance(start, int) else None


def _windows_rule(rule, processes, host_id, process_state):
    wanted = os.path.normcase(rule.executable)
    by_pid = {item.pid: item for item in processes}
    matching = [item for item in processes if item.executable and os.path.normcase(item.executable) == wanted]
    unconfirmed = [item for item in matching if _ancestor_unknown(item, by_pid, wanted)]
    roots = [item for item in matching if item not in unconfirmed and not _has_matching_ancestor(item, by_pid, wanted)]
    complete = process_state == 'ok' and not unconfirmed
    groups = []
    for root in roots:
        members = _descendants(root, processes)
        groups.append(GroupDraft(
            rule.id,
            f'group:{host_id}:{rule.id}:root:{root.pid}:{root.started_us}',
            root.name or rule.id,
            root.started_us,
            root.pid,
            tuple(process_identity(host_id, item) for item in members),
            complete,
        ))
    return groups, complete


def _parent_is_older(child, parent):
    """A parent that started after the child is a reused PID, not this child's parent."""
    return parent.started_us <= child.started_us


def _ancestor_unknown(process, by_pid, wanted):
    """A matching process whose parent chain neither ends nor reaches another match."""
    if process.ppid is None:
        return True
    seen = set()
    child = process
    pid = process.ppid
    while pid is not None and pid not in seen:
        seen.add(pid)
        parent = by_pid.get(pid)
        if parent is None:
            return False
        if not _parent_is_older(child, parent):
            return True
        if parent.executable and os.path.normcase(parent.executable) == wanted:
            return False
        if parent.ppid is None:
            return True
        child = parent
        pid = parent.ppid
    return False


def _has_matching_ancestor(process, by_pid, wanted):
    seen = set()
    child = process
    pid = process.ppid
    while pid is not None and pid not in seen:
        seen.add(pid)
        parent = by_pid.get(pid)
        if parent is None:
            return False
        if not _parent_is_older(child, parent):
            return False
        if parent.executable and os.path.normcase(parent.executable) == wanted:
            return True
        child = parent
        pid = parent.ppid
    return False


def _descendants(root, processes):
    members = []
    seen = set()
    stack = [root]
    by_parent = {}
    for item in processes:
        if item.ppid is not None:
            by_parent.setdefault(item.ppid, []).append(item)
    while stack:
        current = stack.pop()
        if current.pid in seen:
            continue
        seen.add(current.pid)
        members.append(current)
        for child in by_parent.get(current.pid, ()):
            if _parent_is_older(child, current):
                stack.append(child)
    members.sort(key=lambda item: (item.pid, item.started_us))
    return members


def _engine(processes, starts, *, platform, host_id, process_state, service_state, cgroup_complete):
    if process_state == 'unavailable':
        return [], []
    if platform == 'linux':
        return _linux_engine(
            processes, starts, host_id, process_state, service_state, cgroup_complete)
    if platform == 'win32':
        return _windows_engine(processes, host_id, process_state)
    return [], []


def _linux_engine(processes, starts, host_id, process_state, service_state, cgroup_complete):
    service_known = service_state == 'ok'
    start = starts.get('docker.service') if service_known else None
    if service_known and start is not None and cgroup_complete and process_state == 'ok':
        token, started = _generation(start)
        members = [item for item in processes if item.unit == 'docker.service']
        root = min((item.pid for item in members), default=None)
        draft = GroupDraft(
            ENGINE_RULE,
            f'group:{host_id}:{ENGINE_RULE}:systemd:docker.service:{token}',
            'docker.service',
            started,
            root,
            tuple(process_identity(host_id, item) for item in members),
            True,
            'engine',
        )
        return [draft], [ENGINE_RULE]
    named = [item for item in processes if item.name == 'dockerd']
    if len(named) > 1:
        return [], []
    if len(named) == 1 and process_state == 'ok':
        root = named[0]
        members = _descendants(root, processes)
        draft = GroupDraft(
            ENGINE_RULE,
            f'group:{host_id}:{ENGINE_RULE}:root:{root.pid}:{root.started_us}',
            root.name,
            root.started_us,
            root.pid,
            tuple(process_identity(host_id, item) for item in members),
            True,
            'engine',
        )
        return [draft], [ENGINE_RULE]
    if not named and process_state == 'ok' and service_known and cgroup_complete:
        return [], [ENGINE_RULE]
    return [], []


def _windows_engine(processes, host_id, process_state):
    named = [item for item in processes if item.name.casefold() in _WINDOWS_ENGINE_NAMES]
    if len(named) > 1 or process_state != 'ok':
        return [], []
    if len(named) == 1:
        root = named[0]
        members = _descendants(root, processes)
        draft = GroupDraft(
            ENGINE_RULE,
            f'group:{host_id}:{ENGINE_RULE}:root:{root.pid}:{root.started_us}',
            root.name,
            root.started_us,
            root.pid,
            tuple(process_identity(host_id, item) for item in members),
            True,
            'engine',
        )
        return [draft], [ENGINE_RULE]
    return [], [ENGINE_RULE]


class PsutilHost:
    """List host processes. A timeout or a process without pid and start time is partial, not an absence."""

    def list_processes(self, timeout):
        import psutil
        # process_iter caches Process objects by PID and create_time() stays cached.
        # A reused PID would otherwise keep the previous poll's identity.
        clear = getattr(psutil.process_iter, 'cache_clear', None)
        if clear is not None:
            clear()
        deadline = time.monotonic() + max(timeout, 0.1)
        facts = []
        seen = set()
        partial = False
        linux = sys.platform == 'linux'
        cgroup_complete = True
        try:
            iterator = psutil.process_iter()
        except Exception:
            return ProcessList('unavailable', (), False, 'source_error')
        for proc in iterator:
            if time.monotonic() > deadline:
                return ProcessList('partial', tuple(facts), False, 'timeout')
            fact, hole, cgroup_ok = _one_process(proc, linux)
            if hole:
                partial = True
            if fact is not None:
                key = (fact.pid, fact.started_us)
                if key not in seen:
                    seen.add(key)
                    facts.append(fact)
            if linux and not cgroup_ok:
                cgroup_complete = False
        if linux and partial:
            cgroup_complete = False
        state = 'partial' if partial else 'ok'
        reported = cgroup_complete if linux else True
        return ProcessList(state, tuple(facts), reported, None)

    def sample_processes(self, identities, timeout):
        """Read counters for known instances. A reused PID does not inherit the old one."""
        import psutil
        deadline = time.monotonic() + max(timeout, 0.1)
        facts = []
        partial = False
        linux = sys.platform == 'linux'
        cgroup_complete = True
        for wanted in identities:
            if time.monotonic() > deadline:
                return ProcessList('partial', tuple(facts), False, 'timeout')
            try:
                proc = psutil.Process(wanted.pid)
                started = proc.create_time()
            except (psutil.Error, OSError):
                partial = True
                continue
            if not isinstance(started, (int, float)):
                partial = True
                continue
            rounded = int(round(float(started) * 1_000_000))
            if not same_start(rounded, wanted.started_us):
                partial = True
                continue
            fact, hole, cgroup_ok = _one_process(proc, linux)
            if hole or fact is None:
                partial = True
                continue
            if fact.started_us != wanted.started_us:
                fact = replace(fact, started_us=wanted.started_us)
            facts.append(fact)
            if linux and not cgroup_ok:
                cgroup_complete = False
        state = 'partial' if partial else 'ok'
        return ProcessList(state, tuple(facts), cgroup_complete if linux else True, None)


def _one_process(proc, linux):
    import psutil
    try:
        pid = proc.pid
        started = proc.create_time()
    except (psutil.Error, OSError):
        return None, True, not linux
    name = _call(proc.name, '')
    executable = _call(proc.exe, None)
    ppid = _call(proc.ppid, None)
    threads = _call(proc.num_threads, None)
    cpu = _cpu_seconds(proc)
    memory = _rss(proc)
    read_bytes, write_bytes, disk = _disk(proc, linux)
    cgroup, unit, cgroup_ok = _cgroup(pid) if linux else (None, None, True)
    if not isinstance(started, (int, float)) or started < 0:
        return None, True, cgroup_ok
    fact = ProcessFact(
        int(pid), int(round(float(started) * 1_000_000)), name or '',
        executable, ppid if isinstance(ppid, int) else None,
        threads if isinstance(threads, int) else None,
        cpu, memory, read_bytes, write_bytes, disk, cgroup, unit)
    return fact, False, cgroup_ok


def _call(method, default):
    try:
        return method()
    except Exception:
        return default


def _cpu_seconds(proc):
    try:
        times = proc.cpu_times()
        return float(times.user) + float(times.system)
    except Exception:
        return None


def _rss(proc):
    try:
        return int(proc.memory_info().rss)
    except Exception:
        return None


def _disk(proc, linux):
    if not linux:
        return None, None, False
    try:
        counters = proc.io_counters()
    except Exception:
        return None, None, False
    read = getattr(counters, 'read_bytes', None)
    write = getattr(counters, 'write_bytes', None)
    if not isinstance(read, int) or not isinstance(write, int):
        return None, None, False
    return read, write, True


def _cgroup(pid):
    path = f'/proc/{pid}/cgroup'
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            text = handle.read()
    except OSError:
        return None, None, False
    unit = None
    for line in text.splitlines():
        payload = line.split(':', 2)[-1]
        for part in payload.split('/'):
            if part.endswith('.service'):
                unit = part
    return text.strip() or None, unit, True


def require_psutil(config, importer=None):
    if not (config.tracked.enabled or config.census.enabled or config.docker.enabled):
        return
    importer = importer or __import__
    try:
        importer('psutil')
    except ImportError:
        raise ProcessesConfigError(
            'psutil is required; install the metrics extra: uv sync --locked --extra metrics') from None
