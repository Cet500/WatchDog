"""Exact bounds skip empty compact work without changing stored history.

A current slot past the newest parent end is not closed. Empty rollup stages
and retention stop at the recorded width starts. Parent aggregates still keep
peaks, gaps, late rejection, LIMIT ties, WAL FULL and layout restore.
"""
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    covers_slot, forget_bounds, metric_child_groups, metric_min_start,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history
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
[[storage.stages]]
start_age_seconds = 400
bucket_seconds = 40
[cpu]
interval_seconds = 10
[memory]
enabled = false
''' + _OFF

_CPU_TWO = '''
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
[cores]
interval_seconds = 10
''' + _OFF.replace('[cores]\nenabled = false\n', '')

_RETENTION = '''
[storage]
path = "__DB__"
retention_seconds = 60
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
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


class CompactBoundTests(unittest.TestCase):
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

    def test_current_slot_stays_open_and_late_closed_slot_keeps_the_peak(self):
        classic = self.open(_CPU, 'bound-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'bound-compact.sqlite3')
        for store in (classic, packed):
            store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 80, None),))
            store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 1, None),))
            self.assertEqual(store.rollup(120), 1)
            store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 3, None),))
            store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 99, None),))
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        self.assertFalse(covers_slot(
            packed.conn, 'cpu.utilization', 'host', 20, 10, 40))
        self.assertTrue(covers_slot(
            packed.conn, 'cpu.utilization', 'host', 10, 10, 40))
        parent = next(row for row in packed.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 80)
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows() if row['bucket_seconds'] == 10],
            [20])

    def test_deleted_parent_reopens_the_range_and_keeps_the_later_peak(self):
        store = self.open(_CPU, 'reopen.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 11, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 4, 4, 4, 1)
        store.insert_window('cpu.utilization', 'host', 40, 10, 7, 7, 7, 1)
        self.assertEqual(store.rollup(120), 1)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))

        def punch():
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_seconds=20")

        store._tx(punch)
        self.assertFalse(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 11, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 4, 4, 4, 1)
        kept = [
            (row['bucket_start'], row['bucket_seconds'], row['value_max'])
            for row in store.windows()]
        self.assertEqual(kept, [(0, 10, 9), (10, 10, 4), (40, 10, 7)])

    def test_empty_later_stage_does_not_hide_ready_parents_or_peaks(self):
        classic = self.open(_CPU, 'stage-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'stage-compact.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 0, 10, 1, 5, 6, 2)
            store.insert_window('cpu.utilization', 'host', 10, 10, 8, 8, 8, 1)
            self.assertEqual(store.rollup(120), 1)
            self.assertEqual(store.rollup(120), 0)
            self.assertEqual(store.rollup(200), 0)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        rows = packed.windows()
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds']) for row in rows],
            [(0, 20)])
        self.assertEqual(rows[0]['value_max'], 8)

    def test_metric_wide_rollup_matches_classic_target_order_and_peaks(self):
        classic = self.open(_CPU_TWO, 'wide-classic.sqlite3', layout='classic')
        packed = self.open(_CPU_TWO, 'wide-compact.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.core.utilization', 'core:1', 0, 10, 1, 4, 5, 2)
            store.insert_window('cpu.core.utilization', 'core:0', 0, 10, 2, 9, 11, 2)
            store.insert_window('cpu.core.utilization', 'core:1', 10, 10, 3, 3, 3, 1)
            store.insert_window('cpu.core.utilization', 'core:0', 10, 10, 6, 6, 6, 1)
        history = read_history(
            packed.config.storage.path, 'cpu.core.utilization', limit=1)
        self.assertEqual(history[0]['target_id'], 'core:1')
        self.assertEqual(
            metric_min_start(packed.conn, 'cpu.core.utilization', 10, 0, 20), 0)
        groups = metric_child_groups(
            packed.conn, 'cpu.core.utilization', 10, 0, 20)
        self.assertEqual([group['target_id'] for group in groups], ['core:0', 'core:1'])
        self.assertEqual(groups[0]['value_max'], 9)
        self.assertEqual(groups[1]['value_max'], 4)
        for store in (classic, packed):
            self.assertEqual(store.rollup(120), 2)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        parents = [
            row for row in packed.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(
            [(row['target_id'], row['value_max']) for row in parents],
            [('core:0', 9), ('core:1', 4)])

    def test_retention_bound_keeps_young_peaks_and_still_drops_expired_rows(self):
        classic = self.open(_RETENTION, 'ret-bound-classic.sqlite3', layout='classic')
        packed = self.open(_RETENTION, 'ret-bound-compact.sqlite3')
        values = (1, 2, 3, 4, 99, 6, 7, 8)
        for store in (classic, packed):
            for index, value in enumerate(values):
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
            self.assertEqual(store.rollup(50), 0)
            self.assertEqual(
                [row['bucket_start'] for row in store.windows()],
                [0, 10, 20, 30, 40, 50, 60, 70])
            self.assertEqual(store.rollup(100), 0)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [40, 50, 60, 70])
        self.assertEqual(max(row['value_max'] for row in packed.windows()), 99)

    def test_sql_parent_insert_closes_the_range_after_commit(self):
        store = self.open(_CPU, 'sql-close.sqlite3')
        store.insert_window('cpu.utilization', 'host', 40, 10, 1, 1, 1, 1)
        self.assertFalse(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 20, 2, 9, 11, 2)")
        store.conn.commit()
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        store.commit_poll('cpu', 0, 10, 300, (Observation('cpu.utilization', 50, None),))
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 9)
        self.assertEqual(
            [row['bucket_start'] for row in store.windows() if row['bucket_seconds'] == 10],
            [40])

    def test_rollback_rebuilds_closed_bound_and_restore_keeps_history(self):
        store = self.open(_CPU, 'bound-rollback.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        self.assertEqual(store.rollup(120), 1)
        kept = _windows(store.windows())

        def boom():
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_seconds=20")
            self.assertFalse(covers_slot(
                store.conn, 'cpu.utilization', 'host', 0, 10, 40))
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertEqual(_windows(store.windows()), kept)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        path = store.config
        store.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_windows(restored.windows()), kept)
        restored.close()
        again = MetricsStore(path, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(_windows(again.windows()), kept)
        self.assertEqual(str(again.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
        self.assertEqual(int(again.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)
        forget_bounds(again.conn)
        self.assertTrue(covers_slot(again.conn, 'cpu.utilization', 'host', 10, 10, 40))

    def test_gap_late_sample_and_limit_order_match_classic(self):
        classic = self.open(_CPU, 'gap-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'gap-compact.sqlite3')
        for store in (classic, packed):
            store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 99.5, None),))
            store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 1.1, None),))
            store.commit_poll('cpu', 0, 10, 999, (Observation('cpu.utilization', 5, None),))
            store.insert_window('cpu.utilization', 'host', 5, 10, 1.0, 4.0, 5.0, 2)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        host = [
            row['bucket_start'] for row in packed.windows()
            if row['target_id'] == 'host']
        self.assertEqual(host, [0, 5, 20])
        newest = read_history(
            packed.config.storage.path, 'cpu.utilization', target_id='host',
            limit=1, newest=True)
        self.assertEqual(newest[0]['bucket_start'], 20)
        self.assertEqual(newest[0]['max'], 1.1)


if __name__ == '__main__':
    unittest.main()
