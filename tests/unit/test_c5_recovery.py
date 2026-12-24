"""Safe classic/compact transition, streaming rollback, and crash recovery.

New files stay classic unless the opener asks for compact. An already compact
file opens without a layout flag. Rollback rebuilds the classic rowid table in
packed ``ord`` order without loading the history into Python. A crash during
copy leaves the classic table as the source of truth, including rows written
afterwards by the previous classic layout.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    COPY_BATCH, LAYOUT_NAME, begin_migration, copy_classic_batch, covers_slot,
    delete_window, finish_migration, first_child_start, latest_before, list_windows,
    min_child_start, ops, reset_ops, restore_classic,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore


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


def _rowids(conn):
    return [
        (
            int(row['rowid']), row['metric'], row['target_id'],
            int(row['bucket_start']), int(row['bucket_seconds']),
        )
        for row in conn.execute(
            '''SELECT rowid, metric, target_id, bucket_start, bucket_seconds
               FROM windows ORDER BY rowid''')
    ]


class CompactRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, db_name, layout=None):
        kwargs = {} if layout is None else {'layout': layout}
        store = MetricsStore(self.config(db_name), **kwargs)
        self.addCleanup(store.close)
        return store

    def test_new_file_stays_classic_and_compact_opens_without_a_flag(self):
        classic = self.open('fresh-classic.sqlite3')
        self.assertEqual(classic._layout, 'classic')
        self.assertEqual(classic.conn.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'table')
        classic.close()
        packed = self.open('fresh-compact.sqlite3', layout='compact')
        packed.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        path = packed.config
        packed.close()
        again = MetricsStore(path)
        self.addCleanup(again.close)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(again.conn.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone()[0], LAYOUT_NAME)
        self.assertEqual(again.windows()[0]['bucket_start'], 0)

    def test_restore_keeps_rowid_order_without_loading_list_windows(self):
        packed = self.open('restore-order.sqlite3', layout='compact')
        packed.insert_window('cpu.utilization', 'host', 0, 20, 1, 40, 8, 2)
        packed.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 4, 2)
        packed.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
        packed.insert_window('cpu.utilization', 'cpu:1', 10, 10, 3, 3, 3, 1)
        packed.insert_window('cpu.utilization', 'cpu:0', 10, 10, 4, 4, 4, 1)
        kept = _windows(packed.windows())
        path = packed.config
        packed.close()
        original = list_windows

        def boom(_conn):
            raise AssertionError('restore must not load the window list')

        import watch_dog.metrics.compact as compact_mod
        compact_mod.list_windows = boom
        try:
            restored = MetricsStore(path, layout='classic')
        finally:
            compact_mod.list_windows = original
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        self.assertEqual(_windows(restored.windows()), kept)
        self.assertEqual(
            [(item[1], item[2], item[3], item[4]) for item in _rowids(restored.conn)],
            [
                ('cpu.utilization', 'host', 0, 20),
                ('cpu.utilization', 'host', 0, 10),
                ('cpu.utilization', 'host', 5, 10),
                ('cpu.utilization', 'cpu:1', 10, 10),
                ('cpu.utilization', 'cpu:0', 10, 10),
            ])
        history = read_history(
            path.storage.path, 'cpu.utilization', start=10, end=20)
        self.assertEqual(history[0]['target_id'], 'host')
        self.assertEqual(history[0]['bucket_start'], 0)
        self.assertEqual(history[0]['bucket_seconds'], 20)
        tied = [
            row['target_id'] for row in history
            if row['bucket_start'] == 10 and row['bucket_seconds'] == 10]
        self.assertEqual(tied, ['cpu:1', 'cpu:0'])

    def test_restore_streams_a_history_longer_than_one_copy_batch(self):
        packed = self.open('restore-batch.sqlite3', layout='compact')
        count = COPY_BATCH + 25
        packed.insert_windows(tuple(
            ('cpu.utilization', 'host', index * 10, 10, float(index), float(index), float(index), 1)
            for index in range(count)))
        path = packed.config
        packed.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(len(restored.windows()), count)
        rows = _rowids(restored.conn)
        self.assertEqual([item[0] for item in rows], list(range(1, count + 1)))
        self.assertEqual(rows[0][3], 0)
        self.assertEqual(rows[-1][3], (count - 1) * 10)

    def test_crash_after_a_copy_batch_retries_from_the_classic_table(self):
        classic = self.open('crash-batch.sqlite3', layout='classic')
        rows = tuple(
            ('cpu.utilization', 'host', index * 10, 10, 1.0, float(index + 1), float(index + 1), 1)
            for index in range(12))
        classic.insert_windows(rows)
        kept = _windows(classic.windows())
        path = classic.config.storage.path
        classic.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        copied = copy_classic_batch(raw, 5)
        self.assertEqual(copied, 5)
        raw.commit()
        raw.close()
        stayed = self.open('crash-batch.sqlite3')
        self.assertEqual(stayed._layout, 'classic')
        self.assertEqual(_windows(stayed.windows()), kept)
        stayed.close()
        migrated = self.open('crash-batch.sqlite3', layout='compact')
        self.assertEqual(migrated._layout, 'compact')
        self.assertEqual(_windows(migrated.windows()), kept)

    def test_classic_writer_after_a_partial_pack_is_kept_on_retry(self):
        classic = self.open('old-writer.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        classic.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        path = classic.config.storage.path
        classic.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        self.assertEqual(copy_classic_batch(raw, 1), 1)
        raw.execute(
            '''INSERT INTO windows(
                   metric, target_id, bucket_start, bucket_seconds,
                   value_min, value_max, value_sum, sample_count)
               VALUES('cpu.utilization', 'host', 20, 10, 9, 9, 9, 1)''')
        raw.execute(
            '''UPDATE windows SET value_max=7, value_sum=7
               WHERE metric='cpu.utilization' AND bucket_start=0''')
        raw.commit()
        raw.close()
        migrated = self.open('old-writer.sqlite3', layout='compact')
        found = {
            (row['bucket_start'], row['value_max'])
            for row in migrated.windows()
        }
        self.assertEqual(found, {(0, 7.0), (10, 2.0), (20, 9.0)})

    def test_corrupt_packed_slot_stops_rollback_and_keeps_compact(self):
        packed = self.open('corrupt.sqlite3', layout='compact')
        packed.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        path = packed.config
        packed.close()
        raw = sqlite3.connect(path.storage.path)
        raw.execute('UPDATE window_hot SET min0=NULL WHERE present!=0')
        raw.commit()
        raw.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(path, layout='classic')
        check = sqlite3.connect(path.storage.path)
        self.assertEqual(check.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'view')
        self.assertEqual(check.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone()[0], LAYOUT_NAME)
        check.close()
        stayed = MetricsStore(path, layout='compact')
        self.addCleanup(stayed.close)
        self.assertEqual(stayed._layout, 'compact')

    def test_restore_rolls_back_with_the_caller_transaction(self):
        packed = self.open('restore-txn.sqlite3', layout='compact')
        packed.insert_window('cpu.utilization', 'host', 0, 10, 4, 4, 4, 1)
        kept = _windows(packed.windows())
        path = packed.config.storage.path
        packed.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        raw.isolation_level = None
        raw.execute('BEGIN IMMEDIATE')
        restore_classic(raw)
        raw.execute('ROLLBACK')
        raw.close()
        again = MetricsStore(self.config('restore-txn.sqlite3'))
        self.addCleanup(again.close)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(_windows(again.windows()), kept)

    def test_history_view_survives_commit_of_migrate_and_restore(self):
        classic = self.open('view-swap.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)
        path = classic.config.storage.path
        classic.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        while copy_classic_batch(raw):
            pass
        finish_migration(raw)
        raw.commit()
        raw.close()
        migrated = read_history(path, 'cpu.utilization', target_id='host')
        self.assertEqual(migrated[0]['max'], 4)
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        raw.isolation_level = None
        raw.execute('BEGIN IMMEDIATE')
        restore_classic(raw)
        raw.execute('COMMIT')
        raw.close()
        restored = read_history(path, 'cpu.utilization', target_id='host')
        self.assertEqual(restored[0]['max'], 4)
        check = sqlite3.connect(path)
        self.assertEqual(check.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'table')
        self.assertEqual(check.execute(
            "SELECT type FROM sqlite_master WHERE name='metrics_history_v1'").fetchone()[0], 'view')
        check.close()

    def test_unaligned_cold_page_beats_a_holey_grid_page(self):
        store = self.open('unaligned-min.sqlite3', layout='compact')
        for start in range(0, 80, 10):
            store.insert_window(
                'cpu.utilization', 'host', start, 10, float(start), float(start), float(start), 1)
        store.insert_window('cpu.utilization', 'host', 80, 10, 80, 80, 80, 1)
        store.insert_window('cpu.utilization', 'host', 160, 10, 160, 160, 160, 1)

        def punch():
            for start in range(0, 70, 10):
                self.assertTrue(delete_window(
                    store.conn, 'cpu.utilization', 'host', start, 10))

        store._tx(punch)
        store.insert_window('cpu.utilization', 'host', 5, 10, 5, 5, 5, 1)
        store.insert_window('cpu.utilization', 'host', 0, 20, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 80, 20, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'host', 160, 20, 4, 4, 4, 1)
        store.insert_window('cpu.utilization', 'host', 5, 20, 3, 3, 3, 1)

        def drop_parent():
            self.assertTrue(delete_window(
                store.conn, 'cpu.utilization', 'host', 0, 20))
            self.assertTrue(delete_window(
                store.conn, 'cpu.utilization', 'host', 160, 20))

        store._tx(drop_parent)
        reset_ops()
        self.assertEqual(
            first_child_start(store.conn, 'cpu.utilization', 'host', 10), 5)
        self.assertEqual(
            min_child_start(store.conn, 'cpu.utilization', 'host', 10, 0), 5)
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 200)
        self.assertEqual(previous['bucket_start'], 160)
        newest_tied = latest_before(store.conn, 'cpu.utilization', 'host', 100)
        self.assertEqual(newest_tied['bucket_start'], 80)
        self.assertTrue(covers_slot(
            store.conn, 'cpu.utilization', 'host', 90, 10, 20))
        cost = ops()
        self.assertEqual(cost['full_scan'], 0)
        self.assertLess(cost['page_fetch'], 20)
        later = latest_before(store.conn, 'cpu.utilization', 'host', 70)
        self.assertEqual(later['bucket_start'], 5)


if __name__ == '__main__':
    unittest.main()
