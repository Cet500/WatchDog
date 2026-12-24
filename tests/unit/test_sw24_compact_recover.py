"""Recovery errors: interrupted migrate, abort, restore, and corrupt packed pages.

Classic windows stay the source of truth until the swap. An interrupted pack is
discarded on the next open. A restore that cannot rebuild every row leaves the
compact file intact.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    LAYOUT_NAME, MIGRATE_NAME, abort_migration, begin_migration, copy_classic_batch,
    detect_layout, latest_before,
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


class CompactRecoverTests(unittest.TestCase):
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

    def classic_file(self, db_name):
        store = self.open(_CPU, db_name, layout='classic')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 0, 20, 7, 7, 7, 1)
        store.insert_window('cpu.utilization', 'host', 5, 10, 3, 8, 11, 2)
        store.insert_window('cpu.utilization', 'host', 20, 10, 2, 9, 4, 2)
        path = store.config.storage.path
        kept = _windows(store.windows())
        cfg = store.config
        store.close()
        return path, kept, cfg

    def test_migrating_mark_is_aborted_and_requested_compact_recopies(self):
        path, kept, _cfg = self.classic_file('crash-mark.sqlite3')
        raw = sqlite3.connect(path)
        raw.execute("INSERT INTO metadata(key, value) VALUES('layout', ?)", (MIGRATE_NAME,))
        raw.commit()
        raw.close()
        store = self.open(_CPU, 'crash-mark.sqlite3')
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(_windows(store.windows()), kept)
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual(previous['value_min'], 7.0)

    def test_interrupted_copy_aborts_to_classic_then_migrates_cleanly(self):
        path, kept, _cfg = self.classic_file('partial-copy.sqlite3')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        self.assertEqual(detect_layout(raw), 'migrating')
        self.assertEqual(copy_classic_batch(raw, 1), 1)
        raw.commit()
        raw.close()
        stayed = self.open(_CPU, 'partial-copy.sqlite3', layout=None)
        self.assertEqual(stayed._layout, 'classic')
        self.assertEqual(_windows(stayed.windows()), kept)
        self.assertIsNone(stayed.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='window_hot'").fetchone())
        stayed.close()
        migrated = self.open(_CPU, 'partial-copy.sqlite3')
        self.assertEqual(migrated._layout, 'compact')
        self.assertEqual(_windows(migrated.windows()), kept)
        self.assertEqual(
            str(migrated.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
        self.assertEqual(int(migrated.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)

    def test_explicit_abort_keeps_classic_rows_peaks_and_equal_starts(self):
        path, kept, _cfg = self.classic_file('abort.sqlite3')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        self.assertEqual(copy_classic_batch(raw, 2), 2)
        abort_migration(raw)
        raw.commit()
        raw.close()
        stayed = self.open(_CPU, 'abort.sqlite3', layout='classic')
        self.assertEqual(_windows(stayed.windows()), kept)
        history = read_history(
            stayed.config.storage.path, 'cpu.utilization', target_id='host', limit=1)
        self.assertEqual(history[0]['bucket_start'], 0)

    def test_corrupt_classic_window_aborts_migration_and_keeps_the_rowid_table(self):
        path, kept, cfg = self.classic_file('corrupt-classic.sqlite3')
        raw = sqlite3.connect(path)
        raw.execute("UPDATE windows SET value_sum=? WHERE bucket_start=20", (float('inf'),))
        raw.commit()
        raw.close()
        with self.assertRaises(MetricsStorageError) as raised:
            MetricsStore(cfg, layout='compact')
        self.assertEqual(str(raised.exception), 'classic window is corrupt')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        self.assertEqual(
            raw.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'table')
        self.assertIsNone(raw.execute(
            "SELECT value FROM metadata WHERE key='layout'").fetchone())
        raw.close()
        stayed = self.open(_CPU, 'corrupt-classic.sqlite3', layout='classic')
        self.assertEqual(stayed._layout, 'classic')
        self.assertEqual(len(stayed.windows()), len(kept))

    def test_migrating_file_with_a_corrupt_copy_cursor_aborts_then_recopies(self):
        path, kept, cfg = self.classic_file('bad-cursor.sqlite3')
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        begin_migration(raw)
        raw.execute("UPDATE metadata SET value='broken' WHERE key='layout_copy'")
        raw.commit()
        raw.close()
        store = MetricsStore(cfg, layout='compact')
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(_windows(store.windows()), kept)

    def test_restore_then_remigrate_keeps_ties_peaks_and_unaligned_rows(self):
        packed = self.open(_CPU, 'roundtrip.sqlite3')
        packed.insert_window('cpu.utilization', 'host', 0, 20, 1, 40, 8, 2)
        packed.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 4, 2)
        packed.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
        packed.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
        kept = _windows(packed.windows())
        path = packed.config
        packed.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_windows(restored.windows()), kept)
        restored.close()
        again = MetricsStore(path, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(_windows(again.windows()), kept)
        previous = latest_before(again.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual(previous['value_max'], 40)
        history = read_history(
            path.storage.path, 'cpu.utilization', target_id='host', start=0, end=40, limit=10)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in history],
            [(0, 10), (0, 20), (5, 10)])

    def test_restore_of_corrupt_pages_rolls_back_and_keeps_compact_layout(self):
        packed = self.open(_CPU, 'restore-corrupt.sqlite3')
        for index in range(8):
            packed.insert_window(
                'cpu.utilization', 'host', index * 10, 10,
                float(index + 1), float(index + 1), float(index + 1), 1)
        path = packed.config.storage.path
        cfg = packed.config
        packed.close()
        raw = sqlite3.connect(path)
        raw.execute("UPDATE window_cold SET ord0=0 WHERE present=255")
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

    def test_compact_open_without_layout_keeps_the_packed_file(self):
        packed = self.open(_CPU, 'keep-compact.sqlite3')
        packed.insert_window('cpu.utilization', 'host', 0, 10, 4, 4, 4, 1)
        kept = _windows(packed.windows())
        packed.close()
        again = self.open(_CPU, 'keep-compact.sqlite3', layout=None)
        self.assertEqual(again._layout, 'compact')
        self.assertEqual(_windows(again.windows()), kept)

    def test_classic_request_on_classic_file_does_not_pack(self):
        classic = self.open(_CPU, 'stay-classic.sqlite3', layout='classic')
        classic.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        classic.close()
        again = self.open(_CPU, 'stay-classic.sqlite3', layout='classic')
        self.assertEqual(again._layout, 'classic')
        self.assertEqual(
            again.conn.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'table')

    def test_unknown_layout_token_refuses_open(self):
        packed = self.open(_CPU, 'unknown-token.sqlite3')
        path = packed.config.storage.path
        cfg = packed.config
        packed.close()
        raw = sqlite3.connect(path)
        raw.execute("UPDATE metadata SET value='compact-pages-v1' WHERE key='layout'")
        raw.commit()
        raw.close()
        with self.assertRaises(MetricsStorageError) as raised:
            MetricsStore(cfg)
        self.assertEqual(str(raised.exception), 'unsupported metrics layout')

    def test_rollup_rollback_survives_reopen_and_classic_restore(self):
        store = self.open(_CPU, 'reopen-roll.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        snapshot = _windows(store.windows())

        def interrupt(_conn):
            raise RuntimeError('stop')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assertEqual(_windows(store.windows()), snapshot)
        self.assertEqual(store.rollup(120), 1)
        kept = _windows(store.windows())
        cfg = store.config
        store.close()
        reopened = MetricsStore(cfg, layout='compact')
        self.addCleanup(reopened.close)
        self.assertEqual(_windows(reopened.windows()), kept)
        reopened.close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(_windows(restored.windows()), kept)


if __name__ == '__main__':
    unittest.main()
