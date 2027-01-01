"""Host presence reconciled from a full walk and a replaceable event stream.

A thread is not a process. A reused PID stays a different instance when its
start time differs by more than clock rounding. An incomplete walk never
confirms that a process is gone.
"""
from dataclasses import dataclass, replace
import threading

from .sources import ProcessFact, same_start


@dataclass(frozen=True)
class KernelEvent:
    kind: str
    pid: int | None = None
    started_us: int | None = None
    tgid: int | None = None
    name: str | None = None
    executable: str | None = None
    ppid: int | None = None
    at: int | None = None
    thread: bool = False
    event_us: int | None = None
    # None means unknown. A confirmed (text, None) clears an inherited unit.
    membership: tuple[str | None, str | None] | None = None


@dataclass(frozen=True)
class PresenceChange:
    action: str
    fact: ProcessFact
    observed_at: int


@dataclass(frozen=True)
class ReconcileResult:
    facts: tuple
    changes: tuple
    complete: bool
    detail: str | None = None
    cgroup_complete: bool | None = None


class PresenceBook:
    """Latest composition published by the presence loop. Readers take a snapshot."""

    def __init__(self):
        self._lock = threading.Lock()
        self.facts = ()
        self.complete = False
        self.cgroup_complete = True
        self.state = 'unavailable'
        self.detail = 'starting'

    def snapshot(self):
        with self._lock:
            from .sources import ProcessList
            return ProcessList(self.state, self.facts, self.complete and self.cgroup_complete, self.detail)

    def replace(self, result):
        with self._lock:
            self.facts = tuple(sorted(result.facts, key=lambda fact: (fact.pid, fact.started_us, fact.name)))
            self.complete = result.complete
            # Events alone cannot repair missing cgroup information from a scan.
            if result.cgroup_complete is not None:
                self.cgroup_complete = result.cgroup_complete
            self.detail = result.detail
            if result.complete:
                self.state = 'ok'
            elif result.detail:
                self.state = 'partial' if self.facts else 'unavailable'
            else:
                self.state = 'partial'


def reconcile(previous, scan, events, observed_at):
    """Fold trusted events into a walk. `scan` is None when only events arrived."""
    events = tuple(events)
    previous_map = _index(previous)
    changes = []
    if any(event.kind == 'lost' for event in events):
        return ReconcileResult(tuple(previous_map.values()), (), False, 'event_loss')
    if scan is None:
        current = dict(previous_map)
        ambiguous = _apply_events(current, previous_map, events, changes, observed_at)
        detail = 'ambiguous_event' if ambiguous else None
        return ReconcileResult(tuple(current.values()), tuple(changes), not ambiguous, detail)
    if scan.state == 'unavailable':
        current = dict(previous_map)
        _apply_events(current, previous_map, events, changes, observed_at)
        return ReconcileResult(tuple(current.values()), tuple(changes), False, scan.detail or 'source_error')
    if scan.state != 'ok':
        current = dict(previous_map)
        _take_scan(current, scan.processes, previous_map)
        _apply_events(current, previous_map, events, changes, observed_at)
        _note_new(current, previous_map, changes, observed_at)
        return ReconcileResult(
            tuple(current.values()), tuple(changes), False, scan.detail or 'incomplete')
    current = {}
    _take_scan(current, scan.processes, previous_map)
    ambiguous = _apply_events(current, previous_map, events, changes, observed_at)
    _note_new(current, previous_map, changes, observed_at)
    _note_missing(current, previous_map, changes, observed_at)
    _note_renames(current, previous_map, changes, observed_at)
    if ambiguous:
        return ReconcileResult(tuple(current.values()), tuple(changes), False, 'ambiguous_event')
    return ReconcileResult(tuple(current.values()), tuple(changes), True, None, scan.cgroup_complete)


def _apply_events(current, previous, events, changes, observed_at):
    ambiguous = False
    for event in events:
        if _is_thread(event) or event.kind == 'lost':
            continue
        if event.kind == 'start':
            _start(current, previous, event, changes, observed_at)
        elif event.kind == 'exec':
            _exec(current, previous, event, changes, observed_at)
        elif event.kind == 'exit':
            ambiguous = _exit(current, previous, event, changes, observed_at) or ambiguous
    return ambiguous


def _start(current, previous, event, changes, observed_at):
    key = _known_key(event, current, previous)
    if key is None:
        return
    if key in current:
        if key not in previous and not _has(changes, 'discovered', key):
            changes.append(PresenceChange('discovered', current[key], _when(event, observed_at)))
        return
    parent = _parent(current, event.ppid, key[1])
    membership = event.membership
    if membership is None:
        membership = (parent.cgroup, parent.unit) if parent else (None, None)
    fact = ProcessFact(
        event.pid, key[1], event.name or (parent.name if parent else ''),
        event.executable or (parent.executable if parent else None),
        event.ppid if _clock_int(event.ppid) else None,
        cgroup=membership[0], unit=membership[1],
    )
    current[key] = fact
    changes.append(PresenceChange('discovered', fact, _when(event, observed_at)))


def _exec(current, previous, event, changes, observed_at):
    key = _known_key(event, current, previous)
    fact = None if key is None else current.get(key)
    if fact is None:
        return
    name = event.name if event.name is not None else fact.name
    executable = event.executable if event.executable is not None else fact.executable
    cgroup, unit = event.membership or (fact.cgroup, fact.unit)
    updated = replace(fact, name=name, executable=executable, cgroup=cgroup, unit=unit)
    if updated == fact:
        return
    current[key] = updated
    changes.append(PresenceChange('updated', updated, _when(event, observed_at)))


def _exit(current, previous, event, changes, observed_at):
    """Close one confirmed instance. An exit without a start time never picks a PID."""
    key = _known_key(event, current, previous)
    if key is None:
        if _clock_int(event.pid) and any(pid == event.pid for pid, _started in current):
            return True
        return False
    if _has(changes, 'absent', key):
        return False
    fact = current.get(key) or previous.get(key)
    if fact is None:
        if _clock_int(event.pid) and any(pid == event.pid for pid, _started in current):
            return True
        return False
    if key not in previous and not _has(changes, 'discovered', key):
        changes.append(PresenceChange('discovered', fact, observed_at))
    current.pop(key, None)
    changes.append(PresenceChange('absent', fact, _when(event, observed_at)))
    return False


def _note_new(current, previous, changes, observed_at):
    for key, fact in current.items():
        if key not in previous and not _has(changes, 'discovered', key):
            changes.append(PresenceChange('discovered', fact, observed_at))


def _note_missing(current, previous, changes, observed_at):
    for key, fact in previous.items():
        if key not in current and not _has(changes, 'absent', key):
            changes.append(PresenceChange('absent', fact, observed_at))


def _note_renames(current, previous, changes, observed_at):
    changed = {_change_key(item) for item in changes}
    for key, fact in current.items():
        old = previous.get(key)
        if old is None or key in changed:
            continue
        if old.name != fact.name or old.executable != fact.executable:
            changes.append(PresenceChange('updated', fact, observed_at))


def _index(facts):
    return {_key(fact): fact for fact in facts}


def _key(fact):
    return (fact.pid, fact.started_us)


def _take_scan(current, facts, previous):
    for fact in facts:
        resolved = _resolve_key(_key(fact), current, previous)
        if resolved[1] != fact.started_us:
            fact = replace(fact, started_us=resolved[1])
        current[_key(fact)] = fact


def _known_key(event, current, previous):
    key = _event_key(event)
    if key is None:
        return None
    return _resolve_key(key, current, previous)


def _resolve_key(key, current, previous):
    """Keep the stored start time when the clocks disagree by a few microseconds."""
    if key in current or key in previous:
        return key
    pid, started = key
    found = []
    for pool in (current, previous):
        for item_pid, item_started in pool:
            pair = (item_pid, item_started)
            if item_pid == pid and pair not in found and same_start(item_started, started):
                found.append(pair)
    if len(found) == 1:
        return found[0]
    return key


def _event_key(event):
    if not _clock_int(event.pid) or not _clock_int(event.started_us):
        return None
    return (event.pid, event.started_us)


def _change_key(change):
    return _key(change.fact)


def _has(changes, action, key):
    return any(item.action == action and _key(item.fact) == key for item in changes)


def _clock_int(value):
    """True only for a real integer clock or identity field. `bool` is not a time."""
    return isinstance(value, int) and not isinstance(value, bool)


def _when(event, observed_at):
    """Kernel time stays distinct from the moment the collector received the event."""
    if _clock_int(event.event_us) and event.event_us > 0:
        return event.event_us // 1_000_000
    if _clock_int(event.at):
        return event.at
    return observed_at


def _is_thread(event):
    if event.thread:
        return True
    return (
        _clock_int(event.pid) and _clock_int(event.tgid)
        and event.pid != event.tgid and event.kind in ('start', 'exit', 'exec'))


def _parent(current, ppid, child_started):
    if not _clock_int(ppid) or not _clock_int(child_started):
        return None
    matches = [
        fact for (pid, started), fact in current.items()
        if pid == ppid and started <= child_started
    ]
    if len(matches) == 1:
        return matches[0]
    return None
