import struct
import unittest

from watch_dog.processes.linux_events import (
    bind_process_runs, connector_mcast_message, parse_connector_datagram,
)
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.sources import ProcessFact, ProcessList


def fact(pid, started, name='proc', executable='/bin/proc'):
    return ProcessFact(pid, started, name, executable, 1)


def walk(processes, state='ok', detail=None):
    return ProcessList(state, tuple(processes), state == 'ok', detail)


class PresenceTests(unittest.TestCase):
    def test_start_during_the_walk_short_life_duplicate_and_image_change(self):
        seen = fact(7, 70, 'sleep')
        born = fact(8, 80, 'child')
        started = reconcile(
            (), walk((seen, born)),
            (KernelEvent('start', 8, 80, 8, 'child', '/bin/child', 7, at=50),), 60)
        self.assertEqual(sorted(item.fact.pid for item in started.changes if item.action == 'discovered'), [7, 8])
        child = next(item for item in started.changes if item.fact.pid == 8)
        self.assertEqual(child.observed_at, 50)
        again = reconcile(started.facts, None, (KernelEvent('start', 8, 80, 8, 'child', at=51),), 61)
        self.assertEqual(again.changes, ())
        renamed = reconcile(
            again.facts, None,
            (KernelEvent('exec', 8, 80, 8, 'worker', '/bin/worker', at=70),), 70)
        self.assertEqual([item.action for item in renamed.changes], ['updated'])
        self.assertEqual(renamed.changes[0].fact.name, 'worker')
        short = reconcile(
            (), walk(()),
            (
                KernelEvent('start', 9, 90, 9, 'brief', at=80),
                KernelEvent('exit', 9, 90, 9, at=81),
            ), 82)
        self.assertEqual([item.action for item in short.changes], ['discovered', 'absent'])
        self.assertEqual(short.facts, ())

    def test_threads_are_not_processes_and_a_late_exit_keeps_the_new_pid(self):
        old = fact(5, 100, 'old')
        new = fact(5, 200, 'new')
        result = reconcile(
            (old,), walk((new,)),
            (
                KernelEvent('start', 5, 200, 5, 'new', at=150),
                KernelEvent('exit', 5, 100, 5, at=140),
                KernelEvent('start', 5, 200, 9, thread=True, at=151),
                KernelEvent('exit', 6, 200, 5, at=152),
            ), 160)
        self.assertEqual({(item.pid, item.started_us) for item in result.facts}, {(5, 200)})
        self.assertEqual(
            [(item.action, item.fact.started_us) for item in result.changes],
            [('discovered', 200), ('absent', 100)])
        self.assertTrue(result.complete)

    def test_exit_without_start_time_does_not_choose_a_live_pid(self):
        old = fact(5, 100, 'old')
        new = fact(5, 2_000_000, 'new')
        kept = reconcile((new,), None, (KernelEvent('exit', 5, at=110),), 120)
        self.assertEqual(kept.facts, (new,))
        self.assertEqual(kept.changes, ())
        self.assertFalse(kept.complete)
        self.assertEqual(kept.detail, 'ambiguous_event')
        both = reconcile((old, new), None, (KernelEvent('exit', 5, at=210),), 220)
        self.assertEqual({item.started_us for item in both.facts}, {100, 2_000_000})
        self.assertFalse(both.complete)
        fresh = fact(111, 2_000_000, 'fresh')
        during_walk = reconcile((), walk((fresh,)), (KernelEvent('exit', 111, at=130),), 140)
        self.assertEqual(during_walk.facts, (fresh,))
        self.assertFalse(during_walk.complete)
        stranger = reconcile((new,), None, (KernelEvent('exit', 5, 1_000_000, 5, at=145),), 146)
        self.assertEqual(stranger.facts, (new,))
        self.assertEqual(stranger.changes, ())
        self.assertFalse(stranger.complete)
        self.assertEqual(stranger.detail, 'ambiguous_event')
        confirmed = reconcile(
            (old, new), None, (KernelEvent('exit', 5, 100, 5, at=150),), 160)
        self.assertEqual(confirmed.facts, (new,))
        self.assertEqual([(item.action, item.fact.started_us) for item in confirmed.changes], [('absent', 100)])
        self.assertTrue(confirmed.complete)
        again = reconcile(confirmed.facts, None, (KernelEvent('exit', 5, 100, 5, at=170),), 180)
        self.assertEqual(again.changes, ())
        self.assertEqual(again.facts, (new,))

    def test_a_run_without_proc_still_has_one_discovered_and_one_absent(self):
        missing = lambda kind, pid: (None, None, None, None)
        fork = parse_connector_datagram(
            _datagram(1, struct.pack('=iiii', 1, 1, 9, 9), 4_000_000), missing, boot=1_000)[0]
        executed = parse_connector_datagram(
            _datagram(2, struct.pack('=ii', 9, 9), 4_100_000), missing, boot=1_000)[0]
        exited = parse_connector_datagram(
            _datagram(0x80000000, struct.pack('=iiII', 9, 9, 0, 0), 4_200_000), missing, boot=1_000)[0]
        self.assertIsNone(fork.started_us)
        self.assertNotEqual(fork.event_us // 1_000_000, 90)
        runs = {}
        bound = bind_process_runs((fork, executed, exited), runs)
        self.assertEqual({event.started_us for event in bound}, {fork.event_us})
        self.assertEqual(runs, {})
        result = reconcile((), None, bound, 90)
        self.assertEqual([item.action for item in result.changes], ['discovered', 'absent'])
        self.assertEqual(result.facts, ())
        self.assertTrue(result.complete)
        walked = reconcile((fact(111, 2_000_000, 'py'),), walk((fact(111, 2_000_001, 'py'),)), (), 30)
        self.assertEqual([item.started_us for item in walked.facts], [2_000_000])
        self.assertEqual(walked.changes, ())
        self.assertTrue(walked.complete)
        opened = reconcile((), None, (KernelEvent('start', 111, 2_000_000, 111, 'py', at=10),), 11)
        joined = reconcile(opened.facts, walk((ProcessFact(111, 2_000_001, 'py'),)), (), 12)
        self.assertEqual([item.started_us for item in joined.facts], [2_000_000])
        self.assertEqual(joined.changes, ())
        closed = reconcile(joined.facts, None, (KernelEvent('exit', 111, 2_000_001, 111, at=13),), 14)
        self.assertEqual(closed.facts, ())
        self.assertEqual([item.action for item in closed.changes], ['absent'])
        self.assertEqual(closed.changes[0].fact.started_us, 2_000_000)
        apart = reconcile(
            (fact(111, 2_000_000, 'py'),), walk((fact(111, 2_001_000, 'other'),)), (), 40)
        self.assertEqual([item.started_us for item in apart.facts], [2_001_000])
        self.assertEqual(
            [(item.action, item.fact.started_us) for item in apart.changes],
            [('discovered', 2_001_000), ('absent', 2_000_000)])
        self.assertEqual(result.changes[0].observed_at, fork.event_us // 1_000_000)
        self.assertNotEqual(result.changes[0].observed_at, 90)
        self.assertEqual({item.fact.started_us for item in result.changes}, {fork.event_us})
        repeated = reconcile((), None, bound, 91)
        self.assertEqual([item.action for item in repeated.changes], ['discovered', 'absent'])
        self.assertEqual(
            {(item.action, item.fact.started_us, item.observed_at) for item in repeated.changes},
            {(item.action, item.fact.started_us, item.observed_at) for item in result.changes})

    def test_a_late_exit_does_not_take_the_new_run_from_the_adapter(self):
        new = ProcessFact(111, 2_000_000, 'new')
        runs = {111: 2_000_000}
        old_exit = KernelEvent('exit', 111, tgid=111, event_us=1_900_000)
        bound = bind_process_runs((old_exit,), runs)
        self.assertIsNone(bound[0].started_us)
        self.assertEqual(runs, {111: 2_000_000})
        kept = reconcile((new,), None, bound, 3)
        self.assertEqual(kept.facts, (new,))
        self.assertEqual(kept.changes, ())
        self.assertFalse(kept.complete)
        self.assertEqual(kept.detail, 'ambiguous_event')
        old_start = KernelEvent('start', 111, tgid=111, event_us=1_800_000)
        ignored = bind_process_runs((old_start,), runs)
        self.assertIsNone(ignored[0].started_us)
        self.assertEqual(runs, {111: 2_000_000})
        fresh_exit = KernelEvent('exit', 111, tgid=111, event_us=2_100_000)
        closed = bind_process_runs((fresh_exit,), runs)
        self.assertEqual(closed[0].started_us, 2_000_000)
        self.assertEqual(runs, {})
        gone = reconcile(kept.facts, None, closed, 4)
        self.assertEqual(gone.facts, ())
        self.assertEqual([item.action for item in gone.changes], ['absent'])
        self.assertEqual(gone.changes[0].fact.started_us, 2_000_000)

    def test_a_reused_zombie_start_does_not_close_the_new_pid(self):
        pid, new_start, old_exit = 111, 2_000_000, 1_900_000
        packet = _datagram(0x80000000, struct.pack('=iiII', pid, pid, 0, 0), old_exit * 1000)
        parsed = parse_connector_datagram(packet, lambda *_: (new_start, None, None, None), boot=0)
        self.assertEqual((parsed[0].started_us, parsed[0].event_us), (new_start, old_exit))
        runs = {pid: new_start}
        new = ProcessFact(pid, new_start, 'new')
        bound = bind_process_runs(parsed, runs)
        result = reconcile((new,), None, bound, 3)
        self.assertIsNone(bound[0].started_us)
        self.assertEqual(result.facts, (new,))
        self.assertEqual(result.changes, ())
        self.assertEqual(runs, {pid: new_start})
        later = _datagram(0x80000000, struct.pack('=iiII', pid, pid, 0, 0), (new_start + 1000) * 1000)
        confirmed = parse_connector_datagram(later, lambda *_: (new_start, None, None, None), boot=0)
        closed = bind_process_runs(confirmed, runs)
        self.assertEqual(closed[0].started_us, new_start)
        self.assertEqual(runs, {})
        gone = reconcile(result.facts, None, closed, 4)
        self.assertEqual(gone.facts, ())
        self.assertEqual([(item.action, item.fact.name) for item in gone.changes], [('absent', 'new')])

    def test_packets_for_one_pid_do_not_let_the_old_exit_change_the_new_run(self):
        pid, start_a, start_b = 111, 1_000_000, 2_000_000
        samples = (
            ('start', start_a, None),
            ('exec', 1_100_000, None),
            ('start', start_b, None),
            ('exit', 1_900_000, None),
            ('exit', 2_200_000, None),
        )
        zombie = (
            ('start', start_a, None),
            ('exec', 1_100_000, None),
            ('start', start_b, start_b),
            ('exit', 1_900_000, start_b),
            ('exit', 2_200_000, start_b),
        )
        for events in (samples, zombie):
            for duplicate in (False, True):
                one_by_one = self._fold_pid_packets(pid, events, together=False, duplicate=duplicate)
                together = self._fold_pid_packets(pid, events, together=True, duplicate=duplicate)
                for facts, changes, complete, runs in (one_by_one, together):
                    self.assertEqual([item.started_us for item in facts], [start_a])
                    self.assertEqual(
                        [(item.action, item.fact.started_us) for item in changes if item.action == 'absent'],
                        [('absent', start_b)])
                    self.assertEqual(runs, {})
                    self.assertFalse(complete)

    def _fold_pid_packets(self, pid, events, *, together, duplicate):
        built = []
        for kind, event_us, started in events:
            packet = _datagram(
                1 if kind == 'start' else 2 if kind == 'exec' else 0x80000000,
                struct.pack('=iiii', 1, 1, pid, pid) if kind == 'start' else struct.pack('=iiII', pid, pid, 0, 0),
                event_us * 1000)
            parsed = parse_connector_datagram(
                packet, lambda *_args, started=started: (started, 'proc', None, None), boot=0)
            built.extend(parsed)
            if duplicate and kind == 'exit' and event_us == 2_200_000:
                built.extend(parsed)
        runs = {}
        if together:
            bound = bind_process_runs(built, runs)
            result = reconcile((), None, bound, 3)
            return result.facts, result.changes, result.complete, runs
        current = ()
        changes = []
        complete = True
        for event in built:
            bound = bind_process_runs((event,), runs)
            result = reconcile(current, None, bound, 3)
            current = result.facts
            changes.extend(result.changes)
            complete = complete and result.complete
        return current, changes, complete, runs

    def test_a_partial_walk_does_not_confirm_absence(self):
        first, second = fact(1, 10, 'a'), fact(2, 20, 'b')
        result = reconcile((first, second), walk((first,), 'partial', 'timeout'), (), 30)
        self.assertFalse(result.complete)
        self.assertEqual({item.pid for item in result.facts}, {1, 2})
        self.assertEqual(result.changes, ())
        result = reconcile((first, second), walk((), 'unavailable', 'source_error'), (), 40)
        self.assertEqual({item.pid for item in result.facts}, {1, 2})
        self.assertEqual(result.changes, ())

    def test_connector_datagram_marks_threads_and_keeps_process_identity(self):
        def identity(kind, pid):
            self.assertEqual((kind, pid), ('start', 8))
            return 800, 'child', 1, '/bin/child'

        event = parse_connector_datagram(_datagram(1, struct.pack('=iiii', 1, 1, 8, 8)), identity)[0]
        self.assertEqual((event.kind, event.pid, event.started_us, event.thread), ('start', 8, 800, False))
        calls = []

        def unused(kind, pid):
            calls.append((kind, pid))
            return None, None, None, None

        thread = parse_connector_datagram(_datagram(1, struct.pack('=iiii', 1, 1, 9, 8)), unused)[0]
        self.assertTrue(thread.thread)
        self.assertEqual(calls, [])
        def exiting(kind, pid):
            self.assertEqual((kind, pid), ('exit', 8))
            return 800, 'child', 1, '/bin/child'

        exit_event = parse_connector_datagram(_datagram(0x80000000, struct.pack('=iiII', 8, 8, 0, 15)), exiting)[0]
        self.assertEqual((exit_event.kind, exit_event.pid, exit_event.started_us), ('exit', 8, 800))

    def test_connector_listen_names_the_process_group_and_ignore_differs(self):
        listen = connector_mcast_message(7, 1)
        ignore = connector_mcast_message(7, 2)
        self.assertEqual(struct.unpack_from('=IHHII', listen, 0)[4], 7)
        self.assertEqual(struct.unpack_from('=I', listen, 16)[0], 1)
        self.assertEqual(struct.unpack_from('=I', listen, 36)[0], 1)
        self.assertEqual(struct.unpack_from('=I', ignore, 36)[0], 2)
        self.assertNotEqual(listen, ignore)


def _datagram(what, payload, timestamp_ns=0):
    data = struct.pack('=IIQ', what, 0, timestamp_ns) + payload
    body = struct.pack('=IIIIHH', 1, 1, 0, 0, len(data), 0) + data
    header = struct.pack('=IHHII', 16 + len(body), 3, 0, 0, 1)
    return header + body


if __name__ == '__main__':
    unittest.main()
