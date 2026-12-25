"""Synthetic coverage for linux_events branches that never touch a live kernel."""
import io
import socket
import struct
import sys
import unittest
from unittest.mock import patch

from watch_dog.processes import linux_events
from watch_dog.processes.linux_events import (
    CN_IDX_PROC,
    CN_VAL_PROC,
    NLMSG_DONE,
    PROC_CN_MCAST_IGNORE,
    PROC_CN_MCAST_LISTEN,
    PROC_EVENT_EXEC,
    PROC_EVENT_EXIT,
    PROC_EVENT_FORK,
    LinuxEventSource,
    bind_process_runs,
    connector_mcast_message,
    parse_connector_datagram,
    probe_sched_tracepoints,
)
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.sources import ProcessFact


def _identity(started=1_000_000, name='synth', ppid=1, executable='/bin/synth'):
    def identify(kind, pid):
        return started, name, ppid, executable
    return identify


def _missing(kind, pid):
    return None, None, None, None


def _proc_stat(pid, comm, state, ppid, start_ticks):
    tail = [state, str(ppid)] + ['0'] * 17 + [str(start_ticks)]
    return f'{pid} ({comm}) ' + ' '.join(tail) + '\n'


def _nlmsg(body, length=None, msg_type=NLMSG_DONE):
    size = 16 + len(body) if length is None else length
    return struct.pack('=IHHII', size, msg_type, 0, 0, 1) + body


def _cn_body(what, payload, timestamp_ns=0, idx=CN_IDX_PROC, val=CN_VAL_PROC, dlen=None):
    data = struct.pack('=IIQ', what, 0, timestamp_ns) + payload
    declared = len(data) if dlen is None else dlen
    return struct.pack('=IIIIHH', idx, val, 0, 0, declared, 0) + data


def _datagram(what, payload, timestamp_ns=0, **kwargs):
    return _nlmsg(_cn_body(what, payload, timestamp_ns, **kwargs))


def _fork(child=8, tgid=8, parent=1, parent_tgid=1, timestamp_ns=0):
    return _datagram(PROC_EVENT_FORK, struct.pack('=iiii', parent, parent_tgid, child, tgid), timestamp_ns)


def _exec(pid=8, tgid=8, timestamp_ns=0):
    return _datagram(PROC_EVENT_EXEC, struct.pack('=ii', pid, tgid), timestamp_ns)


def _exit(pid=8, tgid=8, timestamp_ns=0):
    return _datagram(PROC_EVENT_EXIT, struct.pack('=iiII', pid, tgid, 0, 0), timestamp_ns)


class _Handle(io.StringIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _ProcFS:
    def __init__(self, files):
        self.files = {path.replace('\\', '/'): text for path, text in files.items()}
        self.opened = []

    def open(self, path, *args, **kwargs):
        key = str(path).replace('\\', '/')
        self.opened.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return _Handle(self.files[key])


class _Sock:
    def __init__(self, blobs=(), recv_error=None):
        self.blobs = list(blobs)
        self.recv_error = recv_error
        self.reads = 0
        self.closed = False
        self.sent = []
        self.bound = None
        self.blocking = True
        self.timeout = None
        self.opts = []
        self.fail_bind = None
        self.fail_send = None
        self.fail_rcvbuf = False
        self.fail_nonblock = None
        self.port = 42

    def bind(self, addr):
        if self.fail_bind is not None:
            raise self.fail_bind
        self.bound = addr

    def setsockopt(self, *args):
        self.opts.append(args)
        if self.fail_rcvbuf:
            raise OSError(105, 'no buffer')

    def send(self, data):
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append(data)
        return len(data)

    def setblocking(self, flag):
        if self.fail_nonblock is not None:
            raise self.fail_nonblock
        self.blocking = flag

    def getsockname(self):
        return (self.port, CN_IDX_PROC)

    def settimeout(self, value):
        self.timeout = value

    def recv(self, _size):
        self.reads += 1
        if self.recv_error is not None:
            raise self.recv_error
        if not self.blobs:
            raise BlockingIOError
        return self.blobs.pop(0)

    def close(self):
        self.closed = True


class ProbeAndStartTests(unittest.TestCase):
    def test_probe_requires_all_three_sched_formats(self):
        present = {
            '/sys/kernel/tracing/events/sched/sched_process_fork/format',
            '/sys/kernel/tracing/events/sched/sched_process_exec/format',
        }

        def isfile(path):
            return path.replace('\\', '/') in present

        with patch.object(linux_events.os.path, 'isfile', side_effect=isfile):
            partial = probe_sched_tracepoints()
        self.assertFalse(partial['available'])
        self.assertEqual(partial['found'], ('sched_process_exec', 'sched_process_fork'))
        self.assertEqual(partial['platform'], sys.platform)

        present.add('/sys/kernel/debug/tracing/events/sched/sched_process_exit/format')
        present.add('/sys/kernel/debug/tracing/events/sched/sched_process_fork/format')
        present.add('/sys/kernel/debug/tracing/events/sched/sched_process_exec/format')
        with patch.object(linux_events.os.path, 'isfile', side_effect=isfile):
            mixed = probe_sched_tracepoints()
        self.assertTrue(mixed['available'])
        self.assertEqual(
            mixed['found'],
            ('sched_process_exec', 'sched_process_exit', 'sched_process_fork'))

    def test_start_on_non_linux_never_opens_the_connector(self):
        source = LinuxEventSource()
        with patch.object(linux_events.sys, 'platform', 'win32'), \
                patch.object(linux_events, 'probe_sched_tracepoints', return_value={'available': False}), \
                patch.object(linux_events, '_listen') as listen, \
                patch.object(linux_events.os, 'sysconf', create=True) as sysconf:
            self.assertFalse(source.start())
        listen.assert_not_called()
        sysconf.assert_not_called()
        self.assertEqual(source.detail, 'not_linux')
        self.assertIsNone(source._sock)
        self.assertEqual(source.poll(), [])

    def test_start_records_errno_and_keeps_the_socket_closed(self):
        source = LinuxEventSource()
        denied = OSError(13, 'denied')
        with patch.object(linux_events.sys, 'platform', 'linux'), \
                patch.object(linux_events, 'probe_sched_tracepoints', return_value={'available': True}), \
                patch.object(linux_events.os, 'sysconf', create=True, return_value=100), \
                patch.object(linux_events, '_boot_seconds', return_value=1_700_000_000), \
                patch.object(linux_events, '_listen', side_effect=denied):
            self.assertFalse(source.start())
        self.assertEqual(source.detail, 'event_source_unavailable:13')
        self.assertIsNone(source._sock)
        self.assertEqual(source.poll(), [])

        with patch.object(linux_events.sys, 'platform', 'linux'), \
                patch.object(linux_events, 'probe_sched_tracepoints', return_value={'available': True}), \
                patch.object(linux_events.os, 'sysconf', create=True, side_effect=AttributeError('sysconf')):
            self.assertFalse(source.start())
        self.assertEqual(source.detail, 'event_source_unavailable')

        with patch.object(linux_events.sys, 'platform', 'linux'), \
                patch.object(linux_events, 'probe_sched_tracepoints', return_value={'available': True}), \
                patch.object(linux_events.os, 'sysconf', create=True, return_value=100), \
                patch.object(linux_events, '_boot_seconds', side_effect=ValueError('btime')):
            self.assertFalse(source.start())
        self.assertEqual(source.detail, 'event_source_unavailable')

    def test_successful_start_keeps_boot_clock_and_closes_previous_socket(self):
        source = LinuxEventSource()
        first = _Sock()
        second = _Sock()
        socks = [first, second]
        with patch.object(linux_events.sys, 'platform', 'linux'), \
                patch.object(linux_events, 'probe_sched_tracepoints', return_value={'available': True}), \
                patch.object(linux_events.os, 'sysconf', create=True, return_value=100), \
                patch.object(linux_events, '_boot_seconds', return_value=50), \
                patch.object(linux_events, '_listen', side_effect=socks):
            self.assertTrue(source.start())
            self.assertEqual((source._hz, source._boot, source.detail), (100, 50, None))
            source._runs[8] = 1
            self.assertTrue(source.start())
        self.assertTrue(first.closed)
        self.assertEqual(first.sent[-1], connector_mcast_message(first.port, PROC_CN_MCAST_IGNORE))
        self.assertIs(source._sock, second)
        self.assertEqual(source._runs, {})
        source.close()
        self.assertTrue(second.closed)
        self.assertIsNone(source._sock)


class ConnectorParseTests(unittest.TestCase):
    def test_exec_keeps_process_identity_and_thread_exec_skips_proc(self):
        event = parse_connector_datagram(_exec(timestamp_ns=4_000_000), _identity(), boot=1_000)[0]
        self.assertEqual((event.kind, event.pid, event.started_us, event.thread), ('exec', 8, 1_000_000, False))
        self.assertEqual(event.event_us, 1_000 * 1_000_000 + 4_000)
        self.assertEqual(event.ppid, 1)
        calls = []

        def unused(kind, pid):
            calls.append((kind, pid))
            return 1, 'x', 1, '/x'

        thread = parse_connector_datagram(_exec(pid=9, tgid=8), unused, boot=1_000)[0]
        self.assertTrue(thread.thread)
        self.assertEqual(calls, [])
        self.assertIsNone(thread.started_us)
        self.assertIsNone(thread.event_us)

    def test_fork_falls_back_to_parent_pid_when_parent_tgid_is_missing(self):
        packet = _fork(child=11, tgid=11, parent=4, parent_tgid=0, timestamp_ns=2_000)
        event = parse_connector_datagram(packet, _identity(), boot=10)[0]
        self.assertEqual(event.ppid, 4)
        unnamed = parse_connector_datagram(packet, _identity(), boot=None)[0]
        self.assertIsNone(unnamed.event_us)
        zero = parse_connector_datagram(_fork(timestamp_ns=0), _identity(), boot=10)[0]
        self.assertIsNone(zero.event_us)

    def test_truncated_and_foreign_messages_yield_no_events(self):
        identity = _identity()
        self.assertEqual(parse_connector_datagram(b'', identity), [])
        self.assertEqual(parse_connector_datagram(b'\x10\x00\x00', identity), [])
        short = struct.pack('=IHHII', 8, NLMSG_DONE, 0, 0, 1) + b'\x00' * 8
        self.assertEqual(parse_connector_datagram(short, identity), [])
        overflow = struct.pack('=IHHII', 64, NLMSG_DONE, 0, 0, 1) + b'\x00' * 20
        self.assertEqual(parse_connector_datagram(overflow, identity), [])
        header_only = _nlmsg(b'\x00' * 8)
        self.assertEqual(parse_connector_datagram(header_only, identity), [])
        foreign = _datagram(PROC_EVENT_FORK, struct.pack('=iiii', 1, 1, 8, 8), idx=2)
        self.assertEqual(parse_connector_datagram(foreign, identity), [])
        wrong_val = _datagram(PROC_EVENT_FORK, struct.pack('=iiii', 1, 1, 8, 8), val=9)
        self.assertEqual(parse_connector_datagram(wrong_val, identity), [])
        short_dlen = _datagram(PROC_EVENT_FORK, struct.pack('=iiii', 1, 1, 8, 8), dlen=8)
        self.assertEqual(parse_connector_datagram(short_dlen, identity), [])
        claimed = _cn_body(PROC_EVENT_FORK, struct.pack('=iiii', 1, 1, 8, 8), dlen=64)
        self.assertEqual(parse_connector_datagram(_nlmsg(claimed), identity), [])
        truncated_fork = _datagram(PROC_EVENT_FORK, struct.pack('=ii', 1, 1))
        self.assertEqual(parse_connector_datagram(truncated_fork, identity), [])
        truncated_exec = _datagram(PROC_EVENT_EXEC, struct.pack('=i', 8))
        self.assertEqual(parse_connector_datagram(truncated_exec, identity), [])
        truncated_exit = _datagram(PROC_EVENT_EXIT, struct.pack('=i', 8))
        self.assertEqual(parse_connector_datagram(truncated_exit, identity), [])
        noise = _datagram(4, struct.pack('=ii', 8, 8))
        self.assertEqual(parse_connector_datagram(noise, identity), [])

    def test_one_datagram_can_carry_two_aligned_messages(self):
        first = _fork(child=8, timestamp_ns=1_000)
        pad = (4 - (len(first) % 4)) % 4
        second = _exit(pid=8, timestamp_ns=2_000)
        blob = first + (b'\x00' * pad) + second
        events = parse_connector_datagram(blob, _identity(), boot=0)
        self.assertEqual([event.kind for event in events], ['start', 'exit'])
        self.assertEqual([event.pid for event in events], [8, 8])

    def test_truncated_tail_is_dropped_without_a_lost_marker(self):
        blob = _fork(child=8) + struct.pack('=IHHII', 80, NLMSG_DONE, 0, 0, 1) + b'\x00' * 10
        events = parse_connector_datagram(blob, _identity(), boot=0)
        self.assertEqual([event.kind for event in events], ['start'])
        self.assertFalse(any(event.kind == 'lost' for event in events))
        live = ProcessFact(8, 1_000_000, 'synth')
        result = reconcile((), None, events, 3)
        self.assertEqual([item.pid for item in result.facts], [8])
        self.assertTrue(result.complete)
        kept = reconcile((live,), None, events, 4)
        self.assertTrue(kept.complete)


class BindIdentifyAndProcTests(unittest.TestCase):
    def test_bind_keeps_threads_loss_and_unidentified_starts(self):
        thread = KernelEvent('start', 9, tgid=8, thread=True, event_us=10)
        lost = KernelEvent('lost', at=11)
        nameless = KernelEvent('start', pid='x', event_us=12)
        start = KernelEvent('start', 8, tgid=8)
        exe = KernelEvent('exec', 8, tgid=8, event_us=20)
        runs = {}
        bound = bind_process_runs((thread, lost, nameless, start, exe), runs)
        self.assertEqual(bound[0], thread)
        self.assertEqual(bound[1], lost)
        self.assertEqual(bound[2], nameless)
        self.assertIsNone(bound[3].started_us)
        self.assertIsNone(bound[4].started_us)
        self.assertEqual(runs, {})

        remembered = {}
        born = KernelEvent('start', 8, tgid=8, event_us=1_000_000)
        later = KernelEvent('exec', 8, tgid=8, event_us=1_000_100)
        done = KernelEvent('exit', 8, tgid=8, event_us=1_000_200)
        filled = bind_process_runs((born, later, done), remembered)
        self.assertEqual([event.started_us for event in filled], [1_000_000, 1_000_000, 1_000_000])
        self.assertEqual(remembered, {})

    def test_clock_rounding_keeps_identity_but_a_later_proc_start_does_not(self):
        close = KernelEvent('start', 8, started_us=1_000_020, name='synth', event_us=1_000_000)
        kept = bind_process_runs((close,), {})
        self.assertEqual(kept[0].started_us, 1_000_020)
        reused = KernelEvent('exit', 8, started_us=1_000_021, name='new', executable='/bin/new', event_us=1_000_000)
        runs = {8: 1_000_021}
        stripped = bind_process_runs((reused,), runs)
        self.assertIsNone(stripped[0].started_us)
        self.assertIsNone(stripped[0].name)
        self.assertEqual(runs, {8: 1_000_021})

    def test_exit_reads_proc_only_for_a_zombie_or_dead_task(self):
        source = LinuxEventSource()
        source._boot = 1_000
        source._hz = 100
        with patch.object(linux_events, '_proc_state', return_value='S'), \
                patch.object(linux_events, '_started_us') as started:
            self.assertEqual(source._identify('exit', 8), (None, None, None, None))
            started.assert_not_called()
        with patch.object(linux_events, '_proc_state', return_value='Z'), \
                patch.object(linux_events, '_started_us', return_value=50), \
                patch.object(linux_events, '_comm', return_value='zombie'), \
                patch.object(linux_events, '_ppid', return_value=1), \
                patch.object(linux_events, '_exe', return_value='/bin/zombie'):
            self.assertEqual(source._identify('exit', 8), (50, 'zombie', 1, '/bin/zombie'))
        with patch.object(linux_events, '_proc_state', return_value='X'), \
                patch.object(linux_events, '_started_us', return_value=51), \
                patch.object(linux_events, '_comm', return_value='dead'), \
                patch.object(linux_events, '_ppid', return_value=1), \
                patch.object(linux_events, '_exe', return_value=None):
            self.assertEqual(source._identify('start', 8)[0], 51)
            self.assertEqual(source._identify('exit', 8)[1], 'dead')
        with patch.object(linux_events, '_proc_state', return_value=None), \
                patch.object(linux_events, '_started_us') as started:
            self.assertEqual(source._identify('exit', 8), (None, None, None, None))
            started.assert_not_called()

    def test_proc_scan_errors_and_short_stat_leave_identity_empty(self):
        files = {
            '/proc/stat': 'cpu  1 2 3\nbtime 1000\n',
            '/proc/8/stat': _proc_stat(8, 'synth', 'S', 1, 250),
            '/proc/8/comm': 'synth\n',
            '/proc/9/stat': '9 (short) S 1\n',
            '/proc/10/stat': '10 no-paren S 1 0\n',
            '/proc/11/comm': '   \n',
            '/proc/13/stat': '13 (noppid) S\n',
        }
        proc = _ProcFS(files)
        with patch('builtins.open', proc.open), \
                patch.object(linux_events.os, 'readlink', return_value='/bin/synth'):
            self.assertEqual(linux_events._boot_seconds(), 1000)
            self.assertEqual(linux_events._started_us(8, 1000, 100), 1_002_500_000)
            self.assertEqual(linux_events._ppid(8), 1)
            self.assertEqual(linux_events._proc_state(8), 'S')
            self.assertEqual(linux_events._comm(8), 'synth')
            self.assertEqual(linux_events._exe(8), '/bin/synth')
            self.assertIsNone(linux_events._started_us(8, None, 100))
            self.assertIsNone(linux_events._started_us(8, 1000, 0))
            self.assertIsNone(linux_events._started_us(9, 1000, 100))
            self.assertEqual(linux_events._ppid(9), 1)
            self.assertIsNone(linux_events._ppid(13))
            self.assertIsNone(linux_events._proc_state(10))
            self.assertIsNone(linux_events._comm(11))
            self.assertIsNone(linux_events._started_us(12, 1000, 100))
            self.assertIsNone(linux_events._ppid(12))
            self.assertIsNone(linux_events._proc_state(12))
            self.assertIsNone(linux_events._comm(12))
        with patch.object(linux_events.os, 'readlink', side_effect=OSError('gone')):
            self.assertIsNone(linux_events._exe(8))
        missing = _ProcFS({'/proc/stat': 'cpu  1 2 3\n'})
        with patch('builtins.open', missing.open):
            with self.assertRaises(OSError):
                linux_events._boot_seconds()

    def test_non_integer_starttime_escapes_identify(self):
        source = LinuxEventSource()
        source._boot = 1000
        source._hz = 100
        files = {
            '/proc/8/stat': _proc_stat(8, 'synth', 'S', 1, 'xx'),
            '/proc/8/comm': 'synth\n',
        }
        proc = _ProcFS(files)
        with patch('builtins.open', proc.open), \
                patch.object(linux_events.os, 'readlink', return_value='/bin/synth'):
            with self.assertRaises(ValueError):
                source._identify('start', 8)


class _SocketPatch:
    def __init__(self, sock):
        self.sock = sock
        self._patches = []

    def __enter__(self):
        self._patches = [
            patch.object(linux_events.socket, 'socket', lambda *args, **kwargs: self.sock),
            patch.object(linux_events.socket, 'AF_NETLINK', getattr(socket, 'AF_NETLINK', 16), create=True),
            patch.object(linux_events.socket, 'SOCK_DGRAM', socket.SOCK_DGRAM),
        ]
        for item in self._patches:
            item.start()
        return self.sock

    def __exit__(self, *exc):
        for item in reversed(self._patches):
            item.stop()
        return False


class ListenPollAndLossTests(unittest.TestCase):
    def _patch_socket(self, sock):
        return _SocketPatch(sock)

    def test_listen_subscribes_and_listen_errors_close_the_socket(self):
        sock = _Sock()
        sock.fail_rcvbuf = True
        with self._patch_socket(sock):
            opened = linux_events._listen()
        self.assertIs(opened, sock)
        self.assertEqual(sock.bound, (0, CN_IDX_PROC))
        self.assertEqual(sock.sent, [connector_mcast_message(42, PROC_CN_MCAST_LISTEN)])
        self.assertFalse(sock.blocking)

        broken = _Sock()
        broken.fail_send = OSError(1, 'send')
        with self._patch_socket(broken):
            with self.assertRaises(OSError):
                linux_events._listen()
        self.assertTrue(broken.closed)
        self.assertEqual(broken.sent, [])

        late = _Sock()
        late.fail_nonblock = OSError(2, 'block')
        with self._patch_socket(late):
            with self.assertRaises(OSError):
                linux_events._listen()
        self.assertTrue(late.closed)
        self.assertEqual(late.sent[0], connector_mcast_message(42, PROC_CN_MCAST_LISTEN))
        self.assertEqual(late.sent[1], connector_mcast_message(42, PROC_CN_MCAST_IGNORE))

        denied = _Sock()
        denied.fail_bind = OSError(13, 'bind')
        with self._patch_socket(denied):
            with self.assertRaises(OSError):
                linux_events._listen()
        self.assertTrue(denied.closed)

    def test_unsubscribe_ignores_socket_errors(self):
        sock = _Sock()
        sock.fail_send = OSError(9, 'gone')
        linux_events._unsubscribe(sock)
        self.assertEqual(sock.timeout, 1)

    def test_poll_turns_socket_errors_into_loss_and_empty_reads_into_idle(self):
        source = LinuxEventSource()
        source._boot = 0
        source._hz = 100
        idle = _Sock()
        source._sock = idle
        self.assertEqual(source.poll(), [])
        self.assertEqual(idle.reads, 1)

        broken = _Sock(recv_error=OSError(105, 'nobufs'))
        source._sock = broken
        source._runs[8] = 1_000_000
        lost = source.poll()
        self.assertEqual([event.kind for event in lost], ['lost'])
        self.assertTrue(broken.closed)
        self.assertIsNone(source._sock)
        self.assertEqual(source._runs, {})
        self.assertEqual(source.poll(), [])

    def test_poll_binds_synthetic_lifecycle_and_attaches_cgroup_only_for_the_same_start(self):
        source = LinuxEventSource()
        source._boot = 0
        source._hz = 100
        source._sock = _Sock([_fork(child=8, timestamp_ns=1_000_000_000), _exec(pid=8, timestamp_ns=1_000_100_000)])
        with patch.object(linux_events, '_started_us', return_value=1_000_000), \
                patch.object(linux_events, '_comm', return_value='synth'), \
                patch.object(linux_events, '_ppid', return_value=1), \
                patch.object(linux_events, '_exe', return_value='/bin/synth'), \
                patch.object(linux_events, '_cgroup', return_value=('0::/system.slice/app.service', 'app.service', True)):
            events = source.poll()
        self.assertEqual([event.kind for event in events], ['start', 'exec'])
        self.assertEqual({event.started_us for event in events}, {1_000_000})
        self.assertEqual(events[0].membership, ('0::/system.slice/app.service', 'app.service'))
        self.assertEqual(source._runs, {8: 1_000_000})

    def test_event_queue_overflow_is_reported_as_loss(self):
        source = LinuxEventSource()
        source._boot = 0
        source._hz = 100
        packet = _fork(child=8, timestamp_ns=1_000)
        source._sock = _Sock([packet] * linux_events._QUEUE_LIMIT)
        with patch.object(source, '_identify', return_value=(None, None, None, None)), \
                patch.object(linux_events, '_cgroup', return_value=(None, None, False)):
            events = source.poll()
        self.assertEqual([event.kind for event in events], ['lost'])
        self.assertEqual(source._runs, {})

    def test_malformed_starttime_aborts_poll_instead_of_emitting_loss(self):
        source = LinuxEventSource()
        source._boot = 1000
        source._hz = 100
        source._sock = _Sock([_fork(child=8, timestamp_ns=1_000)])
        files = {
            '/proc/8/stat': _proc_stat(8, 'synth', 'S', 1, 'xx'),
            '/proc/8/comm': 'synth\n',
        }
        proc = _ProcFS(files)
        with patch('builtins.open', proc.open), \
                patch.object(linux_events.os, 'readlink', return_value='/bin/synth'):
            with self.assertRaises(ValueError):
                source.poll()
        self.assertIsNotNone(source._sock)


if __name__ == '__main__':
    unittest.main()
