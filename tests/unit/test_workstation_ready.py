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
from watch_dog.lock import WriterLock


class FakeProc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


class Harness:
    def __init__(self, layout):
        self.layout = layout
        self.locks = {}
        self.spawned = []
        self.now = 0.0
        self.mode = 'ok'
        self.guard = threading.Lock()

    def spawn(self, argv, **kwargs):
        name = argv[argv.index('_worker') + 1]
        if self.mode == 'crash':
            return FakeProc(1)
        file_lock = workstation.FileLock(self.layout.lock_path(name))
        if not file_lock.acquire():
            return FakeProc(0)
        ready = workstation.FileLock(self.layout.ready_path(name))
        if not ready.acquire():
            file_lock.release()
            return FakeProc(1)
        with self.guard:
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
        ready.release()
        file_lock.release()

    def release_all(self):
        for pair in list(self.locks.values()):
            self._release_pair(pair)
        self.locks.clear()


def idle_core(config, stop, *, on_ready=None, **kwargs):
    from watch_dog.journal import Journal
    with WriterLock(config.journal_path), Journal(config):
        if on_ready is not None:
            on_ready()
        while not stop.wait(0.05):
            pass


def idle_metrics(config, stop, **kwargs):
    while not stop.wait(0.05):
        pass


class KitHybridTests(unittest.TestCase):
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
        self.workers = []
        self.addCleanup(self._stop_workers)

    def _stop_workers(self):
        for name in workstation.NAMES:
            workstation.request_stop(self.layout, name)
        for thread in self.workers:
            thread.join(2)

    def prepare(self):
        workstation.check(self.layout)

    def hold_sqlite(self, name):
        path = workstation.store_path(self.layout, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        holder = WriterLock(path)
        holder.__enter__()
        self.addCleanup(lambda: holder.__exit__(None, None, None))
        return holder

    def start_real_worker(self, name):
        thread = threading.Thread(target=workstation.run_worker, args=(self.layout, name), daemon=True)
        thread.start()
        self.workers.append(thread)
        return thread

    def wait_until(self, predicate, timeout=2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def test_source_uses_on_ready_without_monkeypatch(self):
        source = (KIT / 'workstation.py').read_text(encoding='utf-8')
        self.assertIn('on_ready', source)
        self.assertIn('run_daemon', source)
        self.assertIn('with MetricsStore(config) as store:', source)
        self.assertNotIn('ReadyJournal', source)
        self.assertNotIn('core_runner.Journal', source)
        self.assertNotIn('sqlite_lock_path', source)
        self.assertNotIn('watchdog-workstation.cmd', source)

    def test_settings_id_omits_passwords(self):
        self.prepare()
        cleaned = workstation.public_options({
            'path': 'C:\\', 'password': 'hidden-secret', 'password_env': 'WD_PASS',
        })
        self.assertEqual(cleaned, {'path': 'C:\\'})
        digest = workstation.settings_id(self.layout)
        self.assertEqual(len(digest), 64)
        self.assertNotIn('hidden-secret', digest)
        workstation.write_settings_id(self.layout, digest)
        saved = self.layout.settings_path().read_text(encoding='ascii')
        self.assertEqual(saved.strip(), digest)
        self.assertNotIn('password', saved.lower())
        self.assertNotIn('hidden-secret', saved)

    def test_real_core_ready_only_after_own_open(self):
        self.prepare()
        self.hold_sqlite('core')
        with patch('watch_dog.runner.run_daemon', side_effect=idle_core):
            thread = self.start_real_worker('core')
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'core'))

    def test_real_metrics_ready_only_after_store_open(self):
        self.prepare()
        self.hold_sqlite('metrics')
        with patch('watch_dog.metrics.__main__.run_metrics', side_effect=idle_metrics):
            thread = self.start_real_worker('metrics')
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(workstation.collector_ready(self.layout, 'metrics'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))

    def test_metrics_claims_ready_after_store_context(self):
        self.prepare()
        order = []
        real_store = __import__('watch_dog.metrics.storage', fromlist=['MetricsStore']).MetricsStore

        class TrackingStore(real_store):
            def __init__(self, config, **kwargs):
                super().__init__(config, **kwargs)
                order.append('open')

        original_claim = workstation.claim_ready

        def tracking_claim(ready):
            order.append('ready')
            return original_claim(ready)

        with patch('watch_dog.metrics.__main__.MetricsStore', TrackingStore), patch(
                'watch_dog.metrics.__main__.run_metrics', side_effect=idle_metrics), patch.object(
                workstation, 'claim_ready', tracking_claim):
            thread = self.start_real_worker('metrics')
            self.assertTrue(self.wait_until(lambda: workstation.collector_ready(self.layout, 'metrics')))
            workstation.request_stop(self.layout, 'metrics')
            thread.join(2)
        self.assertEqual(order[:2], ['open', 'ready'])

    def test_real_workers_ready_then_stop_and_crash_releases_ready(self):
        self.prepare()
        with patch('watch_dog.runner.run_daemon', side_effect=idle_core), patch(
                'watch_dog.metrics.__main__.run_metrics', side_effect=idle_metrics):
            core = self.start_real_worker('core')
            metrics = self.start_real_worker('metrics')
            self.assertTrue(self.wait_until(
                lambda: workstation.collector_ready(self.layout, 'core')
                and workstation.collector_ready(self.layout, 'metrics')))
            workstation.request_stop(self.layout, 'core')
            workstation.request_stop(self.layout, 'metrics')
            core.join(2)
            metrics.join(2)
        leftover = workstation.FileLock(self.layout.ready_path('core'))
        self.assertTrue(leftover.acquire())
        leftover.release()
        kit = workstation.FileLock(self.layout.lock_path('core'))
        self.assertTrue(kit.acquire())
        self.addCleanup(kit.release)
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))

    def test_both_collectors_fail_closes_only_own(self):
        self.prepare()
        self.harness.mode = 'crash'
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))
        self.assertEqual(self.harness.spawned, [])

    def test_partial_start_keeps_previously_running(self):
        self.prepare()
        workstation.start(self.layout, self.runtime)
        pair = self.harness.locks.pop('metrics')
        self.harness._release_pair(pair)
        self.harness.mode = 'crash'
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.collector_ready(self.layout, 'metrics'))
        workstation.stop(self.layout, self.runtime)

    def test_toml_path_change_asks_restart_without_stopping(self):
        self.prepare()
        workstation.start(self.layout, self.runtime)
        text = self.layout.config('core').read_text(encoding='utf-8')
        self.layout.config('core').write_text(
            text.replace('journal_path = "core.sqlite3"', 'journal_path = "core-2.sqlite3"'),
            encoding='utf-8')
        with self.assertRaises(workstation.KitError) as raised:
            workstation.start(self.layout, self.runtime)
        self.assertIn('restart', str(raised.exception).lower())
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertTrue(workstation.collector_ready(self.layout, 'metrics'))
        self.assertFalse(self.layout.stop_path('core').is_file())
        self.layout.config('core').write_text(text, encoding='utf-8')
        workstation.stop(self.layout, self.runtime)

    def test_login_does_not_delete_foreign_cmd_or_shortcut(self):
        legacy = self.startup / 'watchdog-workstation.cmd'
        legacy.write_text('keep-cmd\n', encoding='ascii')
        foreign = self.startup / workstation.LOGIN_NAME
        foreign.write_text('foreign-lnk', encoding='ascii')
        with patch.object(workstation, 'default_startup_dir', side_effect=AssertionError('real startup')):
            with redirect_stdout(io.StringIO()) as instructions:
                workstation.login_on(self.layout)
                workstation.login_off(self.layout)
            self.assertIn('login MANUAL', instructions.getvalue())
            self.assertIn('shell:startup' if not self.layout.startup else str(self.layout.startup),
                          instructions.getvalue())
        self.assertEqual(legacy.read_text(encoding='ascii'), 'keep-cmd\n')
        self.assertEqual(foreign.read_text(encoding='ascii'), 'foreign-lnk')


if __name__ == '__main__':
    unittest.main()
