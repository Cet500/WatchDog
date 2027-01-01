"""Replaceable Linux process events.

Reconciliation never imports this module. The collector probes the sched
tracepoints, then listens on the kernel process connector. A denied socket
stays unavailable: nothing here starts a periodic scanner. Threads are marked
and ignored by the reconciler. The userspace queue is bounded; when it fills,
the next read is a loss, not a silent drop. A datagram whose last netlink
fragment is cut short is the same loss: a parsed prefix is not a complete read.
"""
from dataclasses import replace
import os
import socket
import struct
import sys
import time

from .presence import KernelEvent
from .sources import _cgroup, same_start


NETLINK_CONNECTOR = 11
NLMSG_DONE = 0x3
CN_IDX_PROC = 1
CN_VAL_PROC = 1
PROC_CN_MCAST_LISTEN = 1
PROC_CN_MCAST_IGNORE = 2
PROC_EVENT_FORK = 0x00000001
PROC_EVENT_EXEC = 0x00000002
PROC_EVENT_EXIT = 0x80000000
_QUEUE_LIMIT = 8192
_TRACEPOINTS = ('sched_process_fork', 'sched_process_exec', 'sched_process_exit')
_TRACE_ROOTS = ('/sys/kernel/tracing/events/sched', '/sys/kernel/debug/tracing/events/sched')


class LinuxEventSource:
    def __init__(self):
        self.detail = None
        self.probe = None
        self._sock = None
        self._boot = None
        self._hz = None
        self._runs = {}

    def start(self):
        self.close()
        self.probe = probe_sched_tracepoints()
        if sys.platform != 'linux':
            self.detail = 'not_linux'
            return False
        try:
            self._hz = os.sysconf('SC_CLK_TCK')
            self._boot = _boot_seconds()
            self._sock = _listen()
        except (OSError, ValueError, AttributeError):
            self._sock = None
            errno = getattr(sys.exc_info()[1], 'errno', None)
            self.detail = 'event_source_unavailable' if errno is None else f'event_source_unavailable:{errno}'
            return False
        self.detail = None
        return True

    def poll(self):
        if self._sock is None:
            return []
        events = []
        reads = 0
        while reads < _QUEUE_LIMIT and len(events) < _QUEUE_LIMIT:
            try:
                blob = self._sock.recv(65536)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                return [KernelEvent('lost', at=_now())]
            reads += 1
            if not _netlink_datagram_complete(blob):
                return [KernelEvent('lost', at=_now())]
            events.extend(parse_connector_datagram(blob, self._identify, self._boot))
        if reads >= _QUEUE_LIMIT or len(events) >= _QUEUE_LIMIT:
            return [KernelEvent('lost', at=_now())]
        bound = bind_process_runs(events, self._runs)
        return [self._with_cgroup(event) for event in bound]

    def _with_cgroup(self, event):
        if event.thread or event.kind not in ('start', 'exec') or event.started_us is None:
            return event
        # A PID can be reused between the connector message and the proc read.
        text, unit, ok = _cgroup(event.pid)
        if not ok or not same_start(event.started_us, _started_us(event.pid, self._boot, self._hz)):
            return event
        return replace(event, membership=(text, unit))

    def close(self):
        sock = self._sock
        self._sock = None
        if sock is not None:
            _unsubscribe(sock)
            sock.close()
        self._runs = {}

    def _identify(self, kind, pid):
        # A reused PID still has /proc. That start time belongs to the new process,
        # so an exit adopts it only while the task is still a zombie.
        if kind == 'exit' and _proc_state(pid) not in {'Z', 'X'}:
            return None, None, None, None
        return self._identity(pid)

    def _identity(self, pid):
        started = _started_us(pid, self._boot, self._hz)
        name = _comm(pid)
        ppid = _ppid(pid)
        executable = _exe(pid)
        return started, name, ppid, executable


def probe_sched_tracepoints():
    """Report whether this kernel publishes the three sched process tracepoints."""
    found = {}
    for root in _TRACE_ROOTS:
        for name in _TRACEPOINTS:
            path = os.path.join(root, name, 'format')
            if os.path.isfile(path):
                found[name] = path
        if len(found) == len(_TRACEPOINTS):
            break
    return {
        'platform': sys.platform,
        'available': len(found) == len(_TRACEPOINTS),
        'found': tuple(sorted(found)),
    }


def bind_process_runs(events, runs):
    """Keep one start time for a fork, exec and exit after `/proc/PID` is gone.

    `runs` remembers a pid until its exit, including across reads. An exit that
    still has no start time is left unidentified; reconciliation must not guess.
    An event older than the remembered start belongs to the previous instance.
    It stays unidentified, and the remembered run stays in the map. That holds
    for a late start or exec even when `/proc` already filled a start time.
    A start time taken from a reused PID is the same contradiction when the
    event itself is older than that start: the live run and its completion
    history stay.
    `event_us` is a kernel mark only as a positive `int`. `None`, `0`, `bool`
    and other types are missing marks: they neither fill a start nor attach a
    remembered run.
    """
    bound = []
    for event in events:
        if event.thread or event.kind == 'lost' or not isinstance(event.pid, int) or isinstance(event.pid, bool):
            bound.append(event)
            continue
        if event.started_us is not None:
            if type(event.started_us) is not int or _older_than_its_start(event) or (
                event.kind in ('start', 'exec') and _previous_remembered_run(event, runs)
            ):
                bound.append(replace(event, started_us=None, name=None, executable=None))
                continue
            if event.kind == 'exit' and same_start(runs.get(event.pid), event.started_us):
                runs.pop(event.pid, None)
            elif event.kind in ('start', 'exec'):
                runs[event.pid] = event.started_us
            bound.append(event)
            continue
        remembered = runs.get(event.pid)
        if _previous_remembered_run(event, runs):
            bound.append(event)
            continue
        if event.kind == 'start' and _usable_event_us(event.event_us):
            runs[event.pid] = event.event_us
            bound.append(replace(event, started_us=event.event_us))
            continue
        if remembered is None or event.kind not in ('exec', 'exit'):
            bound.append(event)
            continue
        # A zero, boolean, missing or non-integer mark cannot prove this exit
        # belongs to the remembered run. After reuse that guess would close
        # the new PID.
        if not _usable_event_us(event.event_us):
            bound.append(event)
            continue
        if event.kind == 'exit':
            runs.pop(event.pid, None)
        bound.append(replace(event, started_us=remembered))
    return bound


def _usable_event_us(value):
    """True only for a positive kernel microsecond mark."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _older_than_its_start(event):
    """True when this event cannot belong to the start time attached to it.

    Clock rounding of a few microseconds is the same instance. A reused PID
    whose `/proc` start is later than the kernel event is not.
    """
    return (
        _usable_event_us(event.event_us) and isinstance(event.started_us, int)
        and not isinstance(event.started_us, bool)
        and event.event_us < event.started_us and not same_start(event.event_us, event.started_us))


def _previous_remembered_run(event, runs):
    """True when this event is older than the live run remembered for the PID.

    A usable kernel mark is compared first: `/proc` start ticks can sit a few
    milliseconds away from that mark and still be the same instance. Clock
    rounding of a few microseconds is also the same instance. Without a kernel
    mark, an attached start time older than the remembered run is the previous
    instance.
    """
    remembered = runs.get(event.pid)
    if not isinstance(remembered, int) or isinstance(remembered, bool):
        return False
    if _usable_event_us(event.event_us):
        return event.event_us < remembered and not same_start(event.event_us, remembered)
    started = event.started_us
    return (
        isinstance(started, int) and not isinstance(started, bool)
        and started < remembered and not same_start(started, remembered)
    )


def _netlink_datagram_complete(blob):
    """True when the datagram is empty or every netlink fragment is whole.

    Alignment padding after a finished fragment is normal. A missing header,
    a length below the header, or a claimed length past the datagram means the
    tail was cut: earlier events from that read cannot stand as a full batch.
    """
    if not blob:
        return True
    offset = 0
    size = len(blob)
    while offset < size:
        if size - offset < 16:
            return False
        length = struct.unpack_from('=I', blob, offset)[0]
        if length < 16 or offset + length > size:
            return False
        offset += (length + 3) & ~3
    return True


def parse_connector_datagram(blob, identity, boot=None):
    """Turn one netlink datagram into kernel events.

    `identity(kind, pid)` returns start time, name, parent and executable.
    An exit whose task is already gone should return an empty start time.
    `boot` is the kernel boot second. With it, the connector timestamp becomes
    `event_us`, separate from the receive time in `at`.
    """
    events = []
    offset = 0
    while offset + 16 <= len(blob):
        length = struct.unpack_from('=I', blob, offset)[0]
        if length < 16 or offset + length > len(blob):
            break
        body = blob[offset + 16:offset + length]
        offset += (length + 3) & ~3
        events.extend(_events_from_body(body, identity, boot))
    return events


def _events_from_body(body, identity, boot):
    if len(body) < 20:
        return []
    idx, val, _seq, _ack, dlen, _flags = struct.unpack_from('=IIIIHH', body, 0)
    if idx != CN_IDX_PROC or val != CN_VAL_PROC or dlen < 16 or 20 + dlen > len(body):
        return []
    data = body[20:20 + dlen]
    what = struct.unpack_from('=I', data, 0)[0]
    timestamp_ns = struct.unpack_from('=Q', data, 8)[0] if len(data) >= 16 else 0
    if what == PROC_EVENT_FORK and dlen >= 32:
        parent_pid, parent_tgid, child_pid, child_tgid = struct.unpack_from('=iiii', data, 16)
        return [_lifecycle('start', child_pid, child_tgid, identity, parent_pid, parent_tgid, timestamp_ns, boot)]
    if what == PROC_EVENT_EXEC and dlen >= 24:
        process_pid, process_tgid = struct.unpack_from('=ii', data, 16)
        return [_lifecycle('exec', process_pid, process_tgid, identity, None, None, timestamp_ns, boot)]
    if what == PROC_EVENT_EXIT and dlen >= 24:
        process_pid, process_tgid = struct.unpack_from('=ii', data, 16)
        return [_lifecycle('exit', process_pid, process_tgid, identity, None, None, timestamp_ns, boot)]
    return []


def _lifecycle(kind, pid, tgid, identity, parent_pid, parent_tgid, timestamp_ns, boot):
    thread = pid != tgid
    started, name, ppid, executable = (None, None, None, None) if thread else identity(kind, pid)
    parent = parent_tgid if isinstance(parent_tgid, int) and parent_tgid > 0 else parent_pid
    event_us = None
    if not thread and isinstance(timestamp_ns, int) and timestamp_ns > 0 and isinstance(boot, int):
        event_us = int(boot * 1_000_000 + timestamp_ns // 1000)
    return KernelEvent(
        kind, pid, started, tgid, name, executable,
        parent if kind == 'start' else ppid, _now(), thread, event_us)


def connector_mcast_message(port, operation):
    """One netlink request. The kernel broadcasts events to group CN_IDX_PROC."""
    payload = struct.pack('=I', operation)
    body = struct.pack('=IIIIHH', CN_IDX_PROC, CN_VAL_PROC, 0, 0, len(payload), 0) + payload
    return struct.pack('=IHHII', 16 + len(body), NLMSG_DONE, 0, 0, port) + body


def _listen():
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_CONNECTOR)
    listened = False
    try:
        sock.bind((0, CN_IDX_PROC))
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        except OSError:
            pass
        sock.send(connector_mcast_message(sock.getsockname()[0], PROC_CN_MCAST_LISTEN))
        listened = True
        sock.setblocking(False)
    except Exception:
        if listened:
            _unsubscribe(sock)
        sock.close()
        raise
    return sock


def _unsubscribe(sock):
    """Leaving the group is not enough: the kernel drops the listener count only on IGNORE."""
    try:
        sock.settimeout(1)
        sock.send(connector_mcast_message(sock.getsockname()[0], PROC_CN_MCAST_IGNORE))
    except OSError:
        pass


def _boot_seconds():
    with open('/proc/stat', encoding='ascii', errors='replace') as handle:
        for line in handle:
            if line.startswith('btime '):
                return int(line.split()[1])
    raise OSError('btime missing')


def _started_us(pid, boot, hz):
    if boot is None or not hz:
        return None
    try:
        with open(f'/proc/{pid}/stat', encoding='ascii', errors='replace') as handle:
            text = handle.read()
    except OSError:
        return None
    end = text.rfind(')')
    fields = text[end + 2:].split() if end >= 0 else []
    if len(fields) < 20:
        return None
    ticks = int(fields[19])
    return int((boot + ticks / hz) * 1_000_000)


def _ppid(pid):
    try:
        with open(f'/proc/{pid}/stat', encoding='ascii', errors='replace') as handle:
            text = handle.read()
    except OSError:
        return None
    end = text.rfind(')')
    fields = text[end + 2:].split() if end >= 0 else []
    if len(fields) < 2:
        return None
    return int(fields[1])


def _proc_state(pid):
    try:
        with open(f'/proc/{pid}/stat', encoding='ascii', errors='replace') as handle:
            text = handle.read()
    except OSError:
        return None
    end = text.rfind(')')
    fields = text[end + 2:].split() if end >= 0 else []
    if not fields:
        return None
    return fields[0]


def _comm(pid):
    try:
        with open(f'/proc/{pid}/comm', encoding='utf-8', errors='replace') as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _exe(pid):
    try:
        return os.readlink(f'/proc/{pid}/exe')
    except OSError:
        return None


def _now():
    return int(time.time())
