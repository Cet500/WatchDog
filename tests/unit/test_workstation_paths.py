import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / 'tools' / 'workstation'
from tools.workstation import workstation


class WorkstationPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'clone'
        self.kit = self.repo / 'tools' / 'workstation'
        self.data = self.repo / 'data' / 'workstation'
        self.startup = self.root / 'startup'
        self.outside = self.root / 'outside-profile'
        self.kit.mkdir(parents=True)
        self.startup.mkdir()
        for name in ('core.toml', 'metrics.toml', 'workstation.py'):
            (self.kit / name).write_bytes((KIT / name).read_bytes())
        self.layout = workstation.Layout(
            repo=self.repo, kit=self.kit, data=self.data, startup=self.startup)
        self.runtime = workstation.Runtime()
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

    def rewrite(self, name, old, new):
        path = self.layout.config(name)
        text = path.read_text(encoding='utf-8')
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1), encoding='utf-8')

    def capture(self, action):
        out = io.StringIO()
        with redirect_stdout(out):
            result = action()
        return result, out.getvalue()

    def write_metrics_history(self, path, interval):
        path = Path(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            conn.execute("INSERT INTO metadata VALUES ('product_id', 'watch-dog-metrics')")
            conn.execute("INSERT INTO metadata VALUES ('schema_version', '1')")
            conn.execute(
                'CREATE TABLE series('
                'metric TEXT PRIMARY KEY, unit TEXT NOT NULL, '
                'interval_seconds INTEGER NOT NULL, profile TEXT NOT NULL)')
            conn.execute(
                'CREATE TABLE windows('
                'metric TEXT NOT NULL, target_id TEXT NOT NULL, '
                'bucket_start INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL, '
                'value_min REAL NOT NULL, value_max REAL NOT NULL, '
                'value_sum REAL NOT NULL, sample_count INTEGER NOT NULL, '
                'PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds))')
            conn.execute(
                'INSERT INTO series VALUES (?, ?, ?, ?)',
                ('cpu.utilization', 'percent', interval, '[[0, %d]]' % interval))
            conn.execute(
                'INSERT INTO windows VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                ('cpu.utilization', 'host', 0, interval, 1.0, 1.0, 1.0, 1))
            conn.commit()
        finally:
            conn.close()

    def forbid_outside_access(self, marker):
        opened = []
        real_connect = sqlite3.connect
        real_open = Path.open
        real_exists = Path.exists

        def touches(value):
            text = os.path.normcase(str(value))
            return os.path.normcase(marker) in text

        def guarded_connect(database, *args, **kwargs):
            if touches(database):
                opened.append(('sqlite', str(database)))
                raise AssertionError('foreign store opened')
            return real_connect(database, *args, **kwargs)

        def guarded_open(path_self, *args, **kwargs):
            if touches(path_self):
                opened.append(('open', str(path_self)))
                raise AssertionError('foreign path opened')
            return real_open(path_self, *args, **kwargs)

        def guarded_exists(path_self):
            if touches(path_self):
                opened.append(('exists', str(path_self)))
                raise AssertionError('foreign path probed')
            return real_exists(path_self)

        patches = [
            patch('sqlite3.connect', guarded_connect),
            patch.object(Path, 'open', guarded_open),
            patch.object(Path, 'exists', guarded_exists),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return opened

    def test_default_relative_stores_stay_in_profile_data(self):
        core, metrics = workstation.check(self.layout)
        self.assertEqual(core.journal_path, (self.data / 'core.sqlite3').resolve())
        self.assertEqual(metrics.storage.path, (self.data / 'metrics.sqlite3').resolve())
        self.assertTrue(workstation.store_inside_profile_data(core.journal_path, self.data))
        self.assertTrue(workstation.store_inside_profile_data(metrics.storage.path, self.data))

    def test_replaced_journal_path_outside_profile_is_refused(self):
        self.prepare()
        marker = 'stolen-core.sqlite3'
        self.rewrite(
            'core',
            'journal_path = "core.sqlite3"',
            'journal_path = ' + repr(str(self.outside / marker)))
        opened = self.forbid_outside_access(marker)
        with self.assertRaises(workstation.KitError):
            workstation.check(self.layout)
        self.assertEqual(opened, [])
        self.assertNotIn('outside-profile', os.listdir(self.root))

    def test_replaced_metrics_path_outside_profile_is_refused(self):
        self.prepare()
        marker = 'stolen-metrics.sqlite3'
        self.rewrite(
            'metrics',
            'path = "metrics.sqlite3"',
            'path = ' + repr(str(self.outside / marker)))
        opened = self.forbid_outside_access(marker)
        with self.assertRaises(workstation.KitError):
            workstation.check(self.layout)
        self.assertEqual(opened, [])
        self.assertNotIn('outside-profile', os.listdir(self.root))

    def test_parent_traversal_store_path_is_refused(self):
        self.prepare()
        marker = 'escaped-core.sqlite3'
        self.rewrite(
            'core',
            'journal_path = "core.sqlite3"',
            'journal_path = "../../../outside-profile/' + marker + '"')
        opened = self.forbid_outside_access(marker)
        with self.assertRaises(workstation.KitError):
            workstation.check(self.layout)
        self.assertEqual(opened, [])
        self.assertNotIn('outside-profile', os.listdir(self.root))

    def test_network_journal_and_metrics_paths_are_refused(self):
        self.prepare()
        self.rewrite(
            'core',
            'journal_path = "core.sqlite3"',
            'journal_path = "//station-share/stolen-core.sqlite3"')
        with self.assertRaises(workstation.KitError) as raised:
            workstation.check(self.layout)
        self.assertIn('Сетевой', str(raised.exception))
        self.rewrite(
            'core',
            'journal_path = "//station-share/stolen-core.sqlite3"',
            'journal_path = "core.sqlite3"')
        self.rewrite(
            'metrics',
            'path = "metrics.sqlite3"',
            'path = ' + repr('\\\\station-share\\stolen-metrics.sqlite3'))
        with self.assertRaises(workstation.KitError) as raised:
            workstation.check(self.layout)
        self.assertIn('Сетевой', str(raised.exception))

    def test_status_does_not_read_foreign_store(self):
        self.prepare()
        marker = 'stolen-core.sqlite3'
        self.rewrite(
            'core',
            'journal_path = "core.sqlite3"',
            'journal_path = ' + repr(str(self.outside / marker)))
        opened = self.forbid_outside_access(marker)
        with self.assertRaises(workstation.KitError):
            workstation.status(self.layout)
        self.assertEqual(opened, [])
        self.assertNotIn('outside-profile', os.listdir(self.root))

    def test_alternative_store_inside_profile_is_accepted(self):
        self.prepare()
        self.rewrite('core', 'journal_path = "core.sqlite3"', 'journal_path = "core-2.sqlite3"')
        self.rewrite('metrics', 'path = "metrics.sqlite3"', 'path = "metrics-2.sqlite3"')
        core, metrics = workstation.check(self.layout)
        self.assertEqual(core.journal_path.name, 'core-2.sqlite3')
        self.assertEqual(metrics.storage.path.name, 'metrics-2.sqlite3')
        self.assertTrue(workstation.store_inside_profile_data(core.journal_path, self.data))
        self.assertTrue(workstation.store_inside_profile_data(metrics.storage.path, self.data))

    def test_absolute_store_inside_profile_is_accepted(self):
        self.prepare()
        inside = self.data / 'core-abs.sqlite3'
        self.rewrite(
            'core',
            'journal_path = "core.sqlite3"',
            'journal_path = ' + repr(str(inside)))
        core, _metrics = workstation.check(self.layout)
        self.assertEqual(core.journal_path, inside.resolve())

    def test_update_allows_alternative_metrics_file_inside_profile_after_step_change(self):
        self.prepare()
        history = self.data / 'metrics.sqlite3'
        self.write_metrics_history(history, 30)
        before = history.read_bytes()
        self.rewrite('metrics', 'interval_seconds = 30', 'interval_seconds = 60')
        with redirect_stdout(io.StringIO()) as captured:
            with self.assertRaises(workstation.KitError):
                workstation.update(self.layout, self.runtime)
        self.assertIn('шагом', captured.getvalue())
        self.assertEqual(history.read_bytes(), before)
        self.rewrite('metrics', 'path = "metrics.sqlite3"', 'path = "metrics-2.sqlite3"')
        _core, metrics = workstation.check(self.layout)
        self.assertEqual(metrics.storage.path, (self.data / 'metrics-2.sqlite3').resolve())
        _result, text = self.capture(lambda: workstation.update(self.layout, self.runtime))
        self.assertIn('совместимы', text)
        self.assertEqual(history.read_bytes(), before)
        self.assertFalse((self.data / 'metrics-2.sqlite3').exists())

    def test_update_refuses_alternative_metrics_file_outside_profile_after_step_change(self):
        self.prepare()
        self.write_metrics_history(self.data / 'metrics.sqlite3', 30)
        self.rewrite('metrics', 'interval_seconds = 30', 'interval_seconds = 60')
        marker = 'metrics-outside.sqlite3'
        self.rewrite(
            'metrics',
            'path = "metrics.sqlite3"',
            'path = ' + repr(str(self.outside / marker)))
        opened = self.forbid_outside_access(marker)
        with self.assertRaises(workstation.KitError):
            workstation.update(self.layout, self.runtime)
        self.assertEqual(opened, [])
        self.assertNotIn('outside-profile', os.listdir(self.root))

    def test_cyrillic_profile_and_store_names_are_accepted(self):
        self.tmp.cleanup()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'профиль-станции'
        self.root.mkdir()
        self.repo = self.root / 'клон'
        self.kit = self.repo / 'tools' / 'workstation'
        self.data = self.repo / 'data' / 'workstation'
        self.startup = self.root / 'автозагрузка'
        self.outside = self.root / 'чужой-профиль'
        self.kit.mkdir(parents=True)
        self.startup.mkdir()
        for name in ('core.toml', 'metrics.toml', 'workstation.py'):
            (self.kit / name).write_bytes((KIT / name).read_bytes())
        self.layout = workstation.Layout(
            repo=self.repo, kit=self.kit, data=self.data, startup=self.startup)
        self.prepare()
        self.rewrite(
            'core',
            'journal_path = "core.sqlite3"',
            'journal_path = "журнал-ядра.sqlite3"')
        self.rewrite(
            'metrics',
            'path = "metrics.sqlite3"',
            'path = "метрики-станции.sqlite3"')
        core, metrics = workstation.check(self.layout)
        self.assertEqual(core.journal_path.name, 'журнал-ядра.sqlite3')
        self.assertEqual(metrics.storage.path.name, 'метрики-станции.sqlite3')
        self.assertTrue(workstation.store_inside_profile_data(core.journal_path, self.data))
        text = io.StringIO()
        with redirect_stdout(text):
            workstation.status(self.layout)
        printed = text.getvalue()
        self.assertIn('журнал-ядра.sqlite3', printed)
        self.assertIn('метрики-станции.sqlite3', printed)

    def test_cyrillic_alternative_metrics_file_inside_profile_after_step_change(self):
        self.prepare()
        history = self.data / 'metrics.sqlite3'
        self.write_metrics_history(history, 30)
        self.rewrite('metrics', 'interval_seconds = 30', 'interval_seconds = 60')
        with redirect_stdout(io.StringIO()) as captured:
            with self.assertRaises(workstation.KitError):
                workstation.update(self.layout, self.runtime)
        self.assertIn('шагом', captured.getvalue())
        self.rewrite(
            'metrics',
            'path = "metrics.sqlite3"',
            'path = "метрики-2.sqlite3"')
        _core, metrics = workstation.check(self.layout)
        self.assertEqual(metrics.storage.path.name, 'метрики-2.sqlite3')
        _result, text = self.capture(lambda: workstation.update(self.layout, self.runtime))
        self.assertIn('совместимы', text)


if __name__ == '__main__':
    unittest.main()
