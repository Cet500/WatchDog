import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / 'tools' / 'workstation'
from tools.workstation import workstation
from tests.unit.test_workstation_ready import FakeProc
from tests.unit.test_workstation_ready import Harness as ReadyHarness


class Harness:
    """In-process stand-in for kit workers. No OS processes are started."""

    def __init__(self, layout):
        self.layout = layout
        self.locks = {}
        self.spawned = []
        self.now = 0.0
        self.hold_ready = True
        self.fail_on = None
        self.probe_before_acquire = False

    def spawn(self, argv, **kwargs):
        name = argv[argv.index('_worker') + 1]
        if self.fail_on == name:
            raise OSError('second confirmation spawn failed')
        if self.probe_before_acquire:
            workstation.lock_held(self.layout.lock_path(name))
            workstation.lock_held(self.layout.ready_path(name))
        file_lock = workstation.FileLock(self.layout.lock_path(name))
        if not file_lock.acquire_retry():
            return FakeProc(0)
        ready = None
        if self.hold_ready:
            ready = workstation.FileLock(self.layout.ready_path(name))
            if not ready.acquire_retry():
                file_lock.release()
                return FakeProc(1)
        self.locks[name] = (file_lock, ready)
        self.spawned.append(name)
        return FakeProc()

    def sleep(self, seconds):
        self.now += seconds
        for name, pair in list(self.locks.items()):
            if self.layout.stop_path(name).is_file():
                self._release_pair(pair)
                del self.locks[name]

    def monotonic(self):
        return self.now

    def _release_pair(self, pair):
        file_lock, ready = pair
        if ready is not None:
            ready.release()
        file_lock.release()

    def release_all(self):
        for pair in list(self.locks.values()):
            self._release_pair(pair)
        self.locks.clear()


class StartupConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / 'clone'
        self.kit = self.repo / 'tools' / 'workstation'
        self.data = self.repo / 'data' / 'workstation'
        self.startup = root / 'startup'
        self.kit.mkdir(parents=True)
        self.startup.mkdir()
        for name in ('core.toml', 'metrics.toml', 'workstation.py'):
            (self.kit / name).write_bytes((KIT / name).read_bytes())
        self.layout = workstation.Layout(
            repo=self.repo, kit=self.kit, data=self.data, startup=self.startup)
        self.harness = Harness(self.layout)
        self.runtime = workstation.Runtime()
        self.runtime.spawn = self.harness.spawn
        self.runtime.sleep = self.harness.sleep
        self.runtime.monotonic = self.harness.monotonic
        self.runtime.start_wait = 0
        self.runtime.stop_wait = 1
        self.addCleanup(self.harness.release_all)
        self.patches = [
            patch.object(
                workstation, 'default_startup_dir',
                side_effect=AssertionError('real startup')),
            patch.object(
                workstation.subprocess, 'Popen',
                side_effect=AssertionError('real process')),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def prepare(self):
        workstation.check(self.layout)

    def status_text(self):
        out = io.StringIO()
        with redirect_stdout(out):
            workstation.status(self.layout)
        return out.getvalue()

    def test_lock_held_reports_free_and_held_without_leaving_lock(self):
        workstation.ensure_storage(self.layout)
        path = self.layout.lock_path('core')
        path.write_bytes(b'0')
        self.assertFalse(workstation.lock_held(path))
        holder = workstation.FileLock(path)
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        self.assertTrue(workstation.lock_held(path))
        holder.release()
        leftover = workstation.FileLock(path)
        self.assertTrue(leftover.acquire())
        leftover.release()

    def test_worker_retry_survives_brief_lock_held_probe(self):
        workstation.ensure_storage(self.layout)
        path = self.layout.lock_path('core')
        probe = workstation.FileLock(path)
        self.assertTrue(probe.acquire())
        worker = workstation.FileLock(path)
        outcome = []

        def run_worker_acquire():
            outcome.append(worker.acquire_retry())

        thread = threading.Thread(target=run_worker_acquire)
        thread.start()
        time.sleep(0.05)
        probe.release()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome, [True])
        self.addCleanup(worker.release)

    def test_claim_ready_retries_after_brief_ready_probe(self):
        workstation.ensure_storage(self.layout)
        path = self.layout.ready_path('core')
        probe = workstation.FileLock(path)
        self.assertTrue(probe.acquire())
        ready = workstation.FileLock(path)
        errors = []

        def claim():
            try:
                workstation.claim_ready(ready)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=claim)
        thread.start()
        time.sleep(0.05)
        probe.release()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNotNone(ready.file)
        self.addCleanup(ready.release)

    def test_claim_ready_raises_after_bounded_retries(self):
        workstation.ensure_storage(self.layout)
        path = self.layout.ready_path('metrics')
        holder = workstation.FileLock(path)
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        ready = workstation.FileLock(path)
        with patch.object(workstation.time, 'sleep', return_value=None):
            with self.assertRaises(workstation.KitError):
                workstation.claim_ready(ready)
        self.assertIsNone(ready.file)

    def test_status_marks_starting_collector_not_stopped(self):
        self.prepare()
        workstation.ensure_storage(self.layout)
        held = workstation.FileLock(self.layout.lock_path('core'))
        self.assertTrue(held.acquire())
        self.addCleanup(held.release)
        text = self.status_text()
        self.assertTrue(workstation.active(self.layout, 'core'))
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))
        self.assertIn('core STARTING', text)
        self.assertNotIn('core STOPPED', text)
        self.assertIn('metrics STOPPED', text)

    def test_status_marks_starting_when_config_missing(self):
        workstation.ensure_storage(self.layout)
        self.layout.config('core').unlink()
        self.layout.config('metrics').unlink()
        held = workstation.FileLock(self.layout.lock_path('metrics'))
        self.assertTrue(held.acquire())
        self.addCleanup(held.release)
        text = self.status_text()
        self.assertIn('config missing', text)
        self.assertIn('metrics STARTING', text)
        self.assertNotIn('metrics STOPPED', text)

    def test_failed_start_does_not_leave_unready_collector_running(self):
        self.prepare()
        self.harness.hold_ready = False
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.collector_ready(self.layout, 'metrics'))

    def test_partial_start_keeps_previously_running(self):
        self.prepare()
        workstation.start(self.layout, self.runtime)
        pair = self.harness.locks.pop('metrics')
        self.harness._release_pair(pair)
        self.harness.hold_ready = False
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))
        self.assertFalse(self.layout.stop_path('core').is_file())
        workstation.stop(self.layout, self.runtime)

    def test_second_spawn_exception_stops_only_new_collectors(self):
        self.prepare()
        workstation.start(self.layout, self.runtime)
        pair = self.harness.locks.pop('metrics')
        self.harness._release_pair(pair)
        self.harness.fail_on = 'metrics'
        with self.assertRaises(OSError):
            workstation.start(self.layout, self.runtime)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))
        self.assertFalse(self.layout.stop_path('core').is_file())
        workstation.stop(self.layout, self.runtime)

    def test_start_probe_before_acquire_still_reaches_ready(self):
        self.prepare()
        self.harness.probe_before_acquire = True
        workstation.start(self.layout, self.runtime)
        self.assertEqual(self.harness.spawned, ['core', 'metrics'])
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertTrue(workstation.collector_ready(self.layout, 'metrics'))
        text = self.status_text()
        self.assertIn('core RUNNING', text)
        self.assertIn('metrics RUNNING', text)
        workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core'))
        self.assertIn('core STOPPED', self.status_text())

    def test_stop_waits_until_collectors_release_locks(self):
        ready = ReadyHarness(self.layout)
        self.addCleanup(ready.release_all)
        self.runtime.spawn = ready.spawn
        self.runtime.sleep = ready.sleep
        self.runtime.monotonic = ready.monotonic
        self.prepare()
        workstation.start(self.layout, self.runtime)
        workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))
        leftover = workstation.FileLock(self.layout.lock_path('core'))
        self.assertTrue(leftover.acquire())
        leftover.release()

    def test_status_harness_ready_requires_held_ready_lock(self):
        self.prepare()
        workstation.ensure_storage(self.layout)
        leftover = self.layout.ready_path('core')
        leftover.write_bytes(b'0')
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))
        kit = workstation.FileLock(self.layout.lock_path('core'))
        self.assertTrue(kit.acquire())
        self.addCleanup(kit.release)
        ready = workstation.FileLock(self.layout.ready_path('core'))
        self.assertTrue(ready.acquire())
        self.addCleanup(ready.release)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertEqual(workstation.collector_status(self.layout, 'core'), 'RUNNING')


if __name__ == '__main__':
    unittest.main()
