"""Semantic checks for public windows and metrics_history_v1.

Compact history is compared with a classic SQLite table through public
operations. The tests do not depend on the SQL text of the packed windows
view, packed page internals, or a particular unordered row sequence.
"""
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import HISTORY_RANGE_SQL, read_history
from watch_dog.metrics.storage import MetricsStore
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

_CPU_CORES = '''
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

_WINDOWS_COLUMNS = (
    'metric', 'target_id', 'bucket_start', 'bucket_seconds',
    'value_min', 'value_max', 'value_sum', 'sample_count',
)
_HISTORY_COLUMNS = (
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
)
_SLOT_COUNT = 8
_HETEROGENEOUS_SLOTS = (
    (0, 1, 1, 1, 1),
    (10, 1.5, 2.5, 4.0, 2),
    (20, -0.0, 0.0, 0.0, 1),
    (30, 100, 200, 300, 3),
    (40, 0.1, 0.1, 0.1, 1),
    (50, -40.0, 150.0, 10.0, 3),
    (60, 1e-10, 1e10, 1e10, 1),
    (70, 99, 99.5, 198.5, 2),
)


def _window_tuple(row):
    return (
        row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
        float(row['value_min']), float(row['value_max']), float(row['value_sum']),
        int(row['sample_count']),
    )


def _history_tuple(row):
    metric = row['metric'] if 'metric' in row.keys() else None
    target_id = row['target_id'] if 'target_id' in row.keys() else None
    return (
        metric, target_id, int(row['bucket_start']), int(row['bucket_end']),
        int(row['bucket_seconds']), row['bucket_start_utc'], row['bucket_end_utc'],
        float(row['min']), float(row['max']), float(row['sum']), int(row['count']),
        float(row['average']),
    )


def _sorted_windows(rows):
    return sorted((_window_tuple(row) for row in rows), key=lambda item: item[:4])


def _sorted_history(rows):
    return sorted((_history_tuple(row) for row in rows), key=lambda item: item[:5])


class CompactPublicHistorySemanticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, body, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(body.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, body, db_name, layout):
        store = MetricsStore(self.config(body, db_name), layout=layout)
        self.addCleanup(store.close)
        return store

    def pair(self, body, stem):
        classic = self.open(body, f'{stem}-classic.sqlite3', 'classic')
        packed = self.open(body, f'{stem}-compact.sqlite3', 'compact')
        return classic, packed

    def sql(self, store, statement, args=()):
        store.conn.execute(statement, args)
        store.conn.commit()

    def public_windows(self, store):
        rows = store.conn.execute(
            '''SELECT metric, target_id, bucket_start, bucket_seconds,
                      value_min, value_max, value_sum, sample_count
               FROM windows
               ORDER BY metric, target_id, bucket_start, bucket_seconds''')
        return [dict(row) for row in rows]

    def public_history(self, store, sql=None, args=()):
        statement = sql or (
            '''SELECT metric, target_id, bucket_start, bucket_end, bucket_seconds,
                      bucket_start_utc, bucket_end_utc, min, max, sum, count, average
               FROM metrics_history_v1
               ORDER BY metric, target_id, bucket_start, bucket_seconds''')
        return [dict(row) for row in store.conn.execute(statement, args)]

    def unordered_windows(self, store):
        rows = store.conn.execute(
            '''SELECT metric, target_id, bucket_start, bucket_seconds,
                      value_min, value_max, value_sum, sample_count
               FROM windows''')
        return [dict(row) for row in rows]

    def window_types(self, store):
        rows = store.conn.execute(
            '''SELECT typeof(metric), typeof(target_id), typeof(bucket_start),
                      typeof(bucket_seconds), typeof(value_min), typeof(value_max),
                      typeof(value_sum), typeof(sample_count),
                      metric, target_id, bucket_start, bucket_seconds
               FROM windows
               ORDER BY metric, target_id, bucket_start, bucket_seconds''')
        return [tuple(row) for row in rows]

    def history_types(self, store):
        rows = store.conn.execute(
            '''SELECT typeof(metric), typeof(target_id), typeof(bucket_start),
                      typeof(bucket_end), typeof(bucket_seconds),
                      typeof(bucket_start_utc), typeof(bucket_end_utc),
                      typeof("min"), typeof("max"), typeof("sum"),
                      typeof("count"), typeof(average),
                      metric, target_id, bucket_start, bucket_seconds
               FROM metrics_history_v1
               ORDER BY metric, target_id, bucket_start, bucket_seconds''')
        return [tuple(row) for row in rows]

    def apply_both(self, classic, packed, action):
        action(classic)
        action(packed)

    def assert_public_match(self, classic, packed):
        self.assertEqual(_sorted_windows(classic.windows()), _sorted_windows(packed.windows()))
        self.assertEqual(_sorted_windows(self.public_windows(classic)),
                         _sorted_windows(self.public_windows(packed)))
        self.assertEqual(_sorted_history(self.public_history(classic)),
                         _sorted_history(self.public_history(packed)))
        self.assertEqual(_sorted_windows(self.unordered_windows(classic)),
                         _sorted_windows(self.unordered_windows(packed)))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()],
            [row['bucket_start'] for row in classic.windows()])

    def fill_heterogeneous_page(self, store, metric='cpu.utilization', target='host'):
        for start, value_min, value_max, value_sum, count in _HETEROGENEOUS_SLOTS:
            store.insert_window(
                metric, target, start, 10, value_min, value_max, value_sum, count)

    def test_public_column_names_match_the_reader_contract(self):
        classic, packed = self.pair(_CPU, 'columns')
        for store in (classic, packed):
            windows = [row[1] for row in store.conn.execute('PRAGMA table_info(windows)')]
            history = [row[1] for row in store.conn.execute('PRAGMA table_info(metrics_history_v1)')]
            self.assertEqual(tuple(windows), _WINDOWS_COLUMNS)
            self.assertEqual(tuple(history), _HISTORY_COLUMNS)

    def test_eight_distinct_slots_keep_heterogeneous_values_and_types(self):
        classic, packed = self.pair(_CPU_MEMORY, 'eight-slots')

        def fill(store):
            self.fill_heterogeneous_page(store)
            store.insert_window('memory.used', 'host', 0, 10, 8589934592, 8589934592, 8589934592, 1)
            store.insert_window('memory.used', 'host', 10, 10, 1, 3, 4, 2)

        self.apply_both(classic, packed, fill)
        self.assert_public_match(classic, packed)
        self.assertEqual(self.window_types(classic), self.window_types(packed))
        self.assertEqual(self.history_types(classic), self.history_types(packed))
        packed_rows = [
            row for row in packed.windows()
            if row['metric'] == 'cpu.utilization']
        self.assertEqual(len(packed_rows), _SLOT_COUNT)
        self.assertEqual(
            [row['bucket_start'] for row in packed_rows],
            [start for start, *_rest in _HETEROGENEOUS_SLOTS])
        self.assertEqual(len({_window_tuple(row)[4:] for row in packed_rows}), _SLOT_COUNT)
        history = read_history(
            packed.config.storage.path, 'cpu.utilization', target_id='host')
        classic_history = read_history(
            classic.config.storage.path, 'cpu.utilization', target_id='host')
        self.assertEqual(len(history), _SLOT_COUNT)
        self.assertEqual(history[2]['min'], 0.0)
        self.assertEqual(
            math.copysign(1.0, history[2]['min']),
            math.copysign(1.0, classic_history[2]['min']))
        self.assertEqual(history[5]['max'], 150.0)
        self.assertEqual(history[3]['count'], 3)
        self.assertEqual(history[3]['average'], 100.0)
        memory = read_history(
            packed.config.storage.path, 'memory.used', target_id='host')
        self.assertEqual(memory[0]['min'], 8589934592)
        self.assertIsInstance(history[0]['count'], int)
        self.assertIsInstance(history[0]['bucket_start'], int)

    def test_holes_and_unaligned_backfill_stay_discrete(self):
        classic, packed = self.pair(_CPU, 'holes-backfill')

        def fill(store):
            store.insert_window('cpu.utilization', 'host', 80, 10, 8, 8, 8, 1)
            store.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 2)
            store.insert_window('cpu.utilization', 'host', 20, 10, 3, 9, 12, 2)
            store.insert_window('cpu.utilization', 'host', 5, 10, 1.25, 4.5, 5.75, 2)
            store.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
            store.insert_window('cpu.utilization', 'host', -70, 10, 2, 2, 2, 1)

        self.apply_both(classic, packed, fill)
        self.assert_public_match(classic, packed)
        starts = [row['bucket_start'] for row in packed.windows()]
        self.assertEqual(starts, [-70, -20, 0, 5, 20, 80])
        self.assertNotIn(10, starts)
        self.assertEqual(
            packed.conn.execute('SELECT COUNT(*) FROM windows').fetchone()[0], 6)
        self.assertEqual(
            packed.conn.execute(
                "SELECT COUNT(*) FROM windows WHERE bucket_start=5").fetchone()[0],
            1)
        hole = packed.conn.execute(
            "SELECT 1 FROM metrics_history_v1 WHERE bucket_start=10").fetchone()
        self.assertIsNone(hole)

    def test_progressive_hot_to_archive_keeps_every_public_window(self):
        classic, packed = self.pair(_CPU, 'progressive')
        seen = []
        for index, (start, value_min, value_max, value_sum, count) in enumerate(
                _HETEROGENEOUS_SLOTS, start=1):
            def insert(store, payload=(start, value_min, value_max, value_sum, count)):
                store.insert_window('cpu.utilization', 'host', payload[0], 10, *payload[1:])

            self.apply_both(classic, packed, insert)
            self.assert_public_match(classic, packed)
            self.assertEqual(len(packed.windows()), index)
            seen.append(tuple(row['bucket_start'] for row in packed.windows()))
        self.assertEqual(seen[-1], tuple(start for start, *_rest in _HETEROGENEOUS_SLOTS))
        next_page = (80, 8.5, 8.5, 8.5, 1)

        def insert_next(store):
            store.insert_window('cpu.utilization', 'host', next_page[0], 10, *next_page[1:])

        self.apply_both(classic, packed, insert_next)
        self.assert_public_match(classic, packed)
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()],
            [start for start, *_rest in _HETEROGENEOUS_SLOTS] + [80])

        def fill_hole(store):
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=10")
            store.conn.commit()
            store.insert_window('cpu.utilization', 'host', 10, 10, 3, 77, 80, 2)

        self.apply_both(classic, packed, fill_hole)
        self.assert_public_match(classic, packed)
        replaced = next(row for row in packed.windows() if row['bucket_start'] == 10)
        self.assertEqual(
            (replaced['value_min'], replaced['value_max'], replaced['value_sum'],
             replaced['sample_count']),
            (3, 77, 80, 2))
        self.assertEqual(packed.windows()[0]['value_max'], 1)

    def test_instead_of_insert_and_delete_on_windows_match_classic(self):
        classic, packed = self.pair(_CPU, 'triggers')

        def write_sql(store):
            store.conn.execute(
                "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)")
            store.conn.execute(
                '''INSERT INTO windows(
                       metric, target_id, bucket_start, bucket_seconds,
                       value_min, value_max, value_sum, sample_count)
                   VALUES ('cpu.utilization', 'host', 10, 10, 1.5, 2.5, 4.0, 2)''')
            store.conn.commit()

        self.apply_both(classic, packed, write_sql)
        self.assert_public_match(classic, packed)
        self.assertEqual(self.window_types(classic), self.window_types(packed))
        self.assertEqual(
            _window_tuple(packed.windows()[0]),
            ('cpu.utilization', 'host', 0, 10, 1.0, 4.0, 5.0, 1))

        def duplicate(store):
            with self.assertRaises(sqlite3.Error):
                store.conn.execute(
                    "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1)")
            store.conn.rollback()

        self.apply_both(classic, packed, duplicate)
        self.assert_public_match(classic, packed)
        with self.assertRaises(sqlite3.IntegrityError):
            classic.conn.execute(
                "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1)")
        classic.conn.rollback()
        with self.assertRaises(sqlite3.Error):
            packed.conn.execute(
                "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1)")
        packed.conn.rollback()
        self.assert_public_match(classic, packed)

        def delete_one(store):
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=0")
            store.conn.commit()

        self.apply_both(classic, packed, delete_one)
        self.assert_public_match(classic, packed)
        self.assertEqual([row['bucket_start'] for row in packed.windows()], [10])

        before = _sorted_windows(packed.windows())
        with self.assertRaises(sqlite3.Error):
            packed.conn.execute(
                "UPDATE windows SET value_max=5 WHERE metric='cpu.utilization' AND bucket_start=10")
        packed.conn.rollback()
        self.assertEqual(_sorted_windows(packed.windows()), before)

    def test_metrics_history_v1_write_attempts_match_classic(self):
        classic, packed = self.pair(_CPU, 'history-writes')
        self.apply_both(
            classic, packed,
            lambda store: store.insert_window(
                'cpu.utilization', 'host', 0, 10, 1, 4, 5, 1))
        statements = (
            '''INSERT INTO metrics_history_v1(
                   metric, target_id, bucket_start, bucket_end, bucket_seconds,
                   min, max, sum, count)
               VALUES ('cpu.utilization', 'host', 10, 20, 10, 2, 2, 2, 1)''',
            "UPDATE metrics_history_v1 SET max=9 WHERE bucket_start=0",
            "DELETE FROM metrics_history_v1 WHERE bucket_start=0",
        )
        for statement in statements:
            outcomes = []
            for store in (classic, packed):
                try:
                    store.conn.execute(statement)
                    store.conn.commit()
                    outcomes.append('ok')
                except sqlite3.Error:
                    store.conn.rollback()
                    outcomes.append('error')
            self.assertEqual(outcomes[0], outcomes[1], statement)
        self.assert_public_match(classic, packed)
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [0])

    def test_history_filters_follow_the_half_open_contract(self):
        classic, packed = self.pair(_CPU_CORES, 'filters')

        def fill(store):
            self.fill_heterogeneous_page(store)
            store.insert_window('cpu.core.utilization', 'cpu:0', 0, 10, 10, 10, 10, 1)
            store.insert_window('cpu.core.utilization', 'cpu:1', 10, 10, 20, 20, 20, 1)
            store.insert_window('cpu.utilization', 'host', 80, 20, 7, 11, 18, 2)

        self.apply_both(classic, packed, fill)
        self.assert_public_match(classic, packed)
        queries = (
            ('''SELECT * FROM metrics_history_v1
                WHERE metric=? AND target_id=?
                ORDER BY bucket_start, bucket_seconds''',
             ('cpu.utilization', 'host')),
            ('''SELECT * FROM metrics_history_v1
                WHERE metric=? AND target_id=? AND bucket_end>? AND bucket_start<?
                ORDER BY bucket_start, bucket_seconds''',
             ('cpu.utilization', 'host', 10, 40)),
            ('''SELECT * FROM metrics_history_v1
                WHERE metric=? AND bucket_seconds=?
                ORDER BY target_id, bucket_start''',
             ('cpu.utilization', 20)),
            ('''SELECT * FROM metrics_history_v1
                WHERE min>=? AND max<=?
                ORDER BY metric, target_id, bucket_start, bucket_seconds''',
             (1.0, 4.0)),
            ('''SELECT * FROM metrics_history_v1
                WHERE metric=? AND target_id=? AND ? < ? AND bucket_end>? AND bucket_start<?
                ORDER BY bucket_start, bucket_seconds''',
             ('cpu.utilization', 'host', 20, 20, 20, 20)),
        )
        for statement, args in queries:
            self.assertEqual(
                _sorted_history(self.public_history(classic, statement, args)),
                _sorted_history(self.public_history(packed, statement, args)))
        path = packed.config.storage.path
        ranged = read_history(path, 'cpu.utilization', target_id='host', start=10, end=40)
        self.assertEqual([row['bucket_start'] for row in ranged], [10, 20, 30])
        self.assertEqual(
            read_history(path, 'cpu.utilization', target_id='host', start=20, end=20), [])
        self.assertEqual(
            [row['bucket_start'] for row in read_history(
                path, 'cpu.utilization', target_id='host', after=(30, 10), limit=10)],
            [40, 50, 60, 70, 80])
        newest = read_history(path, 'cpu.utilization', target_id='host', limit=1, newest=True)
        self.assertEqual(newest[0]['bucket_start'], 80)
        contract = [
            dict(row) for row in packed.conn.execute(
                HISTORY_RANGE_SQL,
                {'metric': 'cpu.utilization', 'target_id': 'host',
                 'start': 10, 'end': 40, 'limit': 1000})]
        self.assertEqual([row['bucket_start'] for row in contract], [10, 20, 30])
        classic_contract = [
            dict(row) for row in classic.conn.execute(
                HISTORY_RANGE_SQL,
                {'metric': 'cpu.utilization', 'target_id': 'host',
                 'start': 10, 'end': 40, 'limit': 1000})]
        self.assertEqual(
            [tuple(row[name] for name in row.keys()) for row in classic_contract],
            [tuple(row[name] for name in row.keys()) for row in contract])

    def test_numeric_columns_keep_comparisons_with_text_parameters(self):
        classic, packed = self.pair(_CPU, 'affinity')

        def write_sql(store):
            for i in range(10):
                store.conn.execute(
                    "INSERT INTO windows VALUES ('cpu.utilization','host',?,10,1.0,4.0,5.0,2)",
                    (10 * i,))
            store.conn.commit()

        self.apply_both(classic, packed, write_sql)
        tests = (
            'SELECT COUNT(*) FROM windows WHERE value_min=? AND value_max=? AND value_sum=? AND sample_count=?',
            'SELECT COUNT(*) FROM metrics_history_v1 WHERE "min"=? AND "max"=? AND "sum"=? AND "count"=?',
        )
        for query in tests:
            for params in ((1.0, 4.0, 5.0, 2), ('1', '4.0', '5', '2')):
                with self.subTest(query=query, params=params):
                    self.assertEqual(classic.conn.execute(query, params).fetchone()[0], 10)
                    self.assertEqual(packed.conn.execute(query, params).fetchone()[0], 10)

    def test_sql_integer_literals_keep_the_same_public_types_as_classic(self):
        classic, packed = self.pair(_CPU, 'dtypes')

        def write_sql(store):
            store.conn.execute(
                "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)")
            store.conn.execute(
                "INSERT INTO windows VALUES ('cpu.utilization', 'host', 10, 10, 1.0, 4.0, 5.0, 2)")
            store.conn.commit()

        self.apply_both(classic, packed, write_sql)
        self.assert_public_match(classic, packed)
        self.assertEqual(self.window_types(classic), self.window_types(packed))
        self.assertEqual(self.history_types(classic), self.history_types(packed))
        for row in self.window_types(packed):
            self.assertEqual(row[0], 'text')
            self.assertEqual(row[1], 'text')
            self.assertEqual(row[2], 'integer')
            self.assertEqual(row[3], 'integer')
            self.assertIn(row[4], ('integer', 'real'))
            self.assertIn(row[5], ('integer', 'real'))
            self.assertIn(row[6], ('integer', 'real'))
            self.assertEqual(row[7], 'integer')
        for row in self.history_types(packed):
            self.assertEqual(row[2], 'integer')
            self.assertEqual(row[3], 'integer')
            self.assertEqual(row[5], 'text')
            self.assertEqual(row[10], 'integer')
            self.assertEqual(row[11], 'real')

    def test_rollup_and_retention_match_classic_public_history(self):
        classic, packed = self.pair(_CPU, 'rollup')

        def seed(store):
            store.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 11, 2)
            store.insert_window('cpu.utilization', 'host', 30, 10, 1, 7, 8, 2)
            self.assertEqual(store.rollup(160), 2)

        self.apply_both(classic, packed, seed)
        self.assert_public_match(classic, packed)
        parents = [
            (row['bucket_start'], row['value_max'], row['sample_count'])
            for row in packed.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(parents, [(0, 9, 2), (20, 7, 2)])
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows() if row['bucket_seconds'] == 10],
            [])

        retained_classic, retained_packed = self.pair(_RETENTION, 'retention')
        values = (1, 2, 3, 4, 99, 6, 7, 8)

        def expire(store):
            for index, value in enumerate(values):
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
            self.assertEqual(store.rollup(100), 0)

        self.apply_both(retained_classic, retained_packed, expire)
        self.assert_public_match(retained_classic, retained_packed)
        self.assertEqual(
            [row['bucket_start'] for row in retained_packed.windows()], [40, 50, 60, 70])
        self.assertEqual(max(row['value_max'] for row in retained_packed.windows()), 99)

    def test_readonly_history_stays_continuous_across_a_later_write(self):
        packed = self.open(_CPU, 'snapshot.sqlite3', 'compact')
        self.fill_heterogeneous_page(packed)
        path = packed.config.storage.path
        reader = connect_database(path, readonly=True)
        self.addCleanup(reader.close)
        reader.execute('BEGIN')
        before = [
            dict(row) for row in reader.execute(
                '''SELECT bucket_start, max FROM metrics_history_v1
                   WHERE metric='cpu.utilization' AND target_id='host'
                   ORDER BY bucket_start, bucket_seconds''')]
        packed.insert_window('cpu.utilization', 'host', 80, 10, 8, 8, 8, 1)
        during = [
            dict(row) for row in reader.execute(
                '''SELECT bucket_start, max FROM metrics_history_v1
                   WHERE metric='cpu.utilization' AND target_id='host'
                   ORDER BY bucket_start, bucket_seconds''')]
        self.assertEqual(during, before)
        self.assertEqual([row['bucket_start'] for row in before],
                         [start for start, *_rest in _HETEROGENEOUS_SLOTS])
        with self.assertRaises(sqlite3.Error):
            reader.execute(
                "INSERT INTO windows VALUES ('cpu.utilization','host',90,10,1,1,1,1)")
        reader.execute('COMMIT')
        after = read_history(path, 'cpu.utilization', target_id='host')
        self.assertEqual(
            [row['bucket_start'] for row in after],
            [start for start, *_rest in _HETEROGENEOUS_SLOTS] + [80])

    def test_reopened_compact_file_keeps_the_same_public_history(self):
        classic, packed = self.pair(_CPU, 'reopen')
        self.apply_both(classic, packed, self.fill_heterogeneous_page)
        path = packed.config.storage.path
        expected = _sorted_windows(packed.windows())
        packed.close()
        reopened = MetricsStore(self.config(_CPU, 'reopen-compact.sqlite3'), layout='compact')
        self.addCleanup(reopened.close)
        self.assertEqual(_sorted_windows(reopened.windows()), expected)
        self.assertEqual(
            _sorted_history(self.public_history(reopened)),
            _sorted_history(self.public_history(classic)))
        self.assertEqual(path, reopened.config.storage.path)


if __name__ == '__main__':
    unittest.main()
