"""Secondary windows indexes: bounded primary-key reads, reopen, and rollback."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import (
    WINDOW_CHILD_MIN_OPEN_SQL,
    WINDOW_CHILD_MIN_SQL,
    WINDOW_CHILD_SPAN_SQL,
    WINDOW_EXPIRED_HEAD_SQL,
    WINDOW_EXPIRED_LATER_SQL,
    WINDOW_EXPIRED_SAME_SQL,
    WINDOW_TARGET_AFTER_SQL,
    WINDOW_TARGET_FROM_SQL,
    WINDOW_WIDTH_MIN_SQL,
    MetricsStore,
    _width_bound_key,
)


CPU = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''

RETENTION = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 30
stages = []
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''


def _plan(conn, sql, args):
    return '\n'.join(row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, args))


def _indexes(conn):
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='windows'")}


class WindowIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text=CPU, name='watch-dog-metrics.toml'):
        store = MetricsStore(self.config(text, name))
        self.addCleanup(store.close)
        return store

    def _bound(self, store, metric, width):
        row = store.conn.execute(
            'SELECT value FROM metadata WHERE key=?',
            (_width_bound_key(metric, width),)).fetchone()
        return None if row is None else row['value']

    def _assert_bounded_search(self, plan):
        compact = plan.replace(' ', '').upper()
        self.assertIn('SEARCH', compact)
        self.assertNotIn('SCAN', compact)
        self.assertNotIn('TEMPB-TREE', compact)
        self.assertTrue(
            'sqlite_autoindex_windows_1'.upper() in compact or 'PRIMARY KEY' in plan, plan)
        self.assertNotIn('windows_by_metric_width', plan)
        self.assertNotIn('windows_by_start', plan)

    def test_new_database_keeps_the_table_and_skips_secondary_indexes(self):
        store = self.open()
        sql = store.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        self.assertIn('PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds)', sql)
        self.assertNotIn('WITHOUT ROWID', sql.upper())
        columns = [row['name'] for row in store.conn.execute('PRAGMA table_info(windows)')]
        self.assertEqual(columns, [
            'metric', 'target_id', 'bucket_start', 'bucket_seconds',
            'value_min', 'value_max', 'value_sum', 'sample_count'])
        self.assertFalse(_indexes(store.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertNotEqual(store.conn.execute('PRAGMA synchronous').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')

    def test_legacy_indexes_seed_the_minimum_and_a_second_open_is_idle(self):
        path = self.root / 'legacy.sqlite3'
        windows = [(0, 10, 2, 8, 10, 2), (10, 10, 20, 20, 20, 1), (40, 10, 1, 1, 1, 1)]
        windows.extend((1000 + index * 10, 10, 1, 1, 1, 1) for index in range(300))
        self._write_legacy(path, windows)
        raw = sqlite3.connect(path)
        before = _plan(raw, WINDOW_WIDTH_MIN_SQL, ('cpu.utilization', 10))
        raw.close()
        self.assertIn('windows_by_metric_width', before)

        store = self.open(CPU.replace('metrics.sqlite3', 'legacy.sqlite3'), 'legacy.toml')
        self.assertFalse(_indexes(store.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertEqual(self._bound(store, 'cpu.utilization', 10), '0')
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['bucket_start'], parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (0, 2, 20, 30, 3))
        kept = [row['bucket_start'] for row in store.windows() if row['bucket_seconds'] == 10]
        self.assertIn(40, kept)
        self.assertNotIn(0, kept)
        self.assertNotIn(10, kept)
        self.assertGreater(len(kept), 300)
        history = read_history(path, 'cpu.utilization', 'host')
        self.assertEqual([(row['min'], row['max'], row['sum'], row['count']) for row in history if row['bucket_seconds'] == 20],
                         [(2, 20, 30, 3)])
        self.assertEqual(history[0]['average'], 10)
        token = self._bound(store, 'cpu.utilization', 10)
        sql = store.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        store.close()

        again = self.open(CPU.replace('metrics.sqlite3', 'legacy.sqlite3'), 'legacy.toml')
        self.assertFalse(_indexes(again.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertEqual(self._bound(again, 'cpu.utilization', 10), token)
        self.assertEqual(again.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0], sql)
        self.assertEqual(again.rollup(120), 0)

    def test_newer_sample_does_not_move_the_minimum_and_an_older_one_does(self):
        path = self.root / 'legacy.sqlite3'
        self._write_legacy(path, ((100, 10, 5, 5, 5, 1),))
        store = self.open(CPU.replace('metrics.sqlite3', 'legacy.sqlite3'), 'legacy.toml')
        self.assertEqual(self._bound(store, 'cpu.utilization', 10), '100')
        store.insert_window('cpu.utilization', 'host', 140, 10, 6, 6, 6, 1)
        self.assertEqual(self._bound(store, 'cpu.utilization', 10), '100')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)
        self.assertEqual(self._bound(store, 'cpu.utilization', 10), '0')
        self.assertEqual(store.rollup(120), 1)
        rolled = [row for row in store.windows() if row['bucket_seconds'] == 20]
        self.assertEqual([(row['bucket_start'], row['value_sum'], row['sample_count']) for row in rolled], [(0, 5, 1)])
        self.assertTrue(any(row['bucket_start'] == 100 and row['bucket_seconds'] == 10 for row in store.windows()))

    def test_direct_sql_insert_stays_invisible_until_the_old_index_is_rebuilt(self):
        path = self.root / 'legacy.sqlite3'
        self._write_legacy(path, ((100, 10, 5, 5, 5, 1),))
        store = self.open(CPU.replace('metrics.sqlite3', 'legacy.sqlite3'), 'legacy.toml')
        store.close()
        raw = sqlite3.connect(path)
        raw.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)")
        raw.commit()
        raw.close()
        stale = self.open(CPU.replace('metrics.sqlite3', 'legacy.sqlite3'), 'legacy.toml')
        self.assertEqual(stale.rollup(120), 0)
        self.assertTrue(any(row['bucket_start'] == 0 for row in stale.windows()))
        stale.close()
        raw = sqlite3.connect(path)
        raw.execute(
            'CREATE INDEX windows_by_metric_width ON windows(metric, bucket_seconds, bucket_start)')
        raw.execute('CREATE INDEX windows_by_start ON windows(bucket_start)')
        raw.commit()
        seeded = _plan(raw, WINDOW_WIDTH_MIN_SQL, ('cpu.utilization', 10))
        raw.close()
        self.assertIn('windows_by_metric_width', seeded)
        healed = self.open(CPU.replace('metrics.sqlite3', 'legacy.sqlite3'), 'legacy.toml')
        self.assertEqual(self._bound(healed, 'cpu.utilization', 10), '0')
        self.assertFalse(_indexes(healed.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertEqual(healed.rollup(120), 1)
        self.assertFalse(any(row['bucket_start'] == 0 and row['bucket_seconds'] == 10 for row in healed.windows()))

    def test_old_index_sql_still_serves_the_old_minimum_query(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        store.conn.execute(
            'CREATE INDEX windows_by_metric_width ON windows(metric, bucket_seconds, bucket_start)')
        store.conn.execute('CREATE INDEX windows_by_start ON windows(bucket_start)')
        plan = _plan(
            store.conn,
            'SELECT MIN(bucket_start) FROM windows WHERE metric=? AND bucket_seconds=? AND bucket_start<?',
            ('cpu.utilization', 10, 20))
        self.assertIn('windows_by_metric_width', plan)
        self.assertEqual(
            [row['max'] for row in read_history(store.config.storage.path, 'cpu.utilization', 'host')],
            [1, 2])

    def test_failed_rollup_does_not_keep_a_minimum_from_the_rolled_back_transaction(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)
        before = store.windows()
        self.assertIsNone(self._bound(store, 'cpu.utilization', 10))

        def interrupt(_conn):
            raise RuntimeError('interrupted')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assertEqual(store.windows(), before)
        self.assertIsNone(self._bound(store, 'cpu.utilization', 10))
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual((parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
                         (2, 20, 30, 3))

    def test_two_targets_keep_separate_peaks_and_a_later_gap_waits(self):
        store = self.open()
        store.insert_window('cpu.utilization', 'cpu:0', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'cpu:0', 10, 10, 3, 3, 3, 1)
        store.insert_window('cpu.utilization', 'cpu:1', 0, 10, 4, 4, 4, 1)
        store.insert_window('cpu.utilization', 'cpu:1', 10, 10, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'cpu:0', 200, 10, 9, 9, 9, 1)
        self.assertEqual(store.rollup(120), 2)
        parents = {
            row['target_id']: (row['value_min'], row['value_max'], row['value_sum'], row['sample_count'])
            for row in store.windows() if row['bucket_seconds'] == 20}
        self.assertEqual(parents, {'cpu:0': (1, 3, 4, 2), 'cpu:1': (2, 4, 6, 2)})
        self.assertTrue(any(row['bucket_start'] == 200 and row['bucket_seconds'] == 10 for row in store.windows()))
        self.assertEqual(store.rollup(120), 0)
        self.assertEqual(store.rollup(320), 1)
        self.assertTrue(any(
            row['target_id'] == 'cpu:0' and row['bucket_start'] == 200 and row['bucket_seconds'] == 20
            for row in store.windows()))

    def test_retention_deletes_the_oldest_batch_and_leaves_young_rows(self):
        store = self.open(RETENTION)
        store.insert_window('cpu.utilization', 'b', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'a', 10, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'a', 40, 10, 1, 1, 1, 1)
        for start in range(100, 100 + 50 * 10, 10):
            store.insert_window('cpu.utilization', 'a', start, 10, 1, 1, 1, 1)
        self.assertEqual(store.rollup(60, batch_limit=1), 0)
        left = sorted((row['target_id'], row['bucket_start']) for row in store.windows())
        self.assertNotIn(('b', 0), left)
        self.assertIn(('a', 10), left)
        self.assertIn(('a', 40), left)
        self.assertEqual(store.rollup(60, batch_limit=1), 0)
        left = {(row['target_id'], row['bucket_start']) for row in store.windows()}
        self.assertNotIn(('a', 10), left)
        self.assertIn(('a', 40), left)
        self.assertGreater(sum(row['bucket_start'] >= 100 for row in store.windows()), 40)

    def test_read_plans_seek_the_primary_key_inside_a_bucket_range(self):
        store = self.open()
        for start in range(0, 4000, 20):
            store.insert_window('cpu.utilization', 'host', start, 20, 1, 1, 1, 1)
        for start in range(10_000, 10_200, 10):
            store.insert_window('cpu.utilization', 'host', start, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'disk:b', 10_000, 10, 1, 1, 1, 1)
        plans = {
            'target': _plan(store.conn, WINDOW_TARGET_FROM_SQL, ('cpu.utilization', '')),
            'target_after': _plan(store.conn, WINDOW_TARGET_AFTER_SQL, ('cpu.utilization', 'host')),
            'child': _plan(store.conn, WINDOW_CHILD_MIN_SQL, ('cpu.utilization', 'host', 10_000, 10_200, 10)),
            'child_open': _plan(store.conn, WINDOW_CHILD_MIN_OPEN_SQL, ('cpu.utilization', 'host', 10_000, 10)),
            'span': _plan(store.conn, WINDOW_CHILD_SPAN_SQL, ('cpu.utilization', 'host', 10_000, 10_020, 10)),
            'expired': _plan(store.conn, WINDOW_EXPIRED_HEAD_SQL, ('cpu.utilization', 'host', 100)),
            'expired_same': _plan(store.conn, WINDOW_EXPIRED_SAME_SQL, ('cpu.utilization', 'host', 0, 10)),
            'expired_later': _plan(store.conn, WINDOW_EXPIRED_LATER_SQL, ('cpu.utilization', 'host', 0, 100)),
        }
        for name, plan in plans.items():
            self._assert_bounded_search(plan)
            compact = plan.replace(' ', '')
            if name in ('target', 'target_after'):
                self.assertIn('target_id', compact)
            else:
                self.assertIn('bucket_start', compact)
        for name in ('child', 'span', 'expired', 'expired_later'):
            self.assertIn('bucket_start<', plans[name].replace(' ', ''))
        ranged = store._seek_min_from('cpu.utilization', 10, 10_000, before=10_200)
        self.assertEqual(ranged, 10_000)
        self.assertIsNone(store._seek_min_from('cpu.utilization', 10, 0, before=5_000))

    def test_poll_history_matches_a_separate_commit(self):
        store = self.open()
        store.commit_poll('cpu', 0, 10, 0, (Observation('cpu.utilization', 4, None),))
        store.commit_poll('cpu', 10, 10, 10, (Observation('cpu.utilization', 6, None),))
        self.assertEqual(
            [(row['bucket_start'], row['max'], row['count'])
             for row in read_history(store.config.storage.path, 'cpu.utilization', 'host')],
            [(0, 4, 1), (10, 6, 1)])
        self.assertEqual(store.cursor('cpu'), 10)

    def _write_legacy(self, path, windows):
        conn = sqlite3.connect(path)
        conn.executescript('''
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE series(
                metric TEXT PRIMARY KEY, unit TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL, profile TEXT NOT NULL);
            CREATE TABLE windows(
                metric TEXT NOT NULL, target_id TEXT NOT NULL,
                bucket_start INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
                value_min REAL NOT NULL, value_max REAL NOT NULL, value_sum REAL NOT NULL,
                sample_count INTEGER NOT NULL CHECK(sample_count > 0),
                PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds));
            CREATE TABLE latest(
                metric TEXT NOT NULL, target_id TEXT NOT NULL, observed_at INTEGER,
                value REAL, reason TEXT, display_path TEXT, details TEXT,
                PRIMARY KEY(metric, target_id));
            CREATE TABLE cursors(group_name TEXT PRIMARY KEY, last_slot_start INTEGER NOT NULL);
            CREATE INDEX windows_by_metric_width ON windows(metric, bucket_seconds, bucket_start);
            CREATE INDEX windows_by_start ON windows(bucket_start);
        ''')
        conn.execute("INSERT INTO metadata VALUES ('product_id', ?)", (PRODUCT_ID,))
        conn.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        conn.execute("INSERT INTO metadata VALUES ('retention_seconds', '100000')")
        conn.execute(
            "INSERT INTO series VALUES ('cpu.utilization', 'percent', 10, ?)",
            (json.dumps([[0, 10], [100, 20]]),))
        for start, width, value_min, value_max, value_sum, count in windows:
            conn.execute(
                'INSERT INTO windows VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                ('cpu.utilization', 'host', start, width, value_min, value_max, value_sum, count))
        conn.commit()
        conn.close()


if __name__ == '__main__':
    unittest.main()
