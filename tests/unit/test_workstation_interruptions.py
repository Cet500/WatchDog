"""Independent workstation checks: interrupts, update, stages, unsafe dirs, moved copy."""
import io, json, shutil, sqlite3, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from tools.workstation import workstation
from watch_dog.metrics.config import effective_stages, load_metrics_config

KIT = Path(__file__).resolve().parents[2] / 'tools' / 'workstation'


class FakeProc:
    def poll(self):
        return None


class Harness:
    def __init__(self, layout):
        self.layout, self.locks, self.now = layout, {}, 0.0
        self.hold_ready, self.interrupt_sleep, self.release_on_sleep = True, False, True

    def spawn(self, argv, **kwargs):
        name = argv[argv.index('_worker') + 1]
        file_lock = workstation.FileLock(self.layout.lock_path(name))
        file_lock.acquire()
        ready = workstation.FileLock(self.layout.ready_path(name)) if self.hold_ready else None
        if ready is not None:
            ready.acquire()
        self.locks[name] = (file_lock, ready)
        return FakeProc()

    def sleep(self, seconds):
        self.now += seconds
        if self.release_on_sleep:
            for name, pair in list(self.locks.items()):
                if self.layout.stop_path(name).is_file():
                    pair[1] and pair[1].release(); pair[0].release(); del self.locks[name]
        if self.interrupt_sleep:
            self.interrupt_sleep = False
            raise KeyboardInterrupt

    def monotonic(self):
        return self.now

    def release_all(self):
        for file_lock, ready in list(self.locks.values()):
            ready and ready.release(); file_lock.release()
        self.locks.clear()


class WorkstationInterruptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo, self.startup = root / 'clone', root / 'startup'
        self.kit, self.data = self.repo / 'tools' / 'workstation', self.repo / 'data' / 'workstation'
        self.kit.mkdir(parents=True); self.startup.mkdir()
        for name in ('core.toml', 'metrics.toml', 'workstation.py'):
            (self.kit / name).write_bytes((KIT / name).read_bytes())
        self.layout = workstation.Layout(repo=self.repo, kit=self.kit, data=self.data, startup=self.startup)
        self.harness = Harness(self.layout)
        self.runtime = workstation.Runtime()
        self.runtime.spawn, self.runtime.sleep = self.harness.spawn, self.harness.sleep
        self.runtime.monotonic, self.runtime.start_wait, self.runtime.stop_wait = self.harness.monotonic, 0, 1
        self.addCleanup(self.harness.release_all)
        for item in (
            patch.object(workstation, 'default_startup_dir', side_effect=AssertionError('real startup')),
            patch.object(workstation.subprocess, 'Popen', side_effect=AssertionError('real process')),
        ):
            item.start(); self.addCleanup(item.stop)

    def rewrite(self, name, old, new):
        path = self.layout.config(name)
        path.write_text(path.read_text(encoding='utf-8').replace(old, new, 1), encoding='utf-8')

    def write_cpu_history(self):
        metrics = load_metrics_config(self.layout.config('metrics')); group = metrics.group('cpu')
        profile = json.dumps([[s.start_age_seconds, s.bucket_seconds]
                              for s in effective_stages(group.interval_seconds, metrics.storage.stages)])
        path = self.data / 'metrics.sqlite3'; conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "INSERT INTO metadata VALUES ('product_id','watch-dog-metrics');"
            "INSERT INTO metadata VALUES ('schema_version','1');"
            "CREATE TABLE series(metric TEXT PRIMARY KEY, unit TEXT NOT NULL, interval_seconds INTEGER NOT NULL, profile TEXT NOT NULL);"
            "CREATE TABLE windows(metric TEXT NOT NULL, target_id TEXT NOT NULL, bucket_start INTEGER NOT NULL,"
            " bucket_seconds INTEGER NOT NULL, value_min REAL NOT NULL, value_max REAL NOT NULL, value_sum REAL NOT NULL,"
            " sample_count INTEGER NOT NULL, PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds));")
        conn.execute('INSERT INTO series VALUES (?,?,?,?)', ('cpu.utilization', 'percent', group.interval_seconds, profile))
        conn.execute('INSERT INTO windows VALUES (?,?,?,?,?,?,?,?)',
                     ('cpu.utilization', 'host', 0, group.interval_seconds, 1, 1, 1, 1))
        conn.commit(); conn.close(); return path

    def test_start_keyboardinterrupt_releases_new_collectors(self):
        workstation.check(self.layout)
        self.harness.hold_ready, self.harness.interrupt_sleep, self.runtime.start_wait = False, True, 1
        with self.assertRaises(KeyboardInterrupt):
            workstation.start(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core') or workstation.active(self.layout, 'metrics'))

    def test_stop_keyboardinterrupt_reports_collectors_still_running(self):
        workstation.check(self.layout); workstation.start(self.layout, self.runtime)
        self.harness.release_on_sleep, self.harness.interrupt_sleep = False, True
        with self.assertRaises(workstation.KitError) as raised:
            workstation.stop(self.layout, self.runtime)
        self.assertIn('прервана', str(raised.exception))
        self.assertTrue(workstation.active(self.layout, 'core') and workstation.active(self.layout, 'metrics'))

    def test_stop_keyboardinterrupt_after_release_reraises(self):
        workstation.check(self.layout); workstation.start(self.layout, self.runtime)
        self.harness.interrupt_sleep = True
        with self.assertRaises(KeyboardInterrupt):
            workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core') or workstation.active(self.layout, 'metrics'))

    def test_interrupted_update_and_missing_configs_leave_files(self):
        with self.assertRaises(workstation.KitError) as missing:
            workstation.update(self.layout, self.runtime)
        self.assertIn('check', str(missing.exception))
        workstation.check(self.layout); history = self.write_cpu_history(); before = history.read_bytes()
        with patch.object(workstation, 'inspect_stores', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                workstation.update(self.layout, self.runtime)
        self.assertEqual(history.read_bytes(), before)

    def test_stages_change_blocks_update_without_stopping_collectors(self):
        workstation.check(self.layout); workstation.start(self.layout, self.runtime)
        history = self.write_cpu_history(); before = history.read_bytes(); workstation.check(self.layout)
        self.rewrite('metrics', 'retention_seconds = 2592000', 'retention_seconds = 2592000\nstages = []')
        with self.assertRaises(workstation.KitError):
            workstation.check(self.layout)
        with redirect_stdout(io.StringIO()) as captured:
            with self.assertRaises(workstation.KitError):
                workstation.update(self.layout, self.runtime)
        self.assertIn('шагом', captured.getvalue()); self.assertEqual(history.read_bytes(), before)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertTrue(workstation.collector_ready(self.layout, 'metrics'))
        workstation.stop(self.layout, self.runtime)

    def test_unsafe_data_file_store_root_and_file_url_are_refused(self):
        self.data.parent.mkdir(parents=True); self.data.write_bytes(b'not-a-dir')
        with self.assertRaises(workstation.KitError):
            workstation.check(self.layout)
        self.data.unlink(); workstation.check(self.layout)
        self.rewrite('core', 'journal_path = "core.sqlite3"', 'journal_path = "."')
        with self.assertRaises(workstation.KitError):
            workstation.check(self.layout)
        self.rewrite('core', 'journal_path = "."', 'journal_path = "file:core.sqlite3"')
        with self.assertRaises(workstation.KitError) as raised:
            workstation.check(self.layout)
        self.assertIn('Сетевой', str(raised.exception))

    def test_relocated_copy_keeps_stores_inside_new_data(self):
        workstation.check(self.layout); old_toml = (self.data / 'core.toml').read_bytes()
        moved_repo = Path(self.tmp.name) / 'moved'; shutil.copytree(self.repo, moved_repo)
        moved = workstation.Layout(repo=moved_repo, kit=moved_repo / 'tools' / 'workstation',
                                   data=moved_repo / 'data' / 'workstation', startup=self.startup)
        core, metrics = workstation.check(moved)
        self.assertTrue(workstation.store_inside_profile_data(core.journal_path, moved.data))
        self.assertTrue(workstation.store_inside_profile_data(metrics.storage.path, moved.data))
        self.assertNotEqual(workstation.settings_id(self.layout), workstation.settings_id(moved))
        self.assertEqual((self.data / 'core.toml').read_bytes(), old_toml)
        self.assertIn(str(moved_repo.resolve()), workstation.login_recipe(moved)['workdir'])
