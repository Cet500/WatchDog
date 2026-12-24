"""Compact 5 recovery: history, public reader, migrate, rollback and crashes.

Classic windows stay the source of truth until the swap. A reader of a
migrating or aborted file still sees the classic public history. A crash
during an open write, rollup or restore leaves the last committed peaks,
holes and ties. Compact is requested explicitly: the default store open
keeps a classic file in place.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    LAYOUT_NAME, MIGRATE_NAME, CompactError, begin_migration, copy_classic_batch,
    detect_layout, restore_classic,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest, read_series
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

_CPU_DISK = '''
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
[disk]
interval_seconds = 10
''' + _OFF.replace('[disk]\nenabled = false\n', '')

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

_HISTORY_COLUMNS = (
    'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
)


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


def _history_rows(path, metric='cpu.utilization', target_id='host', **kwargs):
    rows = read_history(path, metric, target_id=target_id, **kwargs)
    packed = []
    for row in rows:
        packed.append(tuple(row[name] for name in _HISTORY_COLUMNS))
    return packed


class CompactRecoveryTests(unittest.TestCase):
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

    def fill_classic(self, db_name, body=_CPU):
        store = self.open(body, db_name, layout='classic')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 99.5, None),))
        store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 1.25, None),))
        store.insert_window('cpu.utilization', 'host', 0, 20, 1.0, 40.0, 8.0, 2)
        store.insert_window('cpu.utilization', 'host', 5, 10, 1.0, 4.0, 5.0, 2)
        store.insert_window('cpu.utilization', 'other', 0, 10, 2.0, 9.0, 11.0, 2)
        path = store.config.storage.path
        kept = _windows(store.windows())
        history = _history_rows(path)
        latest = read_latest(path)
        series = read_series(path)
        cfg = store.config
        store.close()
        return path, kept, history, latest, series, cfg

    def test_default_open_does_not_migrate_classic_history(self):
        path, kept, history, latest, _series, cfg = self.fill_classic('default-classic.sqlite3')
        store = MetricsStore(cfg)
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'classic')
        self.assertEqual(
            store.conn.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'table')
        self.assertIsNone(store.conn.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone())
        self.assertEqual(_windows(store.windows()), kept)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path), latest)

    def test_migrate_keeps_public_history_latest_peaks_holes_and_series(self):
        path, kept, history, latest, series, cfg = self.fill_classic('migrate-reader.sqlite3')
        store = MetricsStore(cfg, layout='compact')
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(detect_layout(store.conn), 'compact')
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(_windows(store.windows()), kept)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path), latest)
        self.assertEqual(read_series(path), series)
        host = [row for row in store.windows() if row['target_id'] == 'host']
        self.assertEqual([row['bucket_start'] for row in host if row['bucket_seconds'] == 10], [0, 5, 20])
        self.assertEqual(max(row['value_max'] for row in host), 99.5)
        self.assertNotIn(10, [row['bucket_start'] for row in host])
        # [start, end) keeps every window that overlaps the half-open range.
        # [0, 10) ends at 10 and [20, 30) starts at 20, so they stay out.
        # [0, 20) and [5, 15) both overlap [10, 20).
        ranged = read_history(path, 'cpu.utilization', target_id='host', start=10, end=20)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in ranged],
            [(0, 20), (5, 10)])
        newest = read_history(path, 'cpu.utilization', target_id='host', limit=1, newest=True)
        self.assertEqual(newest[0]['bucket_start'], 20)
        after = read_history(
            path, 'cpu.utilization', target_id='host', after=(0, 20), limit=10)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in after],
            [(5, 10), (20, 10)])
        self.assertEqual(
            read_history(path, 'cpu.utilization', target_id='host', start=20, end=20), [])

    def test_rollback_and_remigrate_keep_the_same_reader_rows(self):
        path, kept, history, latest, series, cfg = self.fill_classic('roundtrip-reader.sqlite3')
        MetricsStore(cfg, layout='compact').close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        self.assertEqual(_windows(restored.windows()), kept)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path), latest)
        self.assertEqual(read_series(path), series)
        restored.close()
        again = MetricsStore(cfg, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(_windows(again.windows()), kept)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path)[0]['value'], 1.25)

    def test_history_limit_ties_survive_migrate_and_rollback(self):
        cfg = self.config(_CPU, 'ties.sqlite3')
        with MetricsStore(cfg, layout='classic') as store:
            store.commit_poll('cpu', 100, 10, 101, tuple(
                Observation('cpu.utilization', 20.0, None, target, target)
                for target in ('cpu:1', 'cpu:0')))
        seen = []
        newest = []
        for layout in ('classic', 'compact', 'classic', 'compact'):
            with MetricsStore(cfg, layout=layout):
                rows = read_history(cfg.storage.path, 'cpu.utilization', limit=1)
                seen.append(rows[0]['target_id'])
                newest.append(read_history(
                    cfg.storage.path, 'cpu.utilization', limit=1, newest=True)[0]['target_id'])
        self.assertEqual(seen, ['cpu:1', 'cpu:1', 'cpu:1', 'cpu:1'])
        self.assertEqual(newest, ['cpu:0', 'cpu:0', 'cpu:0', 'cpu:0'])

    def test_reader_during_migrating_sees_classic_history_not_the_partial_pack(self):
        path, kept, history, latest, _series, _cfg = self.fill_classic('migrating-reader.sqlite3')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        self.assertEqual(detect_layout(raw), 'migrating')
        self.assertEqual(copy_classic_batch(raw, 1), 1)
        raw.commit()
        packed = int(raw.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0]) + int(
            raw.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0])
        classic = int(raw.execute('SELECT COUNT(*) FROM windows').fetchone()[0])
        raw.close()
        self.assertGreater(classic, 1)
        self.assertGreaterEqual(packed, 1)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path), latest)
        self.assertEqual(
            [row[0] for row in history],
            [0, 0, 5, 20])
        stayed_history = read_history(path, 'cpu.utilization', target_id='host', limit=10)
        self.assertEqual(len(stayed_history), 4)
        self.assertEqual(max(row['max'] for row in stayed_history), 99.5)
        self.assertEqual(len(kept), 5)

    def test_reader_after_aborted_partial_copy_keeps_peaks_and_latest(self):
        path, kept, history, latest, _series, cfg = self.fill_classic('abort-reader.sqlite3')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        self.assertEqual(copy_classic_batch(raw, 2), 2)
        raw.commit()
        raw.close()
        stayed = MetricsStore(cfg)
        self.addCleanup(stayed.close)
        self.assertEqual(stayed._layout, 'classic')
        self.assertEqual(_windows(stayed.windows()), kept)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path), latest)
        self.assertIsNone(stayed.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='window_hot'").fetchone())

    def test_crash_mark_then_compact_open_recovers_reader_history(self):
        path, kept, history, latest, _series, cfg = self.fill_classic('crash-mark.sqlite3')
        raw = sqlite3.connect(path)
        raw.execute("INSERT INTO metadata(key, value) VALUES('layout', ?)", (MIGRATE_NAME,))
        raw.commit()
        raw.close()
        self.assertEqual(_history_rows(path), history)
        store = MetricsStore(cfg, layout='compact')
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(_windows(store.windows()), kept)
        self.assertEqual(_history_rows(path), history)
        self.assertEqual(read_latest(path), latest)

    def test_uncommitted_classic_write_does_not_survive_reopen(self):
        path, kept, history, latest, _series, cfg = self.fill_classic('crash-classic-write.sqlite3')
        raw = sqlite3.connect(path)
        raw.execute('BEGIN IMMEDIATE')
        raw.execute(
            '''INSERT INTO windows(
                   metric, target_id, bucket_start, bucket_seconds,
                   value_min, value_max, value_sum, sample_count)
               VALUES ('cpu.utilization', 'host', 40, 10, 7, 7, 7, 1)''')
        raw.close()
        self.assertEqual(_history_rows(path), history)
        store = MetricsStore(cfg, layout='classic')
        self.addCleanup(store.close)
        self.assertEqual(_windows(store.windows()), kept)
        self.assertEqual(read_latest(path), latest)
        self.assertNotIn(40, [row['bucket_start'] for row in store.windows()])

    def test_uncommitted_compact_write_does_not_survive_reopen(self):
        store = self.open(_CPU, 'crash-compact-write.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 8.5, None),))
        path = store.config.storage.path
        cfg = store.config
        kept = _windows(store.windows())
        history = _history_rows(path)
        latest = read_latest(path)
        store.conn.execute('BEGIN IMMEDIATE')
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)")
        store.conn.close()
        store.conn = None
        store.close()
        self.assertEqual(_history_rows(path), history)
        again = MetricsStore(cfg, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(_windows(again.windows()), kept)
        self.assertEqual(read_latest(path), latest)
        self.assertEqual(
            [row['bucket_start'] for row in again.windows()], [0])

    def test_uncommitted_restore_leaves_compact_history_readable(self):
        store = self.open(_CPU, 'crash-restore.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 6, None),))
        store.insert_window('cpu.utilization', 'host', 0, 20, 1, 40, 8, 2)
        path = store.config.storage.path
        cfg = store.config
        kept = _windows(store.windows())
        history = _history_rows(path)
        store.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        raw.execute('BEGIN IMMEDIATE')
        restore_classic(raw)
        raw.close()
        self.assertEqual(_history_rows(path), history)
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertEqual(
            raw.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(
            raw.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'view')
        raw.close()
        again = MetricsStore(cfg, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(_windows(again.windows()), kept)
        self.assertEqual(_history_rows(path), history)

    def test_rollup_crash_then_restore_keeps_child_peak_for_the_reader(self):
        store = self.open(_CPU, 'crash-rollup.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 12.125, 14.125, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        path = store.config.storage.path
        cfg = store.config
        snapshot = _windows(store.windows())
        history = _history_rows(path)

        def interrupt(_conn):
            raise RuntimeError('stop')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assertEqual(_windows(store.windows()), snapshot)
        self.assertEqual(_history_rows(path), history)
        store.close()
        reopened = MetricsStore(cfg, layout='compact')
        self.addCleanup(reopened.close)
        self.assertEqual(_windows(reopened.windows()), snapshot)
        self.assertEqual(reopened.rollup(120), 1)
        parent = next(row for row in reopened.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 12.125)
        kept = _windows(reopened.windows())
        history_after = _history_rows(path)
        reopened.close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_windows(restored.windows()), kept)
        self.assertEqual(_history_rows(path), history_after)
        peak = read_history(path, 'cpu.utilization', target_id='host', newest=True, limit=1)
        self.assertEqual(peak[0]['max'], 12.125)

    def test_closed_parent_still_rejects_late_sample_after_roundtrip(self):
        store = self.open(_CPU, 'closed-roundtrip.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 80, None),))
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 1, None),))
        self.assertEqual(store.rollup(120), 1)
        path = store.config.storage.path
        cfg = store.config
        before = _windows(store.windows())
        history = _history_rows(path)
        store.close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        restored.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 99, None),))
        self.assertEqual(_windows(restored.windows()), before)
        restored.close()
        packed = MetricsStore(cfg, layout='compact')
        self.addCleanup(packed.close)
        packed.commit_poll('cpu', 10, 10, 300, (Observation('cpu.utilization', 50, None),))
        self.assertEqual(_windows(packed.windows()), before)
        self.assertEqual(_history_rows(path), history)
        parent = next(row for row in packed.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 80)

    def test_retention_after_roundtrip_keeps_later_peak(self):
        store = self.open(_RETENTION, 'retention-roundtrip.sqlite3', layout='classic')
        values = (1, 2, 3, 4, 99, 6, 7, 8)
        for index, value in enumerate(values):
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
        path = store.config.storage.path
        cfg = store.config
        store.close()
        packed = MetricsStore(cfg, layout='compact')
        self.addCleanup(packed.close)
        self.assertEqual(packed.rollup(100), 0)
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [40, 50, 60, 70])
        packed.close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(
            [row['bucket_start'] for row in restored.windows()], [40, 50, 60, 70])
        history = read_history(path, 'cpu.utilization', target_id='host')
        self.assertEqual(max(row['max'] for row in history), 99)
        self.assertEqual([row['bucket_start'] for row in history], [40, 50, 60, 70])

    def test_disk_latency_peak_survives_migrate_reader_and_rollback(self):
        store = self.open(_CPU_DISK, 'disk-peak.sqlite3', layout='classic')
        store.insert_window('disk.coverage_seconds', 'disk:sda', 0, 10, 5.0053, 5.0053, 5.0053, 1)
        store.insert_window('disk.io_time_seconds', 'disk:sda', 0, 10, 21.17, 21.17, 21.17, 1)
        store.insert_window(
            'disk.write_latency_seconds', 'disk:sda', 0, 10, 12.125, 12.125, 12.125, 1)
        store.insert_window('disk.coverage_seconds', 'disk:sda', 10, 10, 43.37, 43.37, 43.37, 1)
        path = store.config.storage.path
        cfg = store.config
        kept = _windows(store.windows())
        store.close()
        packed = MetricsStore(cfg, layout='compact')
        self.addCleanup(packed.close)
        self.assertEqual(_windows(packed.windows()), kept)
        latency = read_history(path, 'disk.write_latency_seconds', target_id='disk:sda')
        self.assertEqual(latency[0]['max'], 12.125)
        coverage = read_history(path, 'disk.coverage_seconds', target_id='disk:sda')
        self.assertEqual([row['max'] for row in coverage], [5.0053, 43.37])
        io_time = read_history(path, 'disk.io_time_seconds', target_id='disk:sda')
        self.assertEqual(io_time[0]['max'], 21.17)
        packed.close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_windows(restored.windows()), kept)
        self.assertEqual(
            read_history(path, 'disk.write_latency_seconds', target_id='disk:sda')[0]['max'],
            12.125)

    def test_corrupt_restore_keeps_compact_reader_and_refuses_classic_open(self):
        store = self.open(_CPU, 'corrupt-restore.sqlite3')
        for index in range(8):
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10,
                float(index + 1), float(index + 1), float(index + 1), 1)
        path = store.config.storage.path
        cfg = store.config
        history = _history_rows(path)
        store.close()
        raw = sqlite3.connect(path)
        raw.execute('UPDATE window_cold SET ord0=0 WHERE present=255')
        raw.commit()
        raw.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(cfg, layout='classic')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertEqual(
            raw.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(
            raw.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'view')
        raw.close()
        self.assertEqual(_history_rows(path), history)
        stayed = MetricsStore(cfg, layout='compact')
        self.addCleanup(stayed.close)
        self.assertEqual(stayed._layout, 'compact')
        self.assertEqual(len(stayed.windows()), 8)

    def test_missing_packed_table_refuses_open_and_keeps_layout_token(self):
        store = self.open(_CPU, 'missing-hot.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 4, 4, 4, 1)
        path = store.config.storage.path
        cfg = store.config
        store.close()
        raw = sqlite3.connect(path)
        raw.execute('DROP TABLE window_hot')
        raw.commit()
        raw.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(cfg, layout='compact')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertEqual(
            raw.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertIsNone(raw.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='window_hot'").fetchone())
        raw.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(cfg)
        raw = sqlite3.connect(path)
        self.assertIsNone(raw.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='window_hot'").fetchone())
        raw.close()

    def test_missing_cold_or_series_table_refuses_open_without_recreating(self):
        for table in ('window_cold', 'series_keys'):
            store = self.open(_CPU, f'missing-{table}.sqlite3')
            store.insert_window('cpu.utilization', 'host', 0, 10, 4, 4, 4, 1)
            path = store.config.storage.path
            cfg = store.config
            store.close()
            raw = sqlite3.connect(path)
            raw.execute(f'DROP TABLE {table}')
            raw.commit()
            raw.close()
            with self.assertRaises(MetricsStorageError):
                MetricsStore(cfg, layout='compact')
            raw = sqlite3.connect(path)
            raw.row_factory = sqlite3.Row
            self.assertEqual(
                raw.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
                LAYOUT_NAME)
            self.assertIsNone(raw.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone())
            raw.close()

    def test_detect_layout_refuses_compact_token_without_packed_tables(self):
        store = self.open(_CPU, 'detect-missing-hot.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 4, 4, 4, 1)
        path = store.config.storage.path
        store.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        raw.execute('DROP TABLE window_hot')
        raw.commit()
        with self.assertRaises(CompactError) as raised:
            detect_layout(raw)
        self.assertEqual(str(raised.exception), 'unsupported metrics layout')
        raw.close()

    def test_corrupt_count_blocks_rollback_and_keeps_compact_layout(self):
        store = self.open(_CPU, 'corrupt-count.sqlite3')
        for index in range(8):
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10,
                float(index + 1), float(index + 9), float(index + 1), 1)
        path = store.config.storage.path
        cfg = store.config
        store.close()
        raw = sqlite3.connect(path)
        raw.execute('UPDATE window_cold SET cnt0=0 WHERE present=255')
        raw.commit()
        raw.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(cfg, layout='classic')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertEqual(
            raw.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(
            raw.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'view')
        raw.close()
        history = read_history(path, 'cpu.utilization', target_id='host')
        self.assertEqual(history[0]['bucket_start'], 0)
        self.assertEqual(history[0]['count'], 0)
        stayed = MetricsStore(cfg, layout=None)
        self.addCleanup(stayed.close)
        self.assertEqual(stayed._layout, 'compact')
        self.assertEqual(len(stayed.windows()), 8)


if __name__ == '__main__':
    unittest.main()
