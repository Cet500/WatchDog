"""Check that the windows view expands packed slots in one page walk.

The public ``windows`` view still returns one row per stored sample. Hot and
cold pages are joined to the series once, then a constant slot table unfolds
the eight columns. ``metrics_history_v1``, triggers and the reader stay on
that view.
"""
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, LAYOUT_NAME, METRICS_HISTORY_VIEW, SERIES_BLOCK, WINDOWS_VIEW,
    detect_layout,
)
from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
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
_WINDOWS_COLUMNS = [
    'metric', 'target_id', 'bucket_start', 'bucket_seconds',
    'value_min', 'value_max', 'value_sum', 'sample_count',
]
_HISTORY_COLUMNS = [
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
]
_HISTORY_SQL = '''
SELECT bucket_start, bucket_end, bucket_start_utc, bucket_end_utc,
       bucket_seconds, min, max, sum, count, average
FROM metrics_history_v1
WHERE metric = :metric
  AND target_id = :target_id
  AND (:start IS NULL OR :end IS NULL OR :start < :end)
  AND (:start IS NULL OR bucket_end > :start)
  AND (:end IS NULL OR bucket_start < :end)
ORDER BY bucket_start, bucket_seconds
LIMIT :limit
'''


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


def _plan(conn, sql, args=()):
    return '\n'.join(str(row[3]) for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, args))


class MetricsWindowsViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        db_path = (self.root / db_name).as_posix()
        path.write_text(_CPU.replace('__DB__', db_path), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, db_name, layout='compact'):
        kwargs = {} if layout is None else {'layout': layout}
        store = MetricsStore(self.config(db_name), **kwargs)
        self.addCleanup(store.close)
        return store

    def fill_mature(self, store):
        for target, shift in (('host', 0.0), ('peer', 10.0), ('zeta', 20.0)):
            for index in range(HOT_SLOTS * 3):
                value = shift + float(index + 1)
                store.insert_window(
                    'cpu.utilization', target, index * 10, 10,
                    value, value + 0.5, value * 2, 2)
        store.insert_window('cpu.utilization', 'host', 5, 10, 1.25, 4.5, 5.75, 2)
        store.insert_window('cpu.utilization', 'host', 250, 10, 9.0, 9.0, 9.0, 1)
        store.insert_window('cpu.utilization', 'host', 270, 10, 11.0, 13.0, 24.0, 2)

    def test_windows_view_uses_two_slot_joins_and_keeps_public_history_sql(self):
        compact = ''.join(WINDOWS_VIEW.split()).lower()
        self.assertEqual(WINDOWS_VIEW.lower().count('from series_keys'), 2)
        self.assertEqual(compact.count('crossjoin'), 2)
        self.assertIn('window_hot', WINDOWS_VIEW)
        self.assertIn('window_cold', WINDOWS_VIEW)
        self.assertIn(f'series_id/{SERIES_BLOCK}', compact)
        self.assertIn('p.present&(1<<s.slot)', compact)
        self.assertIn('cases.slot', compact)
        self.assertNotIn('p.min0asvalue_min', compact)
        history = ''.join(METRICS_HISTORY_VIEW.split()).lower()
        self.assertIn('fromwindows', history)
        self.assertNotIn('window_hot', history)
        self.assertNotIn('crossjoin', history)

        store = self.open('shape.sqlite3')
        stored = store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='windows'").fetchone()[0]
        stored_compact = ''.join(stored.split()).lower()
        self.assertEqual(stored.lower().count('from series_keys'), 2)
        self.assertEqual(stored_compact.count('crossjoin'), 2)
        self.assertEqual(
            [row[1] for row in store.conn.execute('PRAGMA table_info(windows)')],
            _WINDOWS_COLUMNS)
        self.assertEqual(
            [row[1] for row in store.conn.execute('PRAGMA table_info(metrics_history_v1)')],
            _HISTORY_COLUMNS)
        triggers = {
            row[0] for row in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='windows'")
        }
        self.assertEqual(
            triggers,
            {'windows_instead_insert', 'windows_instead_delete', 'windows_instead_update'})
        history_sql = store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='metrics_history_v1'").fetchone()[0]
        self.assertIn('FROM windows', history_sql)
        self.assertNotIn('CROSS JOIN', history_sql.upper())

    def test_public_rows_types_holes_and_reader_match_packed_samples(self):
        store = self.open('rows.sqlite3')
        self.fill_mature(store)
        rows = store.windows()
        self.assertEqual(len(rows), HOT_SLOTS * 9 + 3)
        host = [row for row in rows if row['target_id'] == 'host']
        self.assertEqual(
            [row['bucket_start'] for row in host],
            sorted([index * 10 for index in range(HOT_SLOTS * 3)] + [5, 250, 270]))
        hole = [row['bucket_start'] for row in host if 250 < row['bucket_start'] < 270]
        self.assertEqual(hole, [])
        sample = next(row for row in host if row['bucket_start'] == 0)
        self.assertEqual(
            (sample['value_min'], sample['value_max'], sample['value_sum'], sample['sample_count']),
            (1.0, 1.5, 2.0, 2))
        typed = store.conn.execute(
            '''SELECT typeof(metric), typeof(target_id), typeof(bucket_start),
                      typeof(bucket_seconds), typeof(value_min), typeof(value_max),
                      typeof(value_sum), typeof(sample_count)
               FROM windows WHERE metric=? AND target_id=? AND bucket_start=?''',
            ('cpu.utilization', 'host', 0)).fetchone()
        self.assertEqual(
            tuple(typed),
            ('text', 'text', 'integer', 'integer', 'real', 'real', 'real', 'integer'))
        history = store.conn.execute(
            _HISTORY_SQL,
            {'metric': 'cpu.utilization', 'target_id': 'host',
             'start': 0, 'end': 30, 'limit': 1000}).fetchall()
        self.assertEqual([row['bucket_start'] for row in history], [0, 5, 10, 20])
        self.assertEqual(history[0]['min'], 1.0)
        self.assertEqual(history[0]['average'], 1.0)
        self.assertTrue(math.isfinite(history[0]['average']))
        path = store.config.storage.path
        reader_rows = read_history(path, 'cpu.utilization', target_id='host', start=0, end=30)
        self.assertEqual([row['bucket_start'] for row in reader_rows], [0, 5, 10, 20])
        tied = read_history(path, 'cpu.utilization', start=0, end=10, limit=10)
        self.assertEqual(
            [(row['target_id'], row['bucket_start']) for row in tied],
            [('host', 0), ('peer', 0), ('zeta', 0), ('host', 5)])
        self.assertEqual(detect_layout(store.conn), 'compact')
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            LAYOUT_NAME)
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='product_id'").fetchone()[0],
            PRODUCT_ID)
        self.assertEqual(
            store.conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0],
            SCHEMA_VERSION)

    def test_sql_insert_delete_and_rejected_update_keep_packed_pages(self):
        store = self.open('mutate.sqlite3')
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)")
        store.conn.commit()
        self.assertEqual(_windows(store.windows()), [
            ('cpu.utilization', 'host', 0, 10, 1.0, 4.0, 5.0, 1)])
        before = _windows(store.windows())
        with self.assertRaises(sqlite3.IntegrityError):
            store.insert_window('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1)
        self.assertEqual(_windows(store.windows()), before)
        with self.assertRaises(sqlite3.IntegrityError):
            store.conn.execute(
                "UPDATE windows SET value_max=5 WHERE metric='cpu.utilization' AND bucket_start=0")
        store.conn.rollback()
        self.assertEqual(_windows(store.windows()), before)
        store.conn.execute(
            "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=0")
        store.conn.commit()
        self.assertEqual(store.windows(), [])
        store.insert_window('cpu.utilization', 'host', 80, 10, 8, 8, 8, 1)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 2)
        self.assertEqual(
            [(row['bucket_start'], row['value_max']) for row in store.windows()],
            [(0, 4), (80, 8)])

    def test_filtered_history_keeps_series_pushdown_and_one_cold_index_walk(self):
        store = self.open('plan.sqlite3')
        self.fill_mature(store)
        history_plan = _plan(
            store.conn,
            '''SELECT * FROM metrics_history_v1
               WHERE metric=? AND target_id=?
               ORDER BY bucket_start, bucket_seconds''',
            ('cpu.utilization', 'host'))
        windows_plan = _plan(
            store.conn,
            '''SELECT * FROM windows
               WHERE metric=? AND target_id=?
               ORDER BY bucket_start, bucket_seconds''',
            ('cpu.utilization', 'host'))
        for plan in (history_plan, windows_plan):
            compact = plan.replace(' ', '').upper()
            self.assertIn('WINDOW_COLD_BY_SERIES', compact, plan)
            self.assertLess(compact.count('WINDOW_COLD_BY_SERIES'), HOT_SLOTS, plan)
            self.assertNotIn('SCANWINDOW_COLD', compact, plan)
            self.assertTrue(
                'SERIES_KEYS' in compact or 'SQLITE_AUTOINDEX_SERIES_KEYS' in compact,
                plan)
        cold_pages = int(store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0])
        self.assertGreaterEqual(cold_pages, 6)
        host_rows = store.conn.execute(
            '''SELECT bucket_start FROM windows
               WHERE metric=? AND target_id=? ORDER BY bucket_start''',
            ('cpu.utilization', 'host')).fetchall()
        peer_rows = store.conn.execute(
            '''SELECT bucket_start FROM windows
               WHERE metric=? AND target_id=? ORDER BY bucket_start''',
            ('cpu.utilization', 'peer')).fetchall()
        self.assertEqual(len(host_rows), HOT_SLOTS * 3 + 3)
        self.assertEqual(len(peer_rows), HOT_SLOTS * 3)
        self.assertNotEqual(
            [row[0] for row in host_rows],
            [row[0] for row in peer_rows])

    def test_reopen_and_classic_restore_keep_the_same_public_windows(self):
        store = self.open('roundtrip.sqlite3')
        self.fill_mature(store)
        kept = _windows(store.windows())
        path = store.config.storage.path
        store.close()
        again = MetricsStore(self.config('roundtrip.sqlite3'), layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(_windows(again.windows()), kept)
        self.assertEqual(
            [row['bucket_start'] for row in read_history(path, 'cpu.utilization', target_id='host')],
            [row[2] for row in kept if row[1] == 'host'])
        again.close()
        restored = MetricsStore(self.config('roundtrip.sqlite3'), layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(detect_layout(restored.conn), 'classic')
        self.assertEqual(
            restored.conn.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
            'table')
        self.assertEqual(_windows(restored.windows()), kept)
        history = read_history(path, 'cpu.utilization', target_id='peer')
        self.assertEqual(len(history), HOT_SLOTS * 3)
        self.assertEqual(history[0]['count'], 2)


if __name__ == '__main__':
    unittest.main()
