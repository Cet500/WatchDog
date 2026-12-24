"""Compact 5 packed pages: layout token, discrete slots, public history.

A compact file keeps ``windows`` as a view over hot and cold pages. Holes stay
holes, REAL values stay IEEE numbers, and ``metrics_history_v1`` still returns
one row per stored sample.
"""
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, LAYOUT_NAME, MIGRATE_NAME, CompactError, append_window, child_span,
    delete_window, delete_window_range, detect_layout, first_child_start,
    has_metric_windows, has_window, latest_before, list_windows, min_child_start,
    window_targets,
)
from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest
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


class CompactFiveLayoutTests(unittest.TestCase):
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

    def test_layout_tokens_and_new_compact_file_publish_the_public_view(self):
        self.assertEqual(LAYOUT_NAME, 'compact-pages-v2')
        self.assertEqual(MIGRATE_NAME, 'compact-migrating-v2')
        self.assertEqual(HOT_SLOTS, 8)
        store = self.open(_CPU, 'fresh.sqlite3')
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(detect_layout(store.conn), 'compact')
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0],
            SCHEMA_VERSION)
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='product_id'").fetchone()[0],
            PRODUCT_ID)
        self.assertEqual(
            store.conn.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'view')
        self.assertEqual(
            store.conn.execute(
                "SELECT type FROM sqlite_master WHERE name='window_hot'").fetchone()[0],
            'table')
        columns = [row[1] for row in store.conn.execute('PRAGMA table_info(metrics_history_v1)')]
        self.assertEqual(columns, _HISTORY_COLUMNS)
        self.assertEqual(str(store.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
        self.assertEqual(int(store.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 4.5, None),))
        history = read_history(store.config.storage.path, 'cpu.utilization', target_id='host')
        self.assertEqual(history[0]['min'], 4.5)
        self.assertEqual(history[0]['average'], 4.5)
        self.assertEqual(read_latest(store.config.storage.path)[0]['value'], 4.5)

    def test_unsupported_layout_argument_is_rejected(self):
        with self.assertRaises(MetricsStorageError) as raised:
            MetricsStore(self.config(_CPU, 'bad-layout.sqlite3'), layout='packed')
        self.assertEqual(str(raised.exception), 'unsupported metrics layout')

    def test_eight_aligned_slots_seal_into_one_cold_page(self):
        store = self.open(_CPU, 'seal.sqlite3')
        for index in range(HOT_SLOTS):
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10,
                float(index + 1), float(index + 1), float(index + 1), 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)
        present = store.conn.execute('SELECT present FROM window_cold').fetchone()[0]
        self.assertEqual(int(present), 255)
        self.assertEqual(
            [row['bucket_start'] for row in store.windows()],
            [index * 10 for index in range(HOT_SLOTS)])

    def test_last_slot_of_a_new_page_seals_immediately(self):
        store = self.open(_CPU, 'last-slot.sqlite3')
        store.insert_window('cpu.utilization', 'host', 70, 10, 7, 7, 7, 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)
        self.assertEqual(store.windows()[0]['bucket_start'], 70)

    def test_hole_in_a_hot_page_stays_absent_and_later_page_seals_the_previous(self):
        store = self.open(_CPU, 'hot-hole.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 20, 10, 3, 9, 12, 2)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 1)
        store.insert_window('cpu.utilization', 'host', 80, 10, 8, 8, 8, 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)
        starts = [row['bucket_start'] for row in store.windows()]
        self.assertEqual(starts, [0, 20, 80])
        peak = next(row for row in store.windows() if row['bucket_start'] == 20)
        self.assertEqual(peak['value_max'], 9)

    def test_older_aligned_slot_lands_on_a_cold_page_behind_the_hot_base(self):
        store = self.open(_CPU, 'older.sqlite3')
        store.insert_window('cpu.utilization', 'host', 80, 10, 8, 8, 8, 1)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 2)
        self.assertEqual(
            [(row['bucket_start'], row['value_max']) for row in store.windows()],
            [(0, 4), (80, 8)])
        self.assertGreaterEqual(
            store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)

    def test_unaligned_and_negative_slots_stay_discrete(self):
        store = self.open(_CPU, 'unaligned.sqlite3')
        store.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
        store.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
        store.insert_window('cpu.utilization', 'host', -70, 10, 2, 2, 2, 1)
        rows = store.windows()
        self.assertEqual([row['bucket_start'] for row in rows], [-70, -20, 5])
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 6)
        self.assertEqual(previous['bucket_start'], 5)
        self.assertEqual(previous['value_max'], 4)
        listed = list_windows(store.conn)
        self.assertEqual([row['bucket_start'] for row in listed], [-70, -20, 5])

    def test_sealed_hole_can_be_filled_without_rewriting_neighbors(self):
        store = self.open(_CPU, 'fill-hole.sqlite3')
        for index in range(HOT_SLOTS):
            value = 99.0 if index == 1 else float(index + 1)
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)

        def drop():
            self.assertTrue(delete_window(store.conn, 'cpu.utilization', 'host', 10, 10))

        store._tx(drop)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 77, 80, 2)
        replaced = next(row for row in store.windows() if row['bucket_start'] == 10)
        self.assertEqual(
            (replaced['value_min'], replaced['value_max'], replaced['value_sum'],
             replaced['sample_count']),
            (3, 77, 80, 2))
        self.assertEqual(store.windows()[0]['value_max'], 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)

    def test_duplicate_insert_and_windows_update_are_rejected(self):
        store = self.open(_CPU, 'dup.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        before = _windows(store.windows())
        with self.assertRaises(sqlite3.IntegrityError):
            store.insert_window('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1)
        self.assertEqual(_windows(store.windows()), before)
        with self.assertRaises(sqlite3.IntegrityError):
            store.conn.execute(
                "UPDATE windows SET value_max=5 WHERE metric='cpu.utilization' AND bucket_start=0")
        store.conn.rollback()
        self.assertEqual(_windows(store.windows()), before)

    def test_sql_insert_and_delete_reach_packed_pages(self):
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
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 0, 10))

    def test_non_finite_bool_and_non_whole_values_are_rejected(self):
        store = self.open(_CPU, 'values.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        before = _windows(store.windows())
        for args in (
            ('cpu.utilization', 'host', 10, 10, float('inf'), 1, 1, 1),
            ('cpu.utilization', 'host', 10, 10, float('nan'), 1, 1, 1),
            ('cpu.utilization', 'host', 10, 10, True, 1, 1, 1),
            ('cpu.utilization', 'host', 10.5, 10, 1, 1, 1, 1),
            ('cpu.utilization', 'host', 10, 0, 1, 1, 1, 1),
            ('cpu.utilization', 'host', 10, 10, 1, 1, 1, 0),
            ('cpu.utilization', 'host', 10, 10, 1, 1, 1, True),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                store._tx(lambda payload=args: append_window(store.conn, *payload))
            self.assertEqual(_windows(store.windows()), before)
        with self.assertRaises(MetricsStorageError):
            store.insert_window('cpu.utilization', 'host', 10, 10, 1, 1, 1, 0)
        self.assertEqual(_windows(store.windows()), before)

    def test_integer_samples_keep_ieee_values_in_the_reader(self):
        store = self.open(_CPU, 'ieee.sqlite3')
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
        self.assertTrue(math.isfinite(other[0]['average']))

    def test_reader_range_limit_after_and_empty_interval(self):
        store = self.open(_CPU, 'reader.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'host', 20, 10, 3, 3, 3, 1)
        path = store.config.storage.path
        ranged = read_history(path, 'cpu.utilization', target_id='host', start=10, end=20)
        self.assertEqual([row['bucket_start'] for row in ranged], [10])
        self.assertEqual(
            read_history(path, 'cpu.utilization', target_id='host', start=20, end=20), [])
        newest = read_history(path, 'cpu.utilization', target_id='host', limit=1, newest=True)
        self.assertEqual(newest[0]['bucket_start'], 20)
        after = read_history(
            path, 'cpu.utilization', target_id='host', after=(10, 10), limit=10)
        self.assertEqual([row['bucket_start'] for row in after], [20])
        with self.assertRaises(ValueError):
            read_history(path, 'cpu.utilization', limit=0)

    def test_lookup_helpers_cover_missing_series_empty_metrics_and_targets(self):
        store = self.open(_CPU, 'lookup.sqlite3')
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 0, 10))
        self.assertIsNone(latest_before(store.conn, 'cpu.utilization', 'host', 10))
        self.assertIsNone(min_child_start(store.conn, 'cpu.utilization', 'host', 10, 0))
        self.assertIsNone(first_child_start(store.conn, 'cpu.utilization', 'host', 10))
        self.assertIsNone(child_span(store.conn, 'cpu.utilization', 'host', 10, 0, 20))
        self.assertFalse(has_metric_windows(store.conn, 'host', ()))
        self.assertFalse(has_metric_windows(store.conn, 'host', ('cpu.utilization',)))
        self.assertEqual(window_targets(store.conn, 'cpu.utilization'), [])
        self.assertFalse(delete_window(store.conn, 'cpu.utilization', 'host', 0, 10))
        self.assertEqual(
            delete_window_range(store.conn, 'cpu.utilization', 'host', 10, 20, 10), 0)
        self.assertEqual(
            delete_window_range(store.conn, 'cpu.utilization', 'host', 0, 0, 10), 0)
        store.insert_window('cpu.utilization', 'zeta', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'alpha', 0, 10, 2, 2, 2, 1)
        store.insert_window('memory.used', 'host', 0, 10, 3, 3, 3, 1)
        self.assertEqual(window_targets(store.conn, 'cpu.utilization'), ['alpha', 'zeta'])
        self.assertTrue(has_metric_windows(store.conn, 'alpha', ('cpu.utilization',)))
        self.assertEqual(first_child_start(store.conn, 'cpu.utilization', 'alpha', 10), 0)
        span = child_span(store.conn, 'cpu.utilization', 'alpha', 10, 0, 10)
        self.assertEqual(span['sample_count'], 1)
        self.assertIsNone(child_span(store.conn, 'cpu.utilization', 'alpha', 10, 10, 20))

        def wipe():
            self.assertEqual(
                delete_window_range(store.conn, 'cpu.utilization', 'alpha', 10, 0, 10), 1)

        store._tx(wipe)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'alpha', 0, 10))
        self.assertEqual(window_targets(store.conn, 'cpu.utilization'), ['zeta'])

    def test_detect_layout_refuses_a_mixed_or_unknown_file(self):
        store = self.open(_CPU, 'mixed.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        path = store.config.storage.path
        store.close()
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        raw.execute("UPDATE metadata SET value='compact-unknown' WHERE key='layout'")
        raw.commit()
        with self.assertRaises(CompactError):
            detect_layout(raw)
        raw.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(_CPU, 'mixed.sqlite3'), layout='compact')


if __name__ == '__main__':
    unittest.main()
