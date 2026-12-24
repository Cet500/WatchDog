"""Compact window pages on top of the e4be48e Metrics store.

The public views, reader, peaks, gaps, late samples, retention and FULL/WAL stay
the same. Classic files open and migrate in short batches. Rollup reads packed
pages directly instead of expanding a JSON view.
"""
import inspect
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import HOT_SLOTS, LAYOUT_NAME, delete_window
from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest
from watch_dog.metrics.runner import _FAST_BATCH_DELAY, run_metrics
from watch_dog.metrics.sources import Observation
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

_CPU_MEMORY = '''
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
interval_seconds = 10
''' + _OFF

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

_HISTORY_COLUMNS = [
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
]


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


def _history(path, metric='cpu.utilization', target='host'):
    rows = read_history(path, metric, target_id=target, start=0, end=10 ** 12, limit=1000)
    return [
        (
            int(row['bucket_start']), int(row['bucket_end']), int(row['bucket_seconds']),
            float(row['min']), float(row['max']), float(row['sum']), int(row['count']),
            float(row['average']),
        )
        for row in rows
    ]


class CompactLayoutTests(unittest.TestCase):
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

    def test_december_batch_base_stays_in_place(self):
        self.assertEqual(_FAST_BATCH_DELAY, 0.25)
        self.assertIs(inspect.signature(run_metrics).parameters['combine_fast'].default, True)

    def test_default_open_keeps_the_classic_rowid_table(self):
        store = MetricsStore(self.config(_CPU, 'default.sqlite3'))
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'classic')
        sql = store.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        self.assertIn('PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds)', sql)
        self.assertEqual(store.conn.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'table')

    def test_new_database_is_compact_wal_full_and_keeps_public_history(self):
        store = self.open(_CPU, 'fresh.sqlite3')
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(store.conn.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone()[0], LAYOUT_NAME)
        self.assertEqual(store.conn.execute(
            "SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(store.conn.execute(
            "SELECT value FROM metadata WHERE key='product_id'").fetchone()[0], PRODUCT_ID)
        self.assertEqual(store.conn.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'view')
        self.assertEqual(str(store.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
        self.assertEqual(int(store.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)
        columns = [row[1] for row in store.conn.execute('PRAGMA table_info(metrics_history_v1)')]
        self.assertEqual(columns, _HISTORY_COLUMNS)
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 4.5, None),))
        self.assertEqual(_history(store.config.storage.path), [
            (0, 10, 10, 4.5, 4.5, 4.5, 1, 4.5)])

    def test_classic_file_migrates_in_batches_and_keeps_history(self):
        classic = self.open(_CPU, 'legacy.sqlite3', layout='classic')
        classic.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 99.5, None),))
        classic.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 1.25, None),))
        classic.insert_window('cpu.utilization', 'host', 80, 10, 0.5, 40.0, 12.5, 3)
        kept = _windows(classic.windows())
        path = classic.config.storage.path
        classic.close()
        raw = sqlite3.connect(path)
        self.assertEqual(raw.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'table')
        raw.close()
        stayed = self.open(_CPU, 'legacy.sqlite3', layout=None)
        self.assertEqual(stayed._layout, 'classic')
        stayed.close()
        migrated = self.open(_CPU, 'legacy.sqlite3')
        self.assertEqual(migrated._layout, 'compact')
        self.assertEqual(_windows(migrated.windows()), kept)
        self.assertEqual(_history(path)[0][4], 99.5)
        self.assertEqual(read_latest(path)[0]['value'], 1.25)
        migrated.close()
        again = self.open(_CPU, 'legacy.sqlite3', layout=None)
        self.assertEqual(_windows(again.windows()), kept)

    def test_explicit_classic_layout_still_opens_and_writes_a_rowid_table(self):
        store = self.open(_CPU, 'classic.sqlite3', layout='classic')
        self.assertEqual(store._layout, 'classic')
        sql = store.conn.execute("SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        self.assertIn('PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds)', sql)
        self.assertNotIn('WITHOUT ROWID', sql.upper())
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 3, None),))
        self.assertEqual(store.windows()[0]['value_max'], 3)

    def test_restore_classic_rebuilds_the_rowid_table_for_rollback(self):
        store = self.open(_CPU, 'rollback.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 8, None),))
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 2, None),))
        kept = _windows(store.windows())
        path = store.config
        store.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        self.assertEqual(_windows(restored.windows()), kept)
        self.assertEqual(restored.conn.execute(
            "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0], 'table')
        self.assertIsNone(restored.conn.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone())

    def test_past_slots_gaps_late_samples_and_peaks_match_classic(self):
        classic = self.open(_CPU, 'hist-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'hist-compact.sqlite3')
        for store in (classic, packed):
            store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 99.5, None),))
            store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 1.25, None),))
            store.commit_poll('cpu', 30, 10, 130, (Observation('cpu.utilization', 1.1, None),))
            store.commit_poll('cpu', 0, 10, 999, (Observation('cpu.utilization', 5, None),))
            store.commit_poll('cpu', 40, 10, 140, (Observation('cpu.utilization', 1.1, None),))
            store.insert_window('cpu.utilization', 'host', 80, 10, 0.5, 40.0, 12.5, 3)
            store.insert_window('cpu.utilization', 'other', 5, 10, 1.0, 4.0, 5.0, 2)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        self.assertEqual(_history(classic.config.storage.path), _history(packed.config.storage.path))
        host = [
            row for row in packed.windows()
            if row['metric'] == 'cpu.utilization' and row['target_id'] == 'host']
        self.assertEqual([row['bucket_start'] for row in host], [0, 10, 30, 40, 80])
        self.assertGreater(max(row['value_max'] for row in host), 1.25)

    def test_rollup_keeps_each_target_peak_and_rolls_back_together(self):
        classic = self.open(_CPU_MEMORY, 'roll-classic.sqlite3', layout='classic')
        packed = self.open(_CPU_MEMORY, 'roll-compact.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
            store.insert_window('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)
            store.insert_window('memory.used', 'host', 0, 10, 4, 4, 4, 1)
            store.insert_window('memory.used', 'host', 10, 10, 6, 6, 6, 1)
            snapshot = _windows(store.windows())

            def interrupt(_conn, _snapshot=snapshot):
                raise RuntimeError('stop')

            store.after_parent_insert = interrupt
            with self.assertRaises(RuntimeError):
                store.rollup(120)
            store.after_parent_insert = None
            self.assertEqual(_windows(store.windows()), snapshot)
            self.assertEqual(store.rollup(120), 2)
            store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 50, None),))
            store.commit_poll('cpu', 20, 10, 220, (Observation('cpu.utilization', 3, None),))
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        parents = [
            row for row in packed.windows()
            if row['metric'] == 'cpu.utilization' and row['bucket_seconds'] == 20]
        self.assertEqual(len(parents), 1)
        self.assertEqual(
            (parents[0]['value_min'], parents[0]['value_max'], parents[0]['value_sum'],
             parents[0]['sample_count']),
            (2, 20, 30, 3))

    def test_closed_range_rejects_a_late_child_and_keeps_the_peak(self):
        store = self.open(_CPU, 'closed.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 80, None),))
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 1, None),))
        self.assertEqual(store.rollup(120), 1)
        before = _windows(store.windows())
        store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 99, None),))
        self.assertEqual(_windows(store.windows()), before)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 80)

    def test_retention_punches_a_hole_and_keeps_the_later_peak(self):
        classic = self.open(_RETENTION, 'ret-classic.sqlite3', layout='classic')
        packed = self.open(_RETENTION, 'ret-compact.sqlite3')
        values = (1, 2, 3, 4, 99, 6, 7, 8)
        for store in (classic, packed):
            for index, value in enumerate(values):
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
            self.assertEqual(store.rollup(100), 0)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [40, 50, 60, 70])
        self.assertEqual(max(row['value_max'] for row in packed.windows()), 99)
        latest = read_latest(packed.config.storage.path)
        self.assertEqual(latest, [])

    def test_direct_sql_insert_and_delete_reach_the_packed_pages(self):
        store = self.open(_CPU, 'sql.sqlite3')
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)")
        store.conn.commit()
        self.assertEqual(_windows(store.windows()), [
            ('cpu.utilization', 'host', 0, 10, 1.0, 4.0, 5.0, 1)])
        store.conn.execute(
            "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=0")
        store.conn.commit()
        self.assertEqual(store.windows(), [])

    def test_before_aggregate_sql_insert_is_folded_with_the_poll_sample(self):
        store = self.open(_CPU, 'hook.sqlite3')
        store.commit_poll('cpu', 0, 10, 0, (Observation('cpu.utilization', 2, None),))

        def plant(conn):
            conn.execute(
                '''INSERT INTO windows(
                       metric, target_id, bucket_start, bucket_seconds,
                       value_min, value_max, value_sum, sample_count)
                   VALUES ('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)''')

        store.before_aggregate = plant
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (2, 20, 22, 2))

    def test_duplicate_batch_rolls_back_and_non_finite_is_rejected(self):
        store = self.open(_CPU, 'conflict.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        before = _windows(store.windows())
        with self.assertRaises(sqlite3.IntegrityError):
            store.insert_windows((
                ('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1),
                ('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1),
            ))
        self.assertEqual(_windows(store.windows()), before)
        with self.assertRaises(sqlite3.IntegrityError):
            store.insert_window('cpu.utilization', 'host', 20, 10, float('inf'), 1, 1, 1)
        self.assertEqual(_windows(store.windows()), before)
        with self.assertRaises(MetricsStorageError):
            store.insert_window('cpu.utilization', 'host', 20, 10, 1, 1, 1, 0)

    def test_out_of_order_unaligned_and_negative_slots_stay_discrete(self):
        classic = self.open(_CPU, 'order-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'order-compact.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 80, 10, 1, 1, 1, 1)
            store.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 4, 2)
            store.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
            store.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))

    def test_boundary_floats_survive_the_public_reader(self):
        store = self.open(_CPU, 'edge.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 0.1, 0.1, 0.1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, -0.0, -0.0, -0.0, 1)
        store.insert_window('cpu.utilization', 'other', -3600, 3600, -40.0, 150.0, 10.0, 3)
        history = read_history(store.config.storage.path, 'cpu.utilization', target_id='host')
        self.assertEqual(history[0]['min'], 0.1)
        self.assertEqual(history[1]['min'], -0.0)
        other = read_history(store.config.storage.path, 'cpu.utilization', target_id='other')
        self.assertEqual(other[0]['bucket_start'], -3600)
        self.assertEqual(other[0]['max'], 150.0)
        self.assertEqual(other[0]['count'], 3)

    def test_sealed_hole_can_be_filled_without_copying_neighbors(self):
        store = self.open(_CPU, 'hole.sqlite3')
        for index in range(HOT_SLOTS):
            value = 99 if index == 1 else float(index + 1)
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)

        def drop():
            self.assertTrue(delete_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        store._tx(drop)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 77, 80, 2)
        rows = store.windows()
        replaced = next(row for row in rows if row['bucket_start'] == 10)
        self.assertEqual(
            (replaced['value_min'], replaced['value_max'], replaced['value_sum'], replaced['sample_count']),
            (3, 77, 80, 2))
        self.assertEqual(rows[0]['value_max'], 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)

    def test_hot_pages_hold_more_than_one_series(self):
        store = self.open(_CPU, 'pages.sqlite3')
        series = 12
        store.insert_windows(tuple(
            (f'metric.{index:02d}', 'host', 0, 10, 1.0, 9.0, 1.0, 1)
            for index in range(series)))
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], series)
        peak = store.conn.execute(
            '''SELECT MAX("max") FROM metrics_history_v1 WHERE metric='metric.03' ''').fetchone()[0]
        self.assertEqual(peak, 9.0)

    def test_volume_presence_follows_packed_slots(self):
        store = self.open(_CPU, 'volume.sqlite3')
        pair = ('volume.free', 'volume.available')
        self.assertFalse(store._has_volume_windows('fs-root', pair))
        store.insert_window('volume.free', 'fs-root', 0, 60, 5, 5, 5, 1)
        self.assertTrue(store._has_volume_windows('fs-root', pair))
        store.conn.execute("DELETE FROM windows WHERE target_id='fs-root'")
        store.conn.commit()
        self.assertFalse(store._has_volume_windows('fs-root', pair))

    def test_smart_previous_value_uses_the_newest_prior_slot(self):
        body = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 3600
[cpu]
enabled = false
[memory]
enabled = false
''' + _OFF.replace('[smart]\nenabled = false\n', '[smart]\ninterval_seconds = 3600\n')
        store = self.open(body, 'smart.sqlite3')
        target = 'smart:/dev/sda'
        store.insert_window('smart.reallocated', target, 0, 3600, 10, 10, 10, 1)
        store.insert_window('smart.reallocated', target, 3600, 3600, 12, 12, 12, 1)
        store.commit_poll('smart', 7200, 3600, 7200, (
            Observation('smart.reallocated', 11, None, target, 'sda'),))
        reasons = [
            row[0] for row in store.conn.execute(
                'SELECT reason FROM smart_baselines ORDER BY observed_at')]
        self.assertEqual(reasons, ['decrease'])

    def test_migrating_mark_aborts_back_to_the_classic_table(self):
        classic = self.open(_CPU, 'crash.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        path = classic.config.storage.path
        classic.close()
        raw = sqlite3.connect(path)
        raw.execute("INSERT INTO metadata(key, value) VALUES('layout', 'compact-migrating-v2')")
        raw.commit()
        raw.close()
        store = self.open(_CPU, 'crash.sqlite3')
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(store.windows()[0]['bucket_start'], 0)


if __name__ == '__main__':
    unittest.main()
