"""Metrics recovery after SQLITE_FULL and an interrupted SQLite write.

Temporary databases only. SQLITE_FULL comes from PRAGMA max_page_count.
These checks cover rollback, reopen and retry of the last committed snapshot.
They do not claim survival of a physical power cut.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest
from watch_dog.metrics.sources import Observation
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
_CPU_MEMORY = _CPU.replace('[memory]\nenabled = false\n', '[memory]\ninterval_seconds = 10\n')
_GROW = 120
_RESET_PAGES = 1073741823


def _windows(rows):
    return [
        (row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
         float(row['value_min']), float(row['value_max']), float(row['value_sum']),
         int(row['sample_count']))
        for row in rows]


def _history(path):
    return [
        (int(row['bucket_start']), float(row['max']), int(row['count']))
        for row in read_history(path, 'cpu.utilization', target_id='host', limit=50)]


def _latest_cpu(path):
    rows = [row for row in read_latest(path) if row['metric'] == 'cpu.utilization']
    return None if not rows else (rows[0]['observed_at'], rows[0]['value'])


class MetricsFaultRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, body, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(body.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, body, db_name, layout='compact'):
        store = MetricsStore(self.config(body, db_name), layout=layout)
        self.addCleanup(store.close)
        return store

    def reopen(self, cfg, layout='compact'):
        store = MetricsStore(cfg, layout=layout)
        self.addCleanup(store.close)
        return store

    def snapshot(self, store):
        path = store.config.storage.path
        return (_windows(store.windows()), store.cursor('cpu'), _history(path), _latest_cpu(path))

    def assert_kept(self, store, kept):
        self.assertEqual(self.snapshot(store), kept)
        self.assertFalse(store.conn.in_transaction)
        self.assertEqual(store._tx_depth, 0)

    def checkpoint_ok(self, store):
        store.conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
        self.assertEqual(store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(str(store.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')

    def cap_pages(self, conn):
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        pages = int(conn.execute('PRAGMA page_count').fetchone()[0])
        self.assertEqual(int(conn.execute(f'PRAGMA max_page_count={pages}').fetchone()[0]), pages)

    def grow_rows(self, step):
        base = step * _GROW
        return [
            ('cpu.utilization', f't{base + index}', 0, 10, 1.0, float(index + 1), float(index + 1), 1)
            for index in range(_GROW)]

    def insert_until_full(self, store):
        for step in range(80):
            rows = self.grow_rows(step)
            kept = _windows(store.windows())
            try:
                store.insert_windows(rows)
            except sqlite3.Error as exc:
                self.assertEqual(getattr(exc, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
                self.assertEqual(_windows(store.windows()), kept)
                self.assertFalse(store.conn.in_transaction)
                return rows
        self.fail('PRAGMA max_page_count did not raise SQLITE_FULL')

    def test_compact_full_rolls_back_batch_reopen_and_retry(self):
        store = self.open(_CPU, 'compact-full.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2.0, 8.0, 10.0, 2)
        path, cfg = store.config.storage.path, store.config
        self.cap_pages(store.conn)
        failed = self.insert_until_full(store)
        kept = self.snapshot(store)
        self.checkpoint_ok(store)
        store.close()
        again = self.reopen(cfg)
        self.assert_kept(again, kept)
        self.checkpoint_ok(again)
        again.insert_windows(failed)
        self.assertEqual(len(again.windows()), len(kept[0]) + len(failed))
        self.assertEqual(_history(path)[0][1], 8.0)

    def test_classic_full_keeps_cursor_windows_latest_then_retry(self):
        store = self.open(_CPU, 'classic-full.sqlite3', layout='classic')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 4.5, None),))
        cfg = store.config
        self.cap_pages(store.conn)
        failed = None
        slot = 10
        for _ in range(400):
            kept = self.snapshot(store)
            try:
                store.commit_poll('cpu', slot, 10, slot + 100, (Observation('cpu.utilization', 7.0, None),))
            except sqlite3.Error as exc:
                self.assertEqual(getattr(exc, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
                self.assert_kept(store, kept)
                failed = slot
                break
            slot += 10
        self.assertIsNotNone(failed)
        self.assertEqual(store.cursor('cpu'), failed - 10)
        store.close()
        again = self.reopen(cfg, layout='classic')
        self.assertEqual(again.cursor('cpu'), failed - 10)
        self.checkpoint_ok(again)
        again.commit_poll('cpu', failed, 10, failed + 100, (Observation('cpu.utilization', 7.0, None),))
        self.assertEqual(again.cursor('cpu'), failed)
        self.assertEqual(
            next(row['value_max'] for row in again.windows() if row['bucket_start'] == failed), 7.0)

    def test_commit_polls_full_keeps_both_cursors_unmoved(self):
        store = self.open(_CPU_MEMORY, 'polls-full.sqlite3')
        store.commit_polls((
            ('cpu', 0, 10, 100, (Observation('cpu.utilization', 3.0, None),), {}),
            ('memory', 0, 10, 100, (Observation('memory.used', 11.0, None),), {})))
        self.cap_pages(store.conn)
        failed = None
        slot = 10
        for _ in range(400):
            kept = _windows(store.windows())
            before = (store.cursor('cpu'), store.cursor('memory'))
            try:
                store.commit_polls((
                    ('cpu', slot, 10, slot + 100, (Observation('cpu.utilization', 9.0, None),), {}),
                    ('memory', slot, 10, slot + 100, (Observation('memory.used', 12.0, None),), {})))
            except sqlite3.Error as exc:
                self.assertEqual(getattr(exc, 'sqlite_errorcode', None), sqlite3.SQLITE_FULL)
                self.assertEqual((store.cursor('cpu'), store.cursor('memory')), before)
                self.assertEqual(_windows(store.windows()), kept)
                self.assertFalse(store.conn.in_transaction)
                failed = slot
                break
            slot += 10
        self.assertIsNotNone(failed)
        store.conn.execute(f'PRAGMA max_page_count={_RESET_PAGES}')
        store.commit_polls((
            ('cpu', failed, 10, failed + 100, (Observation('cpu.utilization', 9.0, None),), {}),
            ('memory', failed, 10, failed + 100, (Observation('memory.used', 12.0, None),), {})))
        self.assertEqual((store.cursor('cpu'), store.cursor('memory')), (failed, failed))

    def test_rollup_interrupt_restores_children_reopen_retry_keeps_peak(self):
        store = self.open(_CPU, 'roll-interrupt.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2.0, 12.125, 14.125, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3.0, 3.0, 3.0, 1)
        path, cfg = store.config.storage.path, store.config
        kept = self.snapshot(store)

        def interrupt(_conn):
            raise sqlite3.OperationalError('disk I/O error')

        store.after_parent_insert = interrupt
        with self.assertRaises(sqlite3.OperationalError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assert_kept(store, kept)
        store.close()
        again = self.reopen(cfg)
        self.assert_kept(again, kept)
        self.checkpoint_ok(again)
        self.assertEqual(again.rollup(120), 1)
        parent = next(row for row in again.windows() if row['bucket_seconds'] == 20)
        self.assertEqual((parent['value_max'], parent['sample_count']), (12.125, 3))
        self.assertEqual(
            read_history(path, 'cpu.utilization', target_id='host', newest=True, limit=1)[0]['max'],
            12.125)

    def test_uncommitted_write_absent_after_reopen_checkpoint_then_retry(self):
        store = self.open(_CPU, 'uncommitted.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 8.5, None),))
        path, cfg = store.config.storage.path, store.config
        kept = self.snapshot(store)
        store.conn.isolation_level = None
        store.conn.execute('BEGIN IMMEDIATE')
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)")
        store.conn.execute(
            "INSERT INTO cursors(group_name, last_slot_start) VALUES('cpu', 10) "
            "ON CONFLICT(group_name) DO UPDATE SET last_slot_start=10")
        store.conn.close()
        store.conn = None
        store.close()
        self.assertEqual((_history(path), _latest_cpu(path)), (kept[2], kept[3]))
        again = self.reopen(cfg)
        self.assert_kept(again, kept)
        self.checkpoint_ok(again)
        again.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 3.0, None),))
        self.assertEqual(again.cursor('cpu'), 10)
        self.assertEqual(_history(path)[-1][0], 10)

    def test_query_only_refuses_write_without_moving_progress(self):
        store = self.open(_CPU, 'query-only.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 4.5, None),))
        path, cfg = store.config.storage.path, store.config
        kept = self.snapshot(store)
        store.conn.execute('PRAGMA query_only=ON')
        with self.assertRaises(sqlite3.Error):
            store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 8.0, None),))
        store.conn.execute('PRAGMA query_only=OFF')
        self.assert_kept(store, kept)
        store.close()
        again = self.reopen(cfg)
        self.assert_kept(again, kept)
        self.checkpoint_ok(again)
        again.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 8.0, None),))
        self.assertEqual((again.cursor('cpu'), _latest_cpu(path)[1]), (10, 8.0))


if __name__ == '__main__':
    unittest.main()
