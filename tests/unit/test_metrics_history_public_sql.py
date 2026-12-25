"""Check that public metrics history SQL matches read_history.

The oracle is ``metrics_history_v1`` and the documented range predicate.
Classic files, compact files, and older public-history files are built from
synthetic data. Tests stay on the public reader API so a layout or query
change cannot hide a semantic drift.
"""
from datetime import datetime, timezone
import math
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import HISTORY_RANGE_SQL, read_history
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore
from watch_dog.storage import connect_database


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
[pressure]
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

_HISTORY_KEYS = (
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
)
_INT_KEYS = ('bucket_start', 'bucket_end', 'bucket_seconds', 'count')
_FLOAT_KEYS = ('min', 'max', 'sum', 'average')
_TEXT_KEYS = ('metric', 'target_id', 'bucket_start_utc', 'bucket_end_utc')


def _utc(seconds):
    return datetime.fromtimestamp(int(seconds), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _ieee_bits(value):
    return struct.pack('>d', float(value))


def _row_tuple(row):
    return tuple(row[key] for key in _HISTORY_KEYS)


def _public_sql(
        path, metric, target_id=None, start=None, end=None, limit=1000,
        newest=False, after=None):
    """Same public predicate as the reader contract, plus newest/after/limit."""
    sql = 'SELECT * FROM metrics_history_v1 WHERE metric=?'
    args = [metric]
    if target_id is not None:
        sql += ' AND target_id=?'
        args.append(target_id)
    if start is not None and end is not None:
        sql += ' AND ? < ?'
        args.extend((int(start), int(end)))
    if start is not None:
        sql += ' AND bucket_end>?'
        args.append(int(start))
    if end is not None:
        sql += ' AND bucket_start<?'
        args.append(int(end))
    if after is not None:
        sql += ' AND (bucket_start>? OR (bucket_start=? AND bucket_seconds>?))'
        args.extend((int(after[0]), int(after[0]), int(after[1])))
    direction = 'DESC' if newest else 'ASC'
    sql += f' ORDER BY bucket_start {direction}, bucket_seconds {direction} LIMIT ?'
    args.append(limit)
    conn = connect_database(path, readonly=True)
    try:
        rows = [dict(row) for row in conn.execute(sql, args)]
    finally:
        conn.close()
    if newest:
        rows.reverse()
    return rows


def _public_history_file(path, rows, windows_sql=None):
    conn = sqlite3.connect(path)
    try:
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', ?)", (PRODUCT_ID,))
        conn.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        if windows_sql is not None:
            conn.execute(windows_sql)
        conn.execute(
            '''CREATE TABLE metrics_history_v1(
                   metric TEXT, target_id TEXT, bucket_start INTEGER, bucket_end INTEGER,
                   bucket_seconds INTEGER, bucket_start_utc TEXT, bucket_end_utc TEXT,
                   min REAL, max REAL, sum REAL, count INTEGER, average REAL)''')
        conn.executemany(
            '''INSERT INTO metrics_history_v1(
                   metric, target_id, bucket_start, bucket_end, bucket_seconds,
                   bucket_start_utc, bucket_end_utc, min, max, sum, count, average)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            rows)
        conn.commit()
    finally:
        conn.close()


class HistoryAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open_store(self, db_name, layout):
        store = MetricsStore(self.config(db_name), layout=layout)
        self.addCleanup(store.close)
        return store

    def fill_pair(self, windows, extra=None):
        classic = self.open_store('classic.sqlite3', 'classic')
        compact = self.open_store('compact.sqlite3', 'compact')
        for store in (classic, compact):
            for row in windows:
                store.insert_window(*row)
            if extra is not None:
                extra(store)
        classic.close()
        compact.close()
        return classic.config.storage.path, compact.config.storage.path

    def assert_public_row(self, row):
        self.assertIsInstance(row, dict)
        self.assertEqual(tuple(row), _HISTORY_KEYS)
        for key in _TEXT_KEYS:
            self.assertIsInstance(row[key], str)
            self.assertNotIsInstance(row[key], bytes)
        for key in _INT_KEYS:
            self.assertIsInstance(row[key], int)
            self.assertNotIsInstance(row[key], bool)
        for key in _FLOAT_KEYS:
            self.assertIsInstance(row[key], float)
        self.assertEqual(row['bucket_end'], row['bucket_start'] + row['bucket_seconds'])
        self.assertEqual(row['bucket_start_utc'], _utc(row['bucket_start']))
        self.assertEqual(row['bucket_end_utc'], _utc(row['bucket_end']))
        self.assertTrue(row['bucket_start_utc'].endswith('Z'))
        self.assertTrue(row['bucket_end_utc'].endswith('Z'))
        self.assertGreater(row['count'], 0)
        self.assertEqual(row['average'], row['sum'] / row['count'])
        self.assertTrue(math.isfinite(row['average']))

    def assert_matches_view(self, path, metric, **kwargs):
        got = read_history(path, metric, **kwargs)
        target_id = kwargs.get('target_id')
        if kwargs.get('start') is not None and kwargs.get('end') is not None:
            if int(kwargs['start']) >= int(kwargs['end']):
                self.assertEqual(got, [])
                return got
        if target_id is not None:
            expected = _public_sql(path, metric, **kwargs)
            self.assertEqual([_row_tuple(row) for row in got], [_row_tuple(row) for row in expected])
            for left, right in zip(got, expected):
                for key in _FLOAT_KEYS:
                    self.assertEqual(_ieee_bits(left[key]), _ieee_bits(right[key]))
        else:
            expected = _public_sql(path, metric, **{**kwargs, 'limit': 10000})
            filtered = expected
            start = kwargs.get('start')
            end = kwargs.get('end')
            after = kwargs.get('after')
            limit = kwargs.get('limit', 1000)
            newest = kwargs.get('newest', False)
            if start is not None and end is not None and int(start) >= int(end):
                filtered = []
            keyed = [(row['bucket_start'], row['bucket_seconds'], row['target_id'], _row_tuple(row))
                     for row in got]
            self.assertEqual(len(got), min(limit, len(filtered)) if not (
                start is not None and end is not None and int(start) >= int(end)) else 0)
            starts = [(row['bucket_start'], row['bucket_seconds']) for row in got]
            self.assertEqual(starts, sorted(starts))
            public_keys = {
                (row['bucket_start'], row['bucket_seconds'], row['target_id'],
                 row['min'], row['max'], row['sum'], row['count'])
                for row in filtered
            }
            got_keys = {
                (row['bucket_start'], row['bucket_seconds'], row['target_id'],
                 row['min'], row['max'], row['sum'], row['count'])
                for row in got
            }
            if after is None and not newest and limit >= len(filtered):
                self.assertEqual(got_keys, public_keys)
            else:
                self.assertTrue(got_keys <= public_keys)
            del keyed
        for row in got:
            self.assert_public_row(row)
        return got

    def test_classic_and_compact_match_public_sql_types_and_utc(self):
        windows = (
            ('cpu.utilization', 'host', 0, 10, 0.1, 0.1, 0.1, 1),
            ('cpu.utilization', 'host', 10, 10, -0.0, -0.0, -0.0, 1),
            ('cpu.utilization', 'host', 20, 10, 1.0, 4.0, 5.0, 2),
            ('cpu.utilization', 'other', -3600, 3600, -40.0, 150.0, 10.0, 3),
            ('cpu.utilization', 'host', 1_709_164_800, 10, 7.5, 7.5, 7.5, 1),
            ('cpu.utilization', 'host', 4_102_444_800, 10, 8.0, 8.0, 8.0, 1),
        )
        classic, compact = self.fill_pair(windows)
        for path in (classic, compact):
            history = self.assert_matches_view(path, 'cpu.utilization', target_id='host')
            self.assertEqual([row['bucket_start'] for row in history],
                             [0, 10, 20, 1_709_164_800, 4_102_444_800])
            self.assertEqual(history[0]['bucket_start_utc'], '1970-01-01T00:00:00Z')
            self.assertEqual(history[1]['min'], 0.0)
            self.assertEqual(history[1]['max'], 0.0)
            self.assertEqual(history[1]['sum'], 0.0)
            self.assertEqual(history[2]['average'], 2.5)
            other = self.assert_matches_view(path, 'cpu.utilization', target_id='other')
            self.assertEqual(other[0]['bucket_start'], -3600)
            self.assertEqual(other[0]['bucket_start_utc'], '1969-12-31T23:00:00Z')
            self.assertEqual(other[0]['count'], 3)
            leap = next(row for row in history if row['bucket_start'] == 1_709_164_800)
            self.assertEqual(leap['bucket_start_utc'], '2024-02-29T00:00:00Z')
        self.assertEqual(
            [_row_tuple(row) for row in read_history(classic, 'cpu.utilization', 'host')],
            [_row_tuple(row) for row in read_history(compact, 'cpu.utilization', 'host')])

    def test_documented_range_sql_matches_read_history(self):
        windows = tuple(
            ('cpu.utilization', 'host', index * 10, 10, float(index), float(index), float(index), 1)
            for index in range(6)
        )
        classic, compact = self.fill_pair(windows)
        for path in (classic, compact):
            conn = connect_database(path, readonly=True)
            try:
                expected = [
                    dict(row) for row in conn.execute(HISTORY_RANGE_SQL, {
                        'metric': 'cpu.utilization', 'target_id': 'host',
                        'start': 10, 'end': 40, 'limit': 10,
                    })
                ]
            finally:
                conn.close()
            got = read_history(path, 'cpu.utilization', 'host', 10, 40, limit=10)
            self.assertEqual(
                [(row['bucket_start'], row['bucket_end'], row['bucket_start_utc'],
                  row['bucket_end_utc'], row['bucket_seconds'], row['min'], row['max'],
                  row['sum'], row['count'], row['average']) for row in got],
                [(row['bucket_start'], row['bucket_end'], row['bucket_start_utc'],
                  row['bucket_end_utc'], row['bucket_seconds'], row['min'], row['max'],
                  row['sum'], row['count'], row['average']) for row in expected])
            self.assertEqual([row['bucket_start'] for row in got], [10, 20, 30])

    def test_half_open_window_overlap_on_page_edges(self):
        windows = []
        for index in range(10):
            windows.append(
                ('cpu.utilization', 'host', index * 10, 10,
                 float(index + 1), float(index + 1), float(index + 1), 1))
        windows.append(('cpu.utilization', 'host', 5, 10, 50.0, 50.0, 50.0, 1))
        classic, compact = self.fill_pair(windows)
        ranges = (
            (None, None, [0, 5, 10, 20, 30, 40, 50, 60, 70, 80, 90]),
            (0, 10, [0, 5]),
            (9, 10, [0, 5]),
            (10, 10, []),
            (10, 11, [5, 10]),
            (14, 15, [5, 10]),
            (15, 20, [10]),
            (70, 80, [70]),
            (79, 80, [70]),
            (80, 90, [80]),
            (80, 81, [80]),
            (89, 90, [80]),
            (90, 100, [90]),
            (0, 80, [0, 5, 10, 20, 30, 40, 50, 60, 70]),
            (75, 85, [70, 80]),
            (-5, 1, [0]),
            (95, 200, [90]),
            (100, 200, []),
        )
        for path in (classic, compact):
            for start, end, starts in ranges:
                if start is not None and end is not None and start >= end:
                    expected_starts = []
                else:
                    expected_starts = starts
                got = self.assert_matches_view(
                    path, 'cpu.utilization', target_id='host', start=start, end=end)
                self.assertEqual(
                    [row['bucket_start'] for row in got], expected_starts,
                    msg=(path.name, start, end))
            only_start = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', start=80)
            self.assertEqual([row['bucket_start'] for row in only_start], [80, 90])
            only_end = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', end=10)
            self.assertEqual([row['bucket_start'] for row in only_end], [0, 5])

    def test_holes_widths_after_newest_and_limit(self):
        windows = (
            ('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1),
            ('cpu.utilization', 'host', 20, 10, 2, 2, 2, 1),
            ('cpu.utilization', 'host', 30, 10, 3, 3, 3, 1),
            ('cpu.utilization', 'host', 0, 20, 4, 4, 8, 2),
            ('cpu.utilization', 'host', 40, 10, 5, 5, 5, 1),
        )
        classic, compact = self.fill_pair(windows)
        for path in (classic, compact):
            full = self.assert_matches_view(path, 'cpu.utilization', target_id='host')
            self.assertEqual(
                [(row['bucket_start'], row['bucket_seconds']) for row in full],
                [(0, 10), (0, 20), (20, 10), (30, 10), (40, 10)])
            after_narrow = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', after=(0, 10))
            self.assertEqual(
                [(row['bucket_start'], row['bucket_seconds']) for row in after_narrow],
                [(0, 20), (20, 10), (30, 10), (40, 10)])
            after_wide = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', after=(0, 20))
            self.assertEqual(
                [row['bucket_start'] for row in after_wide], [20, 30, 40])
            newest = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', limit=2, newest=True)
            self.assertEqual(
                [(row['bucket_start'], row['bucket_seconds']) for row in newest],
                [(30, 10), (40, 10)])
            newest_after = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host',
                after=(0, 10), limit=2, newest=True)
            self.assertEqual(
                [row['bucket_start'] for row in newest_after], [30, 40])
            ranged = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host',
                start=15, end=35, after=(20, 10), limit=10)
            self.assertEqual([row['bucket_start'] for row in ranged], [30])
            limited = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', limit=1)
            self.assertEqual(
                [(row['bucket_start'], row['bucket_seconds']) for row in limited],
                [(0, 10)])
            hole = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', start=10, end=20)
            self.assertEqual([row['bucket_start'] for row in hole], [0])

    def test_rollup_keeps_parent_and_remaining_child_on_the_public_view(self):
        def extra(store):
            self.assertEqual(store.rollup(120), 1)

        windows = (
            ('cpu.utilization', 'host', 0, 10, 1, 5, 6, 2),
            ('cpu.utilization', 'host', 10, 10, 8, 8, 8, 1),
            ('cpu.utilization', 'host', 40, 10, 3, 3, 3, 1),
        )
        classic, compact = self.fill_pair(windows, extra=extra)
        for path in (classic, compact):
            history = self.assert_matches_view(path, 'cpu.utilization', target_id='host')
            self.assertEqual(
                [(row['bucket_start'], row['bucket_seconds'], row['max'], row['count'])
                 for row in history],
                [(0, 20, 8, 3), (40, 10, 3, 1)])
            newest = self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', limit=1, newest=True)
            self.assertEqual(newest[0]['bucket_start'], 40)

    def test_metric_wide_ties_keep_insertion_order_across_layouts(self):
        windows = (
            ('cpu.utilization', 'cpu:1', 0, 10, 20, 20, 20, 1),
            ('cpu.utilization', 'cpu:0', 0, 10, 10, 10, 10, 1),
            ('cpu.utilization', 'cpu:1', 10, 10, 21, 21, 21, 1),
            ('cpu.utilization', 'cpu:0', 10, 10, 11, 11, 11, 1),
        )
        classic, compact = self.fill_pair(windows)
        classic_rows = read_history(classic, 'cpu.utilization')
        compact_rows = read_history(compact, 'cpu.utilization')
        self.assertEqual(
            [_row_tuple(row) for row in classic_rows],
            [_row_tuple(row) for row in compact_rows])
        for path, rows in ((classic, classic_rows), (compact, compact_rows)):
            self.assert_matches_view(path, 'cpu.utilization')
            self.assertEqual(
                [row['target_id'] for row in rows],
                ['cpu:1', 'cpu:0', 'cpu:1', 'cpu:0'])
            first = read_history(path, 'cpu.utilization', limit=1)
            self.assertEqual(first[0]['target_id'], 'cpu:1')
            newest = read_history(path, 'cpu.utilization', limit=1, newest=True)
            self.assertEqual(newest[0]['target_id'], 'cpu:0')
            after = read_history(path, 'cpu.utilization', after=(0, 10), limit=10)
            self.assertEqual(
                [(row['target_id'], row['bucket_start']) for row in after],
                [('cpu:1', 10), ('cpu:0', 10)])

    def test_limit_bounds_and_default_page(self):
        windows = tuple(
            ('cpu.utilization', 'host', index * 10, 10, 1, 1, 1, 1)
            for index in range(1001)
        )
        classic, compact = self.fill_pair(windows)
        for path in (classic, compact):
            default = read_history(path, 'cpu.utilization', target_id='host')
            self.assertEqual(len(default), 1000)
            self.assertEqual(default[0]['bucket_start'], 0)
            self.assertEqual(default[-1]['bucket_start'], 9990)
            self.assert_matches_view(path, 'cpu.utilization', target_id='host')
            newest = read_history(path, 'cpu.utilization', target_id='host', newest=True)
            self.assertEqual(len(newest), 1000)
            self.assertEqual(newest[0]['bucket_start'], 10)
            self.assertEqual(newest[-1]['bucket_start'], 10000)
            self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', newest=True)
            capped = read_history(path, 'cpu.utilization', target_id='host', limit=10000)
            self.assertEqual(len(capped), 1001)
            self.assert_matches_view(
                path, 'cpu.utilization', target_id='host', limit=10000)
            for bad in (0, -1, 10001, True, False, 1.0, '10', None):
                with self.assertRaises(ValueError):
                    read_history(path, 'cpu.utilization', target_id='host', limit=bad)

    def test_empty_reversed_and_unknown_keys(self):
        windows = (('cpu.utilization', 'host', 1000, 10, 4, 4, 4, 1),)
        classic, compact = self.fill_pair(windows)
        for path in (classic, compact):
            self.assertEqual(
                read_history(path, 'cpu.utilization', 'host', 1001, 1001), [])
            self.assertEqual(
                read_history(path, 'cpu.utilization', 'host', 1004, 1001), [])
            covering = read_history(path, 'cpu.utilization', 'host', 1001, 1004)
            self.assertEqual([row['bucket_start'] for row in covering], [1000])
            self.assertEqual(read_history(path, 'memory.used', 'host'), [])
            self.assertEqual(read_history(path, 'cpu.utilization', 'missing'), [])
            self.assertEqual(read_history(path, 'cpu.utilization', ''), [])

    def test_old_public_history_file_keeps_stored_utc_and_api_modes(self):
        path = self.root / 'legacy-public.sqlite3'
        rows = (
            ('cpu.utilization', 'disk-like-c', 0, 10, 10, 'stored-c0', 'stored-c1',
             3.0, 3.0, 3.0, 1, 3.0),
            ('cpu.utilization', 'disk-like-a', 0, 10, 10, 'stored-a0', 'stored-a1',
             1.0, 1.0, 1.0, 1, 1.0),
            ('cpu.utilization', 'disk-like-b', 0, 20, 20, 'stored-b0', 'stored-b1',
             2.0, 2.0, 2.0, 1, 2.0),
            ('cpu.utilization', 'disk-like-a', 10, 20, 10, 'stored-a2', 'stored-a3',
             4.0, 4.0, 4.0, 1, 4.0),
        )
        _public_history_file(path, rows)
        found = read_history(path, 'cpu.utilization')
        self.assertEqual([row['bucket_start'] for row in found], [0, 0, 0, 10])
        self.assertEqual(
            {(row['target_id'], row['bucket_seconds'], row['bucket_start_utc'],
              row['bucket_end_utc'], row['max']) for row in found},
            {('disk-like-c', 10, 'stored-c0', 'stored-c1', 3.0),
             ('disk-like-a', 10, 'stored-a0', 'stored-a1', 1.0),
             ('disk-like-b', 20, 'stored-b0', 'stored-b1', 2.0),
             ('disk-like-a', 10, 'stored-a2', 'stored-a3', 4.0)})
        targeted = read_history(path, 'cpu.utilization', 'disk-like-a', after=(0, 10))
        self.assertEqual([row['max'] for row in targeted], [4.0])
        newest = read_history(path, 'cpu.utilization', 'disk-like-a', limit=1, newest=True)
        self.assertEqual(newest[0]['bucket_start'], 10)
        ranged = read_history(path, 'cpu.utilization', 'disk-like-a', start=10, end=20)
        self.assertEqual([row['bucket_start'] for row in ranged], [10])
        self.assertEqual(
            read_history(path, 'cpu.utilization', 'disk-like-a', start=5, end=5), [])
        limited = read_history(path, 'cpu.utilization', limit=2)
        self.assertEqual(len(limited), 2)
        self.assertTrue(all(row['bucket_start'] == 0 for row in limited))

        foreign = self.root / 'foreign-windows.sqlite3'
        _public_history_file(
            foreign,
            (
                ('cpu.utilization', 'host', 0, 10, 10, 't0', 't1', 4.0, 4.0, 4.0, 1, 4.0),
                ('cpu.utilization', 'host', 10, 20, 10, 't1', 't2', 5.0, 5.0, 5.0, 1, 5.0),
            ),
            'CREATE TABLE windows(id INTEGER PRIMARY KEY, note TEXT)')
        self.assertEqual(
            [row['bucket_start'] for row in read_history(foreign, 'cpu.utilization', 'host')],
            [0, 10])
        self.assertEqual(
            [row['bucket_start_utc'] for row in read_history(foreign, 'cpu.utilization')],
            ['t0', 't1'])

    def test_root_failures_still_validate_the_file(self):
        missing = self.root / 'absent.sqlite3'
        with self.assertRaises(MetricsStorageError):
            read_history(missing, 'cpu.utilization')
        with self.assertRaises(MetricsStorageError):
            read_history(missing, 'cpu.utilization', start=5, end=5)
        with self.assertRaises(ValueError):
            read_history(missing, 'cpu.utilization', limit=0)

        garbage = self.root / 'garbage.sqlite3'
        garbage.write_bytes(b'not a sqlite database')
        with self.assertRaises(MetricsStorageError):
            read_history(garbage, 'cpu.utilization')

        empty = self.root / 'empty.sqlite3'
        sqlite3.connect(empty).close()
        with self.assertRaises(MetricsStorageError):
            read_history(empty, 'cpu.utilization')

        foreign = self.root / 'foreign.sqlite3'
        conn = sqlite3.connect(foreign)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', 'other')")
        conn.execute("INSERT INTO metadata VALUES ('schema_version', '1')")
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            read_history(foreign, 'cpu.utilization', start=1, end=1)

        journal = self.root / 'journal.sqlite3'
        conn = sqlite3.connect(journal)
        conn.execute('CREATE TABLE intervals(id INTEGER PRIMARY KEY)')
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            read_history(journal, 'cpu.utilization')

        stale = self.root / 'stale-schema.sqlite3'
        conn = sqlite3.connect(stale)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', ?)", (PRODUCT_ID,))
        conn.execute("INSERT INTO metadata VALUES ('schema_version', '0')")
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            read_history(stale, 'cpu.utilization')

        store = self.open_store('live.sqlite3', 'compact')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        path = store.config.storage.path
        store.close()
        before = read_history(path, 'cpu.utilization', 'host')
        self.assertEqual([row['bucket_start'] for row in before], [0])
        self.assertEqual(
            [_row_tuple(row) for row in read_history(
                path, 'cpu.utilization', 'host', newest=True, limit=1)],
            [_row_tuple(row) for row in before])


if __name__ == '__main__':
    unittest.main()
