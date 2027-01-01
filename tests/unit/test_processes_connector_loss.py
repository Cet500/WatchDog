"""Synthetic checks for Linux connector datagram loss and штатные empty reads."""
import struct
import unittest
from unittest.mock import patch

from watch_dog.processes import linux_events
from watch_dog.processes.linux_events import (
    CN_IDX_PROC,
    CN_VAL_PROC,
    NLMSG_DONE,
    PROC_EVENT_EXEC,
    PROC_EVENT_EXIT,
    PROC_EVENT_FORK,
    LinuxEventSource,
    parse_connector_datagram,
)
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.sources import ProcessFact


PROC_EVENT_NONE = 0x00000000
NLMSG_NOOP = 0x1
NLMSG_ERROR = 0x2


def _identity(started=1_000_000, name='synth', ppid=1, executable='/bin/synth'):
    def identify(kind, pid):
        return started, name, ppid, executable
    return identify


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


def _ack():
    return _datagram(PROC_EVENT_NONE, struct.pack('=ii', 0, 0))


def _align(blob):
    pad = (4 - (len(blob) % 4)) % 4
    return blob + (b'\x00' * pad)


class _Sock:
    def __init__(self, blobs=(), recv_error=None):
        self.blobs = list(blobs)
        self.recv_error = recv_error
        self.reads = 0
        self.closed = False

    def recv(self, _size):
        self.reads += 1
        if self.recv_error is not None:
            raise self.recv_error
        if not self.blobs:
            raise BlockingIOError
        return self.blobs.pop(0)

    def settimeout(self, _value):
        return None

    def getsockname(self):
        return (42, CN_IDX_PROC)

    def send(self, data):
        return len(data)

    def close(self):
        self.closed = True


def _source(blobs=(), recv_error=None):
    source = LinuxEventSource()
    source._boot = 0
    source._hz = 100
    source._sock = _Sock(blobs, recv_error=recv_error)
    return source


def _poll(source):
    with patch.object(source, '_identify', return_value=(1_000_000, 'synth', 1, '/bin/synth')), \
            patch.object(linux_events, '_cgroup', return_value=(None, None, False)):
        return source.poll()


class ParseHalfBatchTests(unittest.TestCase):
    def test_truncated_tail_still_yields_the_prefix_without_a_lost_marker(self):
        blob = _fork(child=8) + struct.pack('=IHHII', 80, NLMSG_DONE, 0, 0, 1) + b'\x00' * 10
        events = parse_connector_datagram(blob, _identity(), boot=0)
        self.assertEqual([event.kind for event in events], ['start'])
        self.assertFalse(any(event.kind == 'lost' for event in events))
        live = ProcessFact(8, 1_000_000, 'synth')
        applied = reconcile((), None, events, 3)
        self.assertEqual([item.pid for item in applied.facts], [8])
        self.assertTrue(applied.complete)
        kept = reconcile((live,), None, events, 4)
        self.assertTrue(kept.complete)

    def test_cut_datagram_without_a_complete_prefix_parses_as_idle(self):
        header_only = struct.pack('=IHHII', 80, NLMSG_DONE, 0, 0, 1) + b'\x00' * 10
        self.assertEqual(parse_connector_datagram(header_only, _identity()), [])
        self.assertEqual(parse_connector_datagram(b'\x10\x00\x00', _identity()), [])


class DatagramFramingTests(unittest.TestCase):
    def test_empty_ack_noop_alignment_and_foreign_frames_are_complete(self):
        complete = linux_events._netlink_datagram_complete
        self.assertTrue(complete(b''))
        self.assertTrue(complete(_ack()))
        self.assertTrue(complete(_nlmsg(b'', msg_type=NLMSG_NOOP)))
        self.assertTrue(complete(_fork()))
        padded = _align(_fork())
        self.assertTrue(complete(padded))
        two = _align(_fork(child=8)) + _exit(pid=8)
        self.assertTrue(complete(two))
        unpadded = _fork()
        if len(unpadded) % 4:
            self.assertTrue(complete(unpadded))
        foreign = _datagram(PROC_EVENT_FORK, struct.pack('=iiii', 1, 1, 8, 8), idx=2)
        self.assertTrue(complete(foreign))
        error = _nlmsg(struct.pack('=i', 0) + b'\x00' * 16, msg_type=NLMSG_ERROR)
        self.assertTrue(complete(error))

    def test_short_header_and_claimed_length_past_the_tail_are_incomplete(self):
        complete = linux_events._netlink_datagram_complete
        self.assertFalse(complete(b'\x10\x00\x00'))
        self.assertFalse(complete(struct.pack('=IHHII', 8, NLMSG_DONE, 0, 0, 1) + b'\x00' * 8))
        self.assertFalse(complete(struct.pack('=IHHII', 64, NLMSG_DONE, 0, 0, 1) + b'\x00' * 20))
        tail = _fork(child=8) + struct.pack('=IHHII', 80, NLMSG_DONE, 0, 0, 1) + b'\x00' * 10
        self.assertFalse(complete(tail))
        leftover = _align(_fork()) + b'\x00\x01'
        self.assertFalse(complete(leftover))


class PollLossAndIdleTests(unittest.TestCase):
    def test_truncated_tail_is_loss_and_does_not_publish_the_prefix(self):
        blob = _fork(child=8) + struct.pack('=IHHII', 80, NLMSG_DONE, 0, 0, 1) + b'\x00' * 10
        source = _source([blob])
        source._runs[8] = 1_000_000
        events = _poll(source)
        self.assertEqual([event.kind for event in events], ['lost'])
        self.assertEqual(source._runs, {8: 1_000_000})
        self.assertIsNotNone(source._sock)
        live = ProcessFact(3, 30, 'keep')
        result = reconcile((live,), None, events, 9)
        self.assertEqual(result.facts, (live,))
        self.assertEqual(result.changes, ())
        self.assertFalse(result.complete)
        self.assertEqual(result.detail, 'event_loss')

    def test_cut_datagram_without_prefix_is_loss_not_idle(self):
        header_only = struct.pack('=IHHII', 80, NLMSG_DONE, 0, 0, 1) + b'\x00' * 10
        events = _poll(_source([header_only]))
        self.assertEqual([event.kind for event in events], ['lost'])

    def test_prefix_from_an_earlier_datagram_is_dropped_when_the_next_is_cut(self):
        cut = _exit(pid=8)[:20]
        source = _source([_fork(child=8), cut])
        events = _poll(source)
        self.assertEqual([event.kind for event in events], ['lost'])
        self.assertEqual(source._runs, {})

    def test_ack_alignment_idle_and_foreign_events_are_not_loss(self):
        idle = _poll(_source())
        self.assertEqual(idle, [])

        ack = _poll(_source([_ack()]))
        self.assertEqual(ack, [])

        empty = _poll(_source([b'']))
        self.assertEqual(empty, [])

        noop = _poll(_source([_nlmsg(b'', msg_type=NLMSG_NOOP)]))
        self.assertEqual(noop, [])

        foreign = _datagram(PROC_EVENT_FORK, struct.pack('=iiii', 1, 1, 8, 8), idx=2)
        ignored = _poll(_source([foreign]))
        self.assertEqual(ignored, [])
        self.assertEqual(parse_connector_datagram(foreign, _identity()), [])

        padded = _align(_fork(child=8)) + _exit(pid=8)
        events = _poll(_source([padded]))
        self.assertEqual([event.kind for event in events], ['start', 'exit'])
        self.assertEqual([event.pid for event in events], [8, 8])

        source = _source([_fork(child=8), _exec(pid=8)])
        sequenced = _poll(source)
        self.assertEqual([event.kind for event in sequenced], ['start', 'exec'])

    def test_socket_error_and_queue_overflow_stay_loss(self):
        broken = _source(recv_error=OSError(105, 'nobufs'))
        sock = broken._sock
        broken._runs[8] = 1_000_000
        lost = _poll(broken)
        self.assertEqual([event.kind for event in lost], ['lost'])
        self.assertTrue(sock.closed)
        self.assertIsNone(broken._sock)
        self.assertEqual(broken._runs, {})

        overflow = _source([_fork(child=8)] * linux_events._QUEUE_LIMIT)
        flooded = _poll(overflow)
        self.assertEqual([event.kind for event in flooded], ['lost'])

    def test_complete_unidentified_exit_stays_ambiguous_not_loss(self):
        packet = _exit(pid=5, tgid=5)
        source = LinuxEventSource()
        source._boot = 0
        source._hz = 100
        source._sock = _Sock([packet])
        with patch.object(source, '_identify', return_value=(None, None, None, None)), \
                patch.object(linux_events, '_cgroup', return_value=(None, None, False)):
            events = source.poll()
        self.assertEqual([event.kind for event in events], ['exit'])
        self.assertIsNone(events[0].started_us)
        live = ProcessFact(5, 2_000_000, 'new')
        result = reconcile((live,), None, events, 12)
        self.assertEqual(result.facts, (live,))
        self.assertEqual(result.changes, ())
        self.assertFalse(result.complete)
        self.assertEqual(result.detail, 'ambiguous_event')
        lost = reconcile((live,), None, (KernelEvent('lost', at=13),), 14)
        self.assertEqual(lost.detail, 'event_loss')
        self.assertNotEqual(result.detail, lost.detail)


if __name__ == '__main__':
    unittest.main()
