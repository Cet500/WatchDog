"""Audit gaps: parent PID reuse, lost reconcile, connector poll bound, delayed start."""
from dataclasses import replace
import struct
import unittest
from unittest.mock import patch

from watch_dog.processes import linux_events
from watch_dog.processes.linux_events import bind_process_runs, parse_connector_datagram
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.sources import ProcessFact, plan_tracked, process_identity
from watch_dog.processes.config import RuleSpec


def _datagram(what, payload, timestamp_ns=0):
    data = struct.pack('=IIQ', what, 0, timestamp_ns) + payload
    body = struct.pack('=IIIIHH', 1, 1, 0, 0, len(data), 0) + data
    return struct.pack('=IHHII', 16 + len(body), 3, 0, 0, 1) + body


class _Sock:
    def __init__(self, blobs):
        self.blobs = list(blobs)
        self.reads = 0

    def recv(self, _size):
        self.reads += 1
        if not self.blobs:
            raise BlockingIOError
        return self.blobs.pop(0)

    def close(self):
        return None


class ProcEventAuditTests(unittest.TestCase):
    def test_child_does_not_inherit_from_a_reused_parent_pid(self):
        older = ProcessFact(
            4, 1_000_000, 'old-parent', '/bin/old', 1,
            cgroup='0::/system.slice/app.service', unit='app.service')
        younger = ProcessFact(
            4, 5_000_000, 'new-parent', '/bin/new', 1,
            cgroup='0::/system.slice/new.service', unit='new.service')
        child = KernelEvent('start', 9, 2_000_000, 9, 'child', '/bin/child', 4)
        kept = reconcile((older,), None, (child,), 3)
        born = next(item for item in kept.facts if item.pid == 9)
        self.assertEqual((born.cgroup, born.unit, born.name), (older.cgroup, older.unit, 'child'))
        reused = reconcile((younger,), None, (replace(child, name=None, executable=None),), 4)
        stolen = next(item for item in reused.facts if item.pid == 9)
        self.assertIsNone(stolen.unit)
        self.assertIsNone(stolen.cgroup)
        self.assertNotEqual(stolen.name, 'new-parent')
        self.assertNotEqual(stolen.executable, '/bin/new')
        groups, _closed = plan_tracked(
            (RuleSpec('new', True, 'new.service', None),), reused.facts, {'new.service': ('inv', 1)},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(groups[0].member_keys, (process_identity('host-a', younger),))

    def test_lost_event_does_not_leave_reconcile_complete(self):
        live = ProcessFact(7, 70, 'sleep')
        result = reconcile(
            (live,), None,
            (KernelEvent('lost', at=10), KernelEvent('start', 8, 80, 8, 'child', ppid=7)),
            11)
        self.assertFalse(result.complete)
        self.assertEqual(result.facts, (live,))
        self.assertEqual(result.changes, ())

    def test_poll_bounds_non_lifecycle_datagrams_as_loss(self):
        source = linux_events.LinuxEventSource()
        source._boot = 0
        source._hz = 100
        noise = _datagram(4, struct.pack('=ii', 8, 8), 1_000)
        sock = _Sock([noise] * (linux_events._QUEUE_LIMIT + 3))
        source._sock = sock
        events = source.poll()
        self.assertLessEqual(sock.reads, linux_events._QUEUE_LIMIT + 1)
        self.assertEqual([event.kind for event in events], ['lost'])

    def test_delayed_start_after_pid_reuse_keeps_the_new_run(self):
        source = linux_events.LinuxEventSource()
        source._boot = 0
        source._hz = 100
        packet = _datagram(1, struct.pack('=iiii', 1, 1, 8, 8), 1_000_000 * 1000)
        with patch.object(linux_events, '_started_us', return_value=2_000_000), \
                patch.object(linux_events, '_comm', return_value='new'), \
                patch.object(linux_events, '_ppid', return_value=1), \
                patch.object(linux_events, '_exe', return_value='/bin/new'), \
                patch.object(linux_events, '_proc_state', return_value='S'):
            parsed = parse_connector_datagram(packet, source._identify, boot=0)
        self.assertEqual(parsed[0].event_us, 1_000_000)
        bound = bind_process_runs(parsed, {8: 2_000_000})
        self.assertIsNone(bound[0].started_us)
        self.assertNotEqual(bound[0].name, 'new')
        live = ProcessFact(8, 2_000_000, 'new', '/bin/new', 1)
        kept = reconcile((live,), None, bound, 3)
        self.assertEqual(kept.facts, (live,))
        self.assertEqual(kept.changes, ())
