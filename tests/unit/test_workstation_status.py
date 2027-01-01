import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / 'tools' / 'workstation'
from tools.workstation import workstation


DIFF = 'running with different settings, restart required'


class FakeProc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


class Harness:
    """In-process stand-in for kit workers. No OS processes are started."""

    def __init__(self, layout):
        self.layout = layout
        self.locks = {}
        self.spawned = []
        self.now = 0.0

    def spawn(self, argv, **kwargs):
        name = argv[argv.index('_worker') + 1]
        file_lock = workstation.FileLock(self.layout.lock_path(name))
        if not file_lock.acquire():
            return FakeProc(0)
        ready = workstation.FileLock(self.layout.ready_path(name))
        if not ready.acquire():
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
        ready.release()
        file_lock.release()

    def release_all(self):
        for pair in list(self.locks.values()):
            self._release_pair(pair)
        self.locks.clear()


class KitSignalTests(unittest.TestCase):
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
            patch.object(workstation.subprocess, 'Popen', side_effect=AssertionError('real process')),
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

    def start_ok(self):
        self.prepare()
        workstation.start(self.layout, self.runtime)
        self.assertEqual(self.harness.spawned, ['core', 'metrics'])

    def test_status_hides_replaced_sqlite_until_restart(self):
        self.start_ok()
        original = self.layout.config('core').read_text(encoding='utf-8')
        foreign = self.data / 'foreign-core.sqlite3'
        foreign.write_bytes(b'foreign-history')
        self.layout.config('core').write_text(
            original.replace('journal_path = "core.sqlite3"', 'journal_path = "foreign-core.sqlite3"'),
            encoding='utf-8')
        text = self.status_text()
        self.assertIn('core RUNNING', text)
        self.assertIn('metrics RUNNING', text)
        self.assertIn(DIFF, text)
        self.assertNotIn('foreign-core.sqlite3', text)
        self.assertNotIn('storage ', text)
        self.assertNotIn('journal=', text)
        self.assertEqual(foreign.read_bytes(), b'foreign-history')
        spawned = list(self.harness.spawned)
        with self.assertRaises(workstation.KitError) as raised:
            workstation.start(self.layout, self.runtime)
        self.assertIn('restart', str(raised.exception).lower())
        self.assertEqual(self.harness.spawned, spawned)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertTrue(workstation.collector_ready(self.layout, 'metrics'))
        self.assertFalse(self.layout.stop_path('core').is_file())
        workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))

    def test_status_does_not_adopt_substituted_project(self):
        self.start_ok()
        original = self.layout.config('core').read_text(encoding='utf-8')
        self.layout.config('core').write_text(
            original.replace('project_id = "workstation"', 'project_id = "substituted"'),
            encoding='utf-8')
        text = self.status_text()
        self.assertIn('core RUNNING', text)
        self.assertIn(DIFF, text)
        self.assertNotIn('substituted', text)
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.layout.config('core').write_text(original, encoding='utf-8')
        workstation.stop(self.layout, self.runtime)

    def test_unreadable_config_keeps_running_status_and_stop(self):
        self.start_ok()
        original = self.layout.config('metrics').read_text(encoding='utf-8')
        self.layout.config('metrics').write_text('this is not toml ===', encoding='utf-8')
        text = self.status_text()
        self.assertIn('core RUNNING', text)
        self.assertIn('metrics RUNNING', text)
        self.assertIn('config unavailable', text)
        self.assertIn(DIFF, text)
        self.assertNotIn('storage ', text)
        spawned = list(self.harness.spawned)
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertEqual(self.harness.spawned, spawned)
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(self.layout.stop_path('core').is_file())
        workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.active(self.layout, 'core'))
        self.layout.config('metrics').write_text(original, encoding='utf-8')

    def test_missing_config_while_running_does_not_look_stopped(self):
        self.start_ok()
        self.layout.config('core').unlink()
        self.layout.config('metrics').unlink()
        text = self.status_text()
        self.assertIn('config missing', text)
        self.assertIn('core RUNNING', text)
        self.assertIn('metrics RUNNING', text)
        self.assertIn('config unavailable', text)
        self.assertIn(DIFF, text)
        self.assertFalse(self.layout.config('core').exists())
        with self.assertRaises(workstation.KitError):
            workstation.start(self.layout, self.runtime)
        self.assertFalse(self.layout.config('core').exists())
        self.assertTrue(workstation.collector_ready(self.layout, 'core'))
        workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.collector_ready(self.layout, 'metrics'))

    def test_normal_status_marks_missing_observation_and_windows_inodes(self):
        self.prepare()
        text = self.status_text()
        self.assertIn('core STOPPED', text)
        self.assertIn('disk missing', text)
        self.assertNotIn(DIFF, text)
        self.assertIn('storage ', text)
        if os.name == 'nt':
            self.assertIn('inodes unsupported on Windows, not an error', text)

    def test_status_warns_when_observation_is_stale(self):
        self.prepare()
        snapshot = {
            'project_id': 'workstation',
            'journal_state': 'ready',
            'checks': [{
                'check_id': 'disk',
                'observation_state': 'stale',
                'last_result': {'status': 'ok', 'reason_code': 'disk_ok'},
            }],
        }
        with patch('watch_dog.reader.read_snapshot', return_value=snapshot):
            text = self.status_text()
        self.assertIn('disk stale ok disk_ok', text)
        self.assertIn('observation stale', text)
        self.assertNotIn('observation fresh', text)

    def test_status_marks_fresh_observation(self):
        self.prepare()
        snapshot = {
            'project_id': 'workstation',
            'journal_state': 'ready',
            'checks': [{
                'check_id': 'disk',
                'observation_state': 'fresh',
                'last_result': {'status': 'ok', 'reason_code': 'disk_ok'},
            }],
        }
        with patch('watch_dog.reader.read_snapshot', return_value=snapshot):
            text = self.status_text()
        self.assertIn('disk fresh ok disk_ok', text)
        self.assertIn('observation fresh', text)
        self.assertNotIn('observation stale', text)

    def test_ready_still_requires_held_ready_lock(self):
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
        text = self.status_text()
        self.assertIn('core RUNNING', text)
        self.assertIn(DIFF, text)

    def test_stop_works_after_toml_change_without_restart(self):
        self.start_ok()
        text = self.layout.config('metrics').read_text(encoding='utf-8')
        self.layout.config('metrics').write_text(
            text.replace('metrics.sqlite3', 'metrics-2.sqlite3'), encoding='utf-8')
        workstation.stop(self.layout, self.runtime)
        self.assertFalse(workstation.collector_ready(self.layout, 'core'))
        self.assertFalse(workstation.active(self.layout, 'metrics'))
        out = self.status_text()
        self.assertIn('core STOPPED', out)
        self.assertNotIn(DIFF, out)

    def test_source_keeps_ready_lock_and_skips_real_login_paths(self):
        source = (KIT / 'workstation.py').read_text(encoding='utf-8')
        self.assertIn('claim_ready', source)
        self.assertIn('collector_ready', source)
        self.assertIn(DIFF, source)
        self.assertNotIn('os.kill', source)
        self.assertNotIn('taskkill', source)
        readme = (KIT / 'README.md').read_text(encoding='utf-8')
        self.assertIn(DIFF, readme)
        self.assertIn('restart', readme)
        self.assertIn('inode', readme.lower())


if __name__ == '__main__':
    unittest.main()
