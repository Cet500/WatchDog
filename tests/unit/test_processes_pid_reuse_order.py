"""Synthetic PID reuse, missing start, late EXIT, discarded events, bool clocks."""
import unittest

from watch_dog.processes.linux_events import bind_process_runs
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.sources import ProcessFact


def _fact(pid, started, name='synth'):
    return ProcessFact(pid, started, name)


class PidReuseOrderingTests(unittest.TestCase):
    def test_late_identified_start_or_exec_keeps_the_reused_run(self):
        pid, old, new = 31, 1_000_000, 2_000_000
        for kind in ('start', 'exec'):
            runs = {pid: new}
            event = KernelEvent(kind, pid, old, pid, 'old', '/bin/old', event_us=old + 10)
            bound = bind_process_runs((event,), runs)
            self.assertIsNone(bound[0].started_us, kind)
            self.assertIsNone(bound[0].name, kind)
            self.assertEqual(runs, {pid: new}, kind)

    def test_out_of_order_identified_exit_keeps_the_new_pid(self):
        pid, old, new = 32, 1_100_000, 2_100_000
        live = _fact(pid, new, 'new')
        late = KernelEvent('exit', pid, old, pid, 'old', event_us=old + 50)
        runs = {pid: new}
        bound = bind_process_runs((late,), runs)
        self.assertEqual(bound[0].started_us, old)
        self.assertEqual(runs, {pid: new})
        kept = reconcile((live,), None, bound, 11)
        self.assertEqual(kept.facts, (live,))
        self.assertEqual(kept.changes, ())
        self.assertFalse(kept.complete)
        self.assertEqual(kept.detail, 'ambiguous_event')
        ordered = reconcile(
            (_fact(pid, old, 'old'),), None,
            (KernelEvent('start', pid, new, pid, 'new'), late), 12)
        self.assertEqual([(item.pid, item.started_us) for item in ordered.facts], [(pid, new)])
        self.assertEqual(
            [(item.action, item.fact.started_us) for item in ordered.changes],
            [('discovered', new), ('absent', old)])

    def test_discarded_late_start_does_not_replace_the_live_run(self):
        pid, new = 33, 3_000_000
        live = _fact(pid, new, 'new')
        runs = {pid: new}
        late = KernelEvent('start', pid, new, pid, 'ghost', '/bin/ghost', event_us=2_000_000)
        bound = bind_process_runs((late,), runs)
        self.assertIsNone(bound[0].started_us)
        self.assertEqual(runs, {pid: new})
        kept = reconcile((live,), None, bound, 13)
        self.assertEqual(kept.facts, (live,))
        self.assertEqual(kept.changes, ())
        done = bind_process_runs((KernelEvent('exit', pid, tgid=pid, event_us=new + 100),), runs)
        self.assertEqual(done[0].started_us, new)
        gone = reconcile(kept.facts, None, done, 14)
        self.assertEqual(gone.facts, ())
        self.assertEqual([item.action for item in gone.changes], ['absent'])

    def test_missing_start_time_does_not_open_rename_or_guess_exit(self):
        live = _fact(34, 4_000_000, 'live')
        opened = reconcile((), None, (KernelEvent('start', 35, tgid=35, name='ghost'),), 15)
        self.assertEqual((opened.facts, opened.changes), ((), ()))
        renamed = reconcile((live,), None, (KernelEvent('exec', 34, tgid=34, name='other'),), 16)
        self.assertEqual((renamed.facts, renamed.changes), ((live,), ()))
        closed = reconcile((live,), None, (KernelEvent('exit', 34, tgid=34),), 17)
        self.assertEqual(closed.facts, (live,))
        self.assertFalse(closed.complete)
        self.assertEqual(closed.detail, 'ambiguous_event')

    def test_bool_is_not_a_pid_start_or_kernel_mark(self):
        live = _fact(1, 5_000_000, 'one')
        for event in (
            KernelEvent('start', True, 5_000_000, True, 'boolpid'),
            KernelEvent('start', 1, True, 1, 'boolstart'),
            KernelEvent('exec', 1, False, 1, 'boolstart'),
            KernelEvent('exit', 1, True, 1),
        ):
            with self.subTest(event=event):
                result = reconcile((live,), None, (event,), 18)
                self.assertEqual(result.facts, (live,))
                self.assertNotIn('absent', [item.action for item in result.changes])
        marked = reconcile(
            (), None, (KernelEvent('start', 37, 7_000_000, 37, 'tick', at=20, event_us=True),), 21)
        self.assertEqual(marked.changes[0].observed_at, 20)
        child = reconcile(
            (live,), None, (KernelEvent('start', 40, 5_000_100, 40, None, ppid=True),), 22)
        born = next(item.fact for item in child.changes if item.action == 'discovered')
        with self.subTest(case='bool-ppid'):
            self.assertNotEqual(born.name, 'one')
        runs = {}
        bound = bind_process_runs(
            (KernelEvent('start', 36, True, 36, 'bool', event_us=6_000_000),), runs)
        with self.subTest(case='bool-started-bind'):
            self.assertNotEqual(runs.get(36), True)
            self.assertIsNot(bound[0].started_us, True)
        skipped_runs = {}
        skipped = bind_process_runs(
            (KernelEvent('start', True, tgid=True, event_us=6_000_100),), skipped_runs)
        self.assertIs(skipped[0].pid, True)
        self.assertEqual(skipped_runs, {})


if __name__ == '__main__':
    unittest.main()
