"""Public history fallback when the internal windows table is absent."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStore


CPU = '''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''


def _public_history_file(path, rows, windows_sql=None):
    conn = sqlite3.connect(path)
    try:
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', ?)", (PRODUCT_ID,))
        conn.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        if windows_sql is not None:
            conn.execute(windows_sql)
        conn.execute(
            '''CREATE TABLE metrics_history_v1(
                   metric TEXT, target_id TEXT, bucket_start INTEGER, bucket_end INTEGER,
                   bucket_seconds INTEGER, bucket_start_utc TEXT, bucket_end_utc TEXT,
                   min REAL, max REAL, sum REAL, count INTEGER, average REAL)''')
        conn.executemany(
            '''INSERT INTO metrics_history_v1(
                   metric, target_id, bucket_start, bucket_end, bucket_seconds,
                   bucket_start_utc, bucket_end_utc, min, max, sum, count, average)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            rows)
        conn.commit()
    finally:
        conn.close()


class PublicHistoryFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_history_without_windows_table_reads_the_public_view(self):
        path = self.root / 'public.sqlite3'
        rows = (
            ('cpu.utilization', 'disk-like-c', 0, 10, 10, 't0', 't1', 3.0, 3.0, 3.0, 1, 3.0),
            ('cpu.utilization', 'disk-like-a', 0, 10, 10, 't0', 't1', 1.0, 1.0, 1.0, 1, 1.0),
            ('cpu.utilization', 'disk-like-b', 10, 20, 10, 't1', 't2', 2.0, 2.0, 2.0, 1, 2.0),
        )
        _public_history_file(path, rows)
        found = read_history(path, 'cpu.utilization')
        self.assertEqual([row['bucket_start'] for row in found], [0, 0, 10])
        self.assertEqual(
            {(row['target_id'], row['max']) for row in found},
            {('disk-like-c', 3.0), ('disk-like-a', 1.0), ('disk-like-b', 2.0)})
        limited = read_history(path, 'cpu.utilization', limit=2)
        self.assertEqual(len(limited), 2)
        self.assertTrue(all(row['bucket_start'] == 0 for row in limited))
        targeted = read_history(path, 'cpu.utilization', 'disk-like-a')
        self.assertEqual([row['max'] for row in targeted], [1.0])

    def test_foreign_windows_table_still_reads_the_public_history(self):
        path = self.root / 'foreign-windows.sqlite3'
        rows = (
            ('cpu.utilization', 'host', 0, 10, 10, 't0', 't1', 4.0, 4.0, 4.0, 1, 4.0),
            ('cpu.utilization', 'host', 10, 20, 10, 't1', 't2', 5.0, 5.0, 5.0, 1, 5.0),
        )
        _public_history_file(path, rows, 'CREATE TABLE windows(id INTEGER PRIMARY KEY, note TEXT)')
        found = [row['bucket_start'] for row in read_history(path, 'cpu.utilization', 'host')]
        self.assertEqual(found, [0, 10])
        self.assertEqual(
            [row['max'] for row in read_history(path, 'cpu.utilization')],
            [4.0, 5.0])

    def test_watchdog_windows_table_keeps_target_history_on_the_view(self):
        config_path = self.root / 'watch-dog-metrics.toml'
        config_path.write_text(CPU, encoding='utf-8')
        store = MetricsStore(load_metrics_config(config_path))
        self.addCleanup(store.close)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        history = read_history(store.config.storage.path, 'cpu.utilization', 'host')
        self.assertEqual([row['max'] for row in history], [1, 2])
        public = sqlite3.connect(store.config.storage.path)
        try:
            expected = [
                tuple(row) for row in public.execute(
                    '''SELECT bucket_start, bucket_seconds, max FROM metrics_history_v1
                       WHERE metric=? AND target_id=?
                       ORDER BY bucket_start, bucket_seconds''',
                    ('cpu.utilization', 'host'))]
        finally:
            public.close()
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['max']) for row in history],
            expected)
