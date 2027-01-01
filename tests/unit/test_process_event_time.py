"""Bind contracts for event_us types at the bind_process_runs input."""
import unittest

from watch_dog.processes.linux_events import bind_process_runs
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.sources import ProcessFact


_BAD_MARKS = (0, False, True, None, -1, 1.5, '2000000', b'1')


def _fact(pid, started):
    return ProcessFact(pid, started, 'synth')


class BindEventUsTypeTests(unittest.TestCase):
    def test_unknown_exit_with_unusable_mark_keeps_remembered_run(self):
        pid, start = 21, 2_000_000
        live = _fact(pid, start)
        for mark in _BAD_MARKS:
            runs = {pid: start}
            bound = bind_process_runs(
                (KernelEvent('exit', pid, tgid=pid, event_us=mark),), runs)
            self.assertIsNone(bound[0].started_us, mark)
            self.assertEqual(runs, {pid: start}, mark)
            kept = reconcile((live,), None, bound, 40)
            self.assertEqual(kept.facts, (live,), mark)
            self.assertEqual(kept.changes, (), mark)
            self.assertFalse(kept.complete, mark)
            self.assertEqual(kept.detail, 'ambiguous_event', mark)

    def test_unknown_exec_with_unusable_mark_does_not_take_remembered_start(self):
        pid, start = 22, 3_000_000
        for mark in _BAD_MARKS:
            runs = {pid: start}
            bound = bind_process_runs(
                (KernelEvent('exec', pid, tgid=pid, event_us=mark),), runs)
            self.assertIsNone(bound[0].started_us, mark)
            self.assertEqual(runs, {pid: start}, mark)

    def test_start_with_unusable_mark_does_not_invent_identity(self):
        pid = 23
        for mark in _BAD_MARKS:
            runs = {}
            bound = bind_process_runs(
                (KernelEvent('start', pid, tgid=pid, event_us=mark),), runs)
            self.assertIsNone(bound[0].started_us, mark)
            self.assertEqual(runs, {}, mark)

    def test_zero_or_bool_mark_does_not_bind_when_remembered_start_is_not_later(self):
        for mark, remembered in ((0, 0), (False, 0), (True, 1), (True, True)):
            runs = {24: remembered}
            bound = bind_process_runs(
                (KernelEvent('exit', 24, tgid=24, event_us=mark),), runs)
            self.assertIsNone(bound[0].started_us, (mark, remembered))
            self.assertEqual(runs, {24: remembered}, (mark, remembered))

    def test_unusable_mark_does_not_strip_an_identified_exit(self):
        pid, start = 25, 4_000_000
        for mark in (0, False, True, -1):
            runs = {pid: start}
            event = KernelEvent(
                'exit', pid, start, pid, 'synth', '/bin/synth', event_us=mark)
            bound = bind_process_runs((event,), runs)
            self.assertEqual(bound[0].started_us, start, mark)
            self.assertEqual(bound[0].name, 'synth', mark)
            self.assertEqual(runs, {}, mark)
            gone = reconcile((_fact(pid, start),), None, bound, 41)
            self.assertEqual(gone.facts, (), mark)
            self.assertEqual([item.action for item in gone.changes], ['absent'], mark)

    def test_positive_int_mark_still_binds_the_same_run(self):
        pid, start = 26, 5_000_000
        runs = {}
        born = KernelEvent('start', pid, tgid=pid, event_us=start)
        done = KernelEvent('exit', pid, tgid=pid, event_us=start + 100)
        filled = bind_process_runs((born, done), runs)
        self.assertEqual([event.started_us for event in filled], [start, start])
        self.assertEqual(runs, {})
        gone = reconcile((), None, filled, 42)
        self.assertEqual([item.action for item in gone.changes], ['discovered', 'absent'])
        self.assertEqual(gone.facts, ())
        self.assertTrue(gone.complete)

    def test_older_positive_mark_still_leaves_the_new_run(self):
        pid, new_start = 27, 6_000_000
        runs = {pid: new_start}
        bound = bind_process_runs(
            (KernelEvent('exit', pid, tgid=pid, event_us=new_start - 1000),), runs)
        self.assertIsNone(bound[0].started_us)
        self.assertEqual(runs, {pid: new_start})
        kept = reconcile((_fact(pid, new_start),), None, bound, 43)
        self.assertEqual(kept.facts, (_fact(pid, new_start),))
        self.assertEqual(kept.detail, 'ambiguous_event')


if __name__ == '__main__':
    unittest.main()
