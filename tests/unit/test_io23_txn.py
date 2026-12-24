"""Transaction cache, equal-start reads, and migrate/restore integrity.

Packed lookups may reuse pages only inside the open SQLite transaction.
Equal bucket_start values keep the classic tie rules: the wider window is the
newest prior sample, and retention follows insertion order.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    abort_migration, begin_migration, copy_classic_batch, expired_after, expired_head,
    has_window, latest_before,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStore


_OFF = '''
[swap]
enabled = false
[volumes]
enabled = false
[disk]
enabled = false
[swap_activity]
enabled = false
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''

_CPU = '''
[storage]
path = "__DB__"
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
''' + _OFF


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


class CompactTxnTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, body, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(body.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, body, db_name, layout='compact'):
        kwargs = {} if layout is None else {'layout': layout}
        store = MetricsStore(self.config(body, db_name), **kwargs)
        self.addCleanup(store.close)
        return store

    def test_equal_start_latest_before_keeps_the_wider_window(self):
        classic = self.open(_CPU, 'tie-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'tie-compact.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
            store.insert_window('cpu.utilization', 'host', 0, 20, 9, 9, 9, 1)
            store.insert_window('cpu.utilization', 'host', 20, 10, 3, 3, 3, 1)
        classic_prev = classic.conn.execute(
            '''SELECT value_min, bucket_start, bucket_seconds FROM windows
               WHERE metric=? AND target_id=? AND bucket_start < ?
               ORDER BY bucket_start DESC LIMIT 1''',
            ('cpu.utilization', 'host', 1)).fetchone()
        packed_prev = latest_before(packed.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual(int(classic_prev['bucket_start']), 0)
        self.assertEqual(float(classic_prev['value_min']), 9.0)
        self.assertEqual(packed_prev['bucket_start'], 0)
        self.assertEqual(packed_prev['value_min'], 9.0)
        history = read_history(
            packed.config.storage.path, 'cpu.utilization', target_id='host',
            start=0, end=40, limit=10)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in history],
            [(0, 10), (0, 20), (20, 10)])

    def test_equal_start_retention_follows_insertion_order(self):
        packed = self.open(_CPU, 'tie-expire.sqlite3')
        packed.insert_window('cpu.utilization', 'host', 0, 20, 9, 9, 9, 1)
        packed.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        packed.insert_window('cpu.utilization', 'host', 20, 10, 3, 3, 3, 1)
        head = expired_head(packed.conn, 'cpu.utilization', 'host', 30)
        self.assertEqual(head[:2], (0, 20))
        nxt = expired_after(packed.conn, 'cpu.utilization', 'host', head[0], head[2], 30)
        self.assertEqual(nxt[:2], (0, 10))
        later = expired_after(packed.conn, 'cpu.utilization', 'host', nxt[0], nxt[2], 30)
        self.assertEqual(later[0], 20)

        classic = self.open(_CPU, 'tie-expire-classic.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 20, 9, 9, 9, 1)
        classic.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        classic.insert_window('cpu.utilization', 'host', 20, 10, 3, 3, 3, 1)
        first = classic._expired_head('cpu.utilization', 'host', 30)
        second = classic._expired_after(
            'cpu.utilization', 'host', first[0], first[2], 30)
        self.assertEqual((first[0], first[1]), (0, 20))
        self.assertEqual((second[0], second[1]), (0, 10))

    def test_rollback_drops_cached_pages_and_series_rows(self):
        store = self.open(_CPU, 'cache-rollback.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)

        def boom():
            store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
            self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', 0, 10))
        store.insert_window('cpu.utilization', 'host', 10, 10, 4, 4, 4, 1)
        self.assertEqual(
            next(row['value_max'] for row in store.windows() if row['bucket_start'] == 10),
            4)

    def test_sql_write_in_the_same_transaction_is_visible_after_cache_fill(self):
        store = self.open(_CPU, 'cache-sql.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 2, 2, 1)

        def plant(conn):
            self.assertTrue(has_window(conn, 'cpu.utilization', 'host', 0, 10))
            conn.execute(
                '''INSERT INTO windows(
                       metric, target_id, bucket_start, bucket_seconds,
                       value_min, value_max, value_sum, sample_count)
                   VALUES ('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)''')
            self.assertTrue(has_window(conn, 'cpu.utilization', 'host', 10, 10))

        store.before_aggregate = plant
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (2, 20, 22, 2))

    def test_commit_does_not_keep_a_stale_missing_slot(self):
        store = self.open(_CPU, 'cache-commit.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 10, 10, 5, 5, 5, 1)")
        store.conn.commit()
        self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        store.conn.execute(
            "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=10")
        store.conn.commit()
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))

    def test_restore_keeps_equal_start_order_peaks_and_unaligned_rows(self):
        packed = self.open(_CPU, 'restore-ties.sqlite3')
        packed.insert_window('cpu.utilization', 'host', 0, 20, 1, 40, 8, 2)
        packed.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 4, 2)
        packed.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
        packed.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
        kept = _windows(packed.windows())
        head = expired_head(packed.conn, 'cpu.utilization', 'host', 30)
        same = expired_after(
            packed.conn, 'cpu.utilization', 'host', head[0], head[2], 30)
        path = packed.config
        packed.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_windows(restored.windows()), kept)
        restored_head = restored._expired_head('cpu.utilization', 'host', 30)
        self.assertEqual((restored_head[0], restored_head[1]), (head[0], head[1]))
        restored_same = restored._expired_after(
            'cpu.utilization', 'host', restored_head[0], restored_head[2], 30)
        self.assertEqual(
            (restored_same[0], restored_same[1]), (same[0], same[1]))
        restored.close()
        again = MetricsStore(path, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(_windows(again.windows()), kept)
        again_head = expired_head(again.conn, 'cpu.utilization', 'host', 30)
        self.assertEqual(again_head[:2], (head[0], head[1]))
        again_same = expired_after(
            again.conn, 'cpu.utilization', 'host', again_head[0], again_head[2], 30)
        self.assertEqual(again_same[:2], (same[0], same[1]))
        previous = latest_before(again.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual(previous['value_max'], 40)

    def test_aborted_migration_keeps_classic_rows_and_equal_starts(self):
        classic = self.open(_CPU, 'abort-ties.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        classic.insert_window('cpu.utilization', 'host', 0, 20, 7, 7, 7, 1)
        classic.insert_window('cpu.utilization', 'host', 5, 10, 3, 8, 11, 2)
        kept = _windows(classic.windows())
        path = classic.config.storage.path
        classic.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        copied = copy_classic_batch(raw, 1)
        self.assertEqual(copied, 1)
        abort_migration(raw)
        raw.commit()
        raw.close()
        stayed = self.open(_CPU, 'abort-ties.sqlite3', layout=None)
        self.assertEqual(stayed._layout, 'classic')
        self.assertEqual(_windows(stayed.windows()), kept)
        stayed.close()
        migrated = self.open(_CPU, 'abort-ties.sqlite3')
        self.assertEqual(migrated._layout, 'compact')
        self.assertEqual(_windows(migrated.windows()), kept)
        previous = latest_before(migrated.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual(previous['value_min'], 7.0)
        self.assertEqual(
            migrated.conn.execute('PRAGMA synchronous').fetchone()[0], 2)
        self.assertEqual(
            str(migrated.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(),
            'wal')


if __name__ == '__main__':
    unittest.main()
