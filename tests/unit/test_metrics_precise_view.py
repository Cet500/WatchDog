"""Public metrics_latest_precise_v1 view and matching Python rows."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest, read_latest_precise
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.storage import connect_database

WALL = 1_700_000_000
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores',
        'temperature', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cpu]\nenabled = true\ninterval_seconds = 10\n'
    '[memory]\nenabled = false\n' + OFF
)
V1_LATEST = (
    'metric', 'target_id', 'display_path', 'observed_at', 'value', 'unit', 'reason', 'state')
PRECISE_LATEST = V1_LATEST + ('observed_at_us',)
V1_STAMP = '2023-11-14T22:13:20Z'


class PreciseViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self, name, layout='classic'):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path), layout=layout)
        self.addCleanup(store.close)
        return store

    def write_cpu(self, store, value, observed_at_us=None):
        store.commit_poll(
            'cpu', WALL, 10, WALL, (Observation('cpu.utilization', value, None),),
            observed_at_us=observed_at_us)

    def cpu_v1(self, path):
        return [item for item in read_latest(path) if item['metric'] == 'cpu.utilization'][0]

    def cpu_precise(self, path):
        return [item for item in read_latest_precise(path)
                if item['metric'] == 'cpu.utilization'][0]

    def sql_precise(self, path):
        conn = connect_database(path, readonly=True)
        try:
            return [dict(row) for row in conn.execute(
                'SELECT * FROM metrics_latest_precise_v1 ORDER BY metric, target_id')]
        finally:
            conn.close()

    def schema_names(self, path):
        conn = sqlite3.connect(path)
        try:
            views = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='view'")}
            columns = {row[1] for row in conn.execute('PRAGMA table_info(latest)')}
            return views, columns
        finally:
            conn.close()

    def test_sql_and_python_match_known_fractions_including_zero(self):
        cases = (
            ('zero', WALL * 1_000_000, '2023-11-14T22:13:20.000000Z'),
            ('seven', WALL * 1_000_000 + 7, '2023-11-14T22:13:20.000007Z'),
            ('last', WALL * 1_000_000 + 999_999, '2023-11-14T22:13:20.999999Z'),
        )
        for layout in ('classic', 'compact'):
            for name, micros, stamp in cases:
                with self.subTest(layout=layout, fraction=name):
                    store = self.open(f'{layout}-{name}', layout=layout)
                    path = store.config.storage.path
                    self.write_cpu(store, 12.5, observed_at_us=micros)
                    v1 = self.cpu_v1(path)
                    precise = self.cpu_precise(path)
                    sql_rows = self.sql_precise(path)
                    sql = [row for row in sql_rows if row['metric'] == 'cpu.utilization'][0]
                    self.assertEqual(tuple(v1), V1_LATEST)
                    self.assertEqual(v1['observed_at'], V1_STAMP)
                    self.assertEqual(tuple(precise), PRECISE_LATEST)
                    self.assertEqual(precise['observed_at'], stamp)
                    self.assertEqual(precise['observed_at_us'], micros)
                    self.assertEqual(precise['value'], v1['value'])
                    self.assertEqual(sql, precise)
                    self.assertEqual(sql_rows, read_latest_precise(path))
                    self.assertNotIn(
                        'observed_at_us',
                        [row['name'] for row in store.conn.execute(
                            'PRAGMA table_info(metrics_latest_v1)')])

    def test_unknown_and_invalid_fraction_keep_seconds_stamp(self):
        store = self.open('invalid')
        path = store.config.storage.path
        self.write_cpu(store, 4.5)
        unknown = self.cpu_precise(path)
        self.assertEqual(unknown['observed_at'], V1_STAMP)
        self.assertIsNone(unknown['observed_at_us'])
        self.assertEqual(self.cpu_v1(path)['observed_at'], V1_STAMP)
        store.close()
        conn = sqlite3.connect(path)
        conn.execute(
            'UPDATE latest SET observed_at_us=? WHERE metric=?',
            ((WALL + 3) * 1_000_000 + 7, 'cpu.utilization'))
        conn.commit()
        mismatch = self.cpu_precise(path)
        self.assertEqual(mismatch['observed_at'], V1_STAMP)
        self.assertIsNone(mismatch['observed_at_us'])
        conn.execute(
            'UPDATE latest SET observed_at_us=? WHERE metric=?',
            (WALL * 1_000_000 + 7.5, 'cpu.utilization'))
        conn.commit()
        stored = conn.execute(
            'SELECT typeof(observed_at_us) FROM latest WHERE metric=?',
            ('cpu.utilization',)).fetchone()[0]
        conn.close()
        self.assertEqual(stored, 'real')
        real = self.cpu_precise(path)
        sql = [row for row in self.sql_precise(path) if row['metric'] == 'cpu.utilization'][0]
        self.assertEqual(real['observed_at'], V1_STAMP)
        self.assertIsNone(real['observed_at_us'])
        self.assertEqual(sql, real)
        self.assertEqual(self.cpu_v1(path)['observed_at'], V1_STAMP)

    def test_old_database_without_column_and_view_reads_null_without_write(self):
        store = self.open('legacy')
        path = store.config.storage.path
        self.write_cpu(store, 7.0, observed_at_us=WALL * 1_000_000 + 7)
        store.close()
        conn = sqlite3.connect(path)
        conn.execute('DROP VIEW IF EXISTS metrics_latest_precise_v1')
        conn.execute('DROP TRIGGER IF EXISTS latest_observed_at_us_guard')
        conn.execute('ALTER TABLE latest DROP COLUMN observed_at_us')
        conn.commit()
        conn.close()
        before_views, before_columns = self.schema_names(path)
        precise = self.cpu_precise(path)
        after_views, after_columns = self.schema_names(path)
        self.assertNotIn('metrics_latest_precise_v1', before_views)
        self.assertNotIn('observed_at_us', before_columns)
        self.assertEqual(before_views, after_views)
        self.assertEqual(before_columns, after_columns)
        self.assertEqual(tuple(precise), PRECISE_LATEST)
        self.assertEqual(precise['value'], 7.0)
        self.assertEqual(precise['observed_at'], V1_STAMP)
        self.assertIsNone(precise['observed_at_us'])
        self.assertEqual(tuple(self.cpu_v1(path)), V1_LATEST)
        self.assertEqual(self.cpu_v1(path)['observed_at'], V1_STAMP)

    def test_view_is_read_only_and_reopen_keeps_v1(self):
        store = self.open('readonly')
        path = store.config.storage.path
        cfg = store.config
        self.write_cpu(store, 9.0, observed_at_us=WALL * 1_000_000)
        store.close()
        conn = sqlite3.connect(path)
        with self.assertRaises(sqlite3.Error):
            conn.execute(
                "UPDATE metrics_latest_precise_v1 SET value=1 WHERE metric='cpu.utilization'")
        conn.close()
        again = MetricsStore(cfg)
        self.addCleanup(again.close)
        views = [row[0] for row in again.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='view' "
            "AND name='metrics_latest_precise_v1'")]
        self.assertEqual(views, ['metrics_latest_precise_v1'])
        v1 = self.cpu_v1(path)
        precise = self.cpu_precise(path)
        self.assertEqual(tuple(v1), V1_LATEST)
        self.assertEqual(v1['observed_at'], V1_STAMP)
        self.assertEqual(precise['observed_at'], '2023-11-14T22:13:20.000000Z')
        self.assertEqual(self.sql_precise(path), read_latest_precise(path))
