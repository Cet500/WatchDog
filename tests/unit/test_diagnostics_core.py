"""Core daemon self-diagnostics: cycles, skips, write errors, exclusive writer."""
import inspect
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from watch_dog.config import load_config
from watch_dog.diagnostics import snapshot_path, read_diagnostics
from watch_dog.journal import Journal, JournalError
from watch_dog.lock import WriterLock
from watch_dog.model import ProbeResult
from watch_dog.runner import SLOT_SECONDS, run_daemon, run_once


class AutoClock:
    def __init__(self, limit):
        self.now = 0.0
        self.limit = limit

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        if stop.is_set():
            return 'stop'
        self.now += seconds
        if self.now > self.limit:
            stop.set()
            return 'stop'
        return 'due'


class ScriptClock:
    def __init__(self):
        self.now = 0.0
        self._waiting = threading.Event()
        self._release = threading.Event()
        self._consumed = threading.Event()

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        if stop.is_set():
            return 'stop'
        if done is not None and done.is_set():
            return 'done'
        self._waiting.set()
        try:
            while not self._release.wait(0.02):
                if stop.is_set():
                    return 'stop'
                if done is not None and done.is_set():
                    return 'done'
            self._release.clear()
            self._consumed.set()
            if stop.is_set():
                return 'stop'
            if done is not None and done.is_set():
                return 'done'
            return 'due'
        finally:
            self._waiting.clear()

    def wait_until_blocked(self):
        if not self._waiting.wait(3):
            raise AssertionError('scheduler is not waiting')

    def advance_to(self, when):
        self.wait_until_blocked()
        self.now = when
        self._release.set()
        if not self._consumed.wait(3):
            raise AssertionError('scheduler did not take the tick')
        self._consumed.clear()


class CoreDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def load(self, text, name='watch.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_config(path)

    def aligned(self, checks, name='slots.toml'):
        return self.load(
            'project_id="corestats"\njournal_path="history.sqlite3"\n'
            'interval_seconds=5\ngap_seconds=10\n' + checks,
            name,
        )

    def legacy(self, interval=60, name='legacy.toml'):
        return self.load(
            f'project_id="corestats-legacy"\njournal_path="legacy.sqlite3"\n'
            f'interval_seconds={interval}\ngap_seconds={interval * 2}\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\n',
            name,
        )

    def snapshot(self, cfg):
        return read_diagnostics(cfg.journal_path, 'core')

    def test_runner_api_and_run_once_stay_unchanged(self):
        params = inspect.signature(run_daemon).parameters
        self.assertEqual(
            list(params),
            ['config', 'stop', 'clock', 'execute', 'on_start', 'inline', 'on_ready'],
        )
        self.assertEqual(list(inspect.signature(run_once).parameters), ['config', 'timing'])
        cfg = self.aligned(
            '[[checks]]\nid="off"\nkind="disk"\npath="."\nenabled=false\ninterval_seconds=5\n'
        )
        results = run_once(cfg)
        self.assertEqual(results[0]['status'], 'disabled')
        self.assertEqual(self.snapshot(cfg)['state'], 'missing')
        self.assertFalse(snapshot_path(cfg.journal_path).exists())

    def test_slot_cycles_use_fake_clock_and_stop_cleanly(self):
        cfg = self.aligned('[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n')
        clock = AutoClock(10)
        stop = threading.Event()
        started = []
        run_daemon(
            cfg, stop, clock=clock, inline=True,
            execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            on_start=lambda spec, when: started.append(when),
        )
        self.assertEqual(started, [0.0, 5.0, 10.0])
        snap = self.snapshot(cfg)
        self.assertEqual(snap['schema'], 'watch_dog.diagnostics.v1')
        self.assertEqual(snap['collector'], 'core')
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['cycles'], 3)
        self.assertEqual(snap['skipped_intervals'], 0)
        self.assertEqual(snap['write_errors'], 0)
        self.assertIsNotNone(snap['duration_ms']['last'])
        self.assertGreaterEqual(snap['duration_ms']['last'], 0)
        self.assertLess(snap['duration_ms']['last'], SLOT_SECONDS * 1000)
        self.assertEqual(snap['writer']['pid'], os.getpid())

    def test_late_slot_counts_fully_skipped_ticks_not_queue_waits(self):
        cfg = self.aligned(
            '[[checks]]\nid="hold"\nkind="disk"\npath="."\ninterval_seconds=5\n'
            '[[checks]]\nid="later"\nkind="disk"\npath="."\ninterval_seconds=5\n'
        )
        clock = AutoClock(0)
        stop = threading.Event()

        def jump_after_first(spec, when):
            if when == 0.0 and clock.now == 0.0:
                clock.now = 17.0

        run_daemon(
            cfg, stop, clock=clock, inline=True,
            execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            on_start=jump_after_first,
        )
        snap = self.snapshot(cfg)
        self.assertEqual(snap['state'], 'stopped')
        self.assertGreaterEqual(snap['cycles'], 2)
        self.assertEqual(snap['skipped_intervals'], 2)
        self.assertEqual(snap['write_errors'], 0)

        queued = self.aligned(
            '\n'.join(
                f'[[checks]]\nid="b{index}"\nkind="disk"\npath="."\ninterval_seconds=3600\n'
                for index in range(4)
            ) + '[[checks]]\nid="later"\nkind="disk"\npath="."\ninterval_seconds=5\n',
            'queue.toml',
        )
        qclock = ScriptClock()
        qstop = threading.Event()
        release = threading.Event()
        started = []

        def execute(spec, stop_flag):
            if spec.id.startswith('b'):
                release.wait(3)
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        thread = threading.Thread(
            target=run_daemon,
            args=(queued, qstop),
            kwargs={
                'clock': qclock,
                'execute': execute,
                'on_start': lambda spec, when: started.append(spec.id),
            },
        )
        thread.start()
        self.addCleanup(lambda: (qstop.set(), release.set(), qclock._release.set(), thread.join(3)))
        qclock.wait_until_blocked()
        qclock.advance_to(5)
        qclock.wait_until_blocked()
        self.assertNotIn('later', started)
        qstop.set()
        release.set()
        qclock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        queued_snap = self.snapshot(queued)
        self.assertEqual(queued_snap['state'], 'stopped')
        self.assertEqual(queued_snap['skipped_intervals'], 0)
        self.assertEqual(queued_snap['write_errors'], 0)
        self.assertGreaterEqual(queued_snap['cycles'], 2)

    def test_legacy_pass_excludes_sleep_and_counts_whole_interval_skips(self):
        cfg = self.legacy(60)
        stop = threading.Event()
        mono = {'now': 100.0}

        def monotonic():
            return mono['now']

        def execute_pass(*_args, **_kwargs):
            mono['now'] = 100.25
            return ProbeResult('ok', 'up', ''), 3

        waits = []

        def fake_wait(seconds):
            waits.append(seconds)
            stop.set()
            return True

        with mock.patch('watch_dog.runner.time.monotonic', monotonic), mock.patch(
            'watch_dog.runner.run_check', side_effect=execute_pass,
        ), mock.patch.object(stop, 'wait', fake_wait):
            run_daemon(cfg, stop)
        snap = self.snapshot(cfg)
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['cycles'], 1)
        self.assertEqual(snap['skipped_intervals'], 0)
        self.assertAlmostEqual(snap['duration_ms']['last'], 250.0, places=3)
        self.assertTrue(waits)
        self.assertGreater(waits[0], 1)

        slow = self.legacy(60, 'slow.toml')
        slow_stop = threading.Event()
        slow_mono = {'now': 0.0}

        def slow_monotonic():
            return slow_mono['now']

        def slow_check(*_args, **_kwargs):
            slow_mono['now'] = 130.0
            return ProbeResult('ok', 'up', ''), 3

        def slow_wait(_seconds):
            slow_stop.set()
            return True

        with mock.patch('watch_dog.runner.time.monotonic', slow_monotonic), mock.patch(
            'watch_dog.runner.run_check', side_effect=slow_check,
        ), mock.patch.object(slow_stop, 'wait', slow_wait):
            run_daemon(slow, slow_stop)
        slow_snap = self.snapshot(slow)
        self.assertEqual(slow_snap['cycles'], 1)
        self.assertEqual(slow_snap['skipped_intervals'], 1)
        self.assertEqual(slow_snap['write_errors'], 0)

    def test_slow_sequential_pass_stays_fresh_between_probes(self):
        from datetime import datetime, timedelta, timezone

        cfg = self.aligned(''.join(
            f'[[checks]]\nid="disk{i}"\nkind="disk"\npath="."\n' for i in range(7)
        ))
        self.assertFalse(cfg.aligned_schedule)
        stop = threading.Event()
        start = datetime(2026, 12, 31, tzinfo=timezone.utc)
        seen = []

        def advance(spec, _stop):
            snap = self.snapshot(cfg)
            seen.append((spec.id, snap['state'], snap['cycles']))
            return ProbeResult('ok', 'up', ''), 35000

        def elapsed():
            return 35 * len(seen)

        with (
            mock.patch('watch_dog.runner.run_check', side_effect=advance),
            mock.patch('watch_dog.diagnostics._utc_now',
                       lambda: start + timedelta(seconds=elapsed())),
            mock.patch('watch_dog.runner.time.monotonic', elapsed),
            mock.patch.object(stop, 'wait', lambda _: stop.set()),
        ):
            run_daemon(cfg, stop)
            final = self.snapshot(cfg)

        self.assertEqual(seen, [(f'disk{i}', 'fresh', 0) for i in range(7)])
        self.assertEqual((final['state'], final['cycles']), ('stopped', 1))
        self.assertEqual(final['duration_ms']['last'], 245_000)

    def test_legacy_long_interval_heartbeats_without_extra_probes(self):
        cfg = self.legacy(300, 'long.toml')
        stop = threading.Event()
        probes = []
        beats = []
        waits = []
        original_heartbeat = __import__('watch_dog.diagnostics', fromlist=['Diagnostics']).Diagnostics.heartbeat

        def heartbeat(diag):
            beats.append(diag.collector)
            return original_heartbeat(diag)

        def fake_wait(seconds):
            waits.append(seconds)
            if len(waits) >= 3:
                stop.set()
                return True
            return False

        def tracked(spec, _stop):
            probes.append(spec.id)
            return ProbeResult('ok', 'up', ''), 1

        with mock.patch(
            'watch_dog.runner.run_check', side_effect=tracked,
        ), mock.patch.object(stop, 'wait', fake_wait), mock.patch(
            'watch_dog.diagnostics.Diagnostics.heartbeat', heartbeat,
        ):
            run_daemon(cfg, stop)
        self.assertEqual(probes, ['disk'])
        self.assertGreaterEqual(len(beats), 2)
        self.assertTrue(all(item <= 60.0 for item in waits))
        snap = self.snapshot(cfg)
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['cycles'], 1)
        self.assertEqual(snap['skipped_intervals'], 0)

    def test_journal_write_errors_are_counted_and_probe_errors_are_not(self):
        cfg = self.aligned('[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n')
        stop = threading.Event()
        clock = AutoClock(0)

        def boom(*_args, **_kwargs):
            raise JournalError('cannot write journal')

        with mock.patch.object(Journal, 'record', boom):
            with self.assertRaises(JournalError):
                run_daemon(
                    cfg, stop, clock=clock, inline=True,
                    execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                )
        snap = self.snapshot(cfg)
        self.assertEqual(snap['state'], 'error')
        self.assertGreaterEqual(snap['write_errors'], 1)

        probe_cfg = self.aligned(
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n',
            'probe.toml',
        )
        probe_stop = threading.Event()
        probe_clock = AutoClock(0)

        def explode(_spec, _stop):
            raise RuntimeError('probe exploded')

        run_daemon(probe_cfg, probe_stop, clock=probe_clock, inline=True, execute=explode)
        probe_snap = self.snapshot(probe_cfg)
        self.assertEqual(probe_snap['state'], 'stopped')
        self.assertEqual(probe_snap['write_errors'], 0)
        self.assertGreaterEqual(probe_snap['cycles'], 1)

    def test_reap_and_shutdown_write_errors_are_counted(self):
        cfg = self.aligned('[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n')
        clock = ScriptClock()
        stop = threading.Event()
        started = threading.Event()
        def wrapped(journal, spec, result, at, duration_ms, *, commit=True):
            raise JournalError('cannot write journal')

        def execute(spec, stop_flag):
            started.set()
            if stop_flag.is_set():
                return ProbeResult('unknown', 'interrupted', ''), None
            return ProbeResult('ok', 'up', ''), 1

        errors = []

        def run_reap():
            try:
                run_daemon(cfg, stop, clock=clock, execute=execute)
            except JournalError as exc:
                errors.append(exc)

        with mock.patch.object(Journal, 'record', wrapped):
            thread = threading.Thread(target=run_reap)
            thread.start()
            self.addCleanup(lambda: (stop.set(), clock._release.set(), thread.join(3)))
            self.assertTrue(started.wait(3))
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(errors)
        snap = self.snapshot(cfg)
        self.assertEqual(snap['state'], 'error')
        self.assertGreaterEqual(snap['write_errors'], 1)

        shut = self.aligned(
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n',
            'shutdown.toml',
        )
        sclock = ScriptClock()
        sstop = threading.Event()
        hold = threading.Event()
        running = threading.Event()
        original = Journal.record

        def shut_record(journal, spec, result, at, duration_ms, *, commit=True):
            if sstop.is_set():
                raise JournalError('cannot write journal')
            return original(journal, spec, result, at, duration_ms, commit=commit)

        def hold_execute(spec, stop_flag):
            running.set()
            hold.wait(3)
            return ProbeResult('ok', 'up', ''), 1

        shut_errors = []

        def run_shutdown():
            try:
                run_daemon(shut, sstop, clock=sclock, execute=hold_execute)
            except JournalError as exc:
                shut_errors.append(exc)

        with mock.patch.object(Journal, 'record', shut_record):
            worker = threading.Thread(target=run_shutdown)
            worker.start()
            self.addCleanup(lambda: (sstop.set(), hold.set(), sclock._release.set(), worker.join(3)))
            self.assertTrue(running.wait(3))
            sclock.wait_until_blocked()
            sstop.set()
            hold.set()
            sclock._release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(shut_errors)
        shut_snap = self.snapshot(shut)
        self.assertEqual(shut_snap['state'], 'error')
        self.assertGreaterEqual(shut_snap['write_errors'], 1)

    def test_second_writer_cannot_take_the_journal_or_diagnostics(self):
        cfg = self.aligned('[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n')
        clock = ScriptClock()
        stop = threading.Event()
        ready = threading.Event()
        thread = threading.Thread(
            target=run_daemon,
            args=(cfg, stop),
            kwargs={
                'clock': clock,
                'inline': True,
                'execute': lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
                'on_ready': ready.set,
            },
        )
        thread.start()
        self.addCleanup(lambda: (stop.set(), clock._release.set(), thread.join(3)))
        self.assertTrue(ready.wait(3))
        clock.wait_until_blocked()
        first = self.snapshot(cfg)
        self.assertIn(first['state'], ('fresh', 'stale'))
        with self.assertRaises(JournalError):
            run_daemon(
                cfg, threading.Event(), clock=AutoClock(0), inline=True,
                execute=lambda spec, _stop: (ProbeResult('ok', 'up', ''), 1),
            )
        with self.assertRaises(JournalError):
            with WriterLock(cfg.journal_path):
                pass
        second = self.snapshot(cfg)
        self.assertEqual(second['writer']['pid'], first['writer']['pid'])
        self.assertEqual(second['writer']['started_at'], first['writer']['started_at'])
        stop.set()
        clock._release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.snapshot(cfg)['state'], 'stopped')

    def test_daemon_exception_publishes_error(self):
        cfg = self.aligned('[[checks]]\nid="disk"\nkind="disk"\npath="."\ninterval_seconds=5\n')

        def fail():
            raise RuntimeError('ready failed')

        with self.assertRaises(RuntimeError):
            run_daemon(cfg, threading.Event(), on_ready=fail)
        self.assertEqual(self.snapshot(cfg)['state'], 'error')
