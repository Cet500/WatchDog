"""Packed ordinal expansion keeps insertion order of identical timestamps."""
import inspect
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import HOT_SLOTS, METRICS_HISTORY_VIEW, SERIES_BLOCK
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import _packed_ord_sql, read_history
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

# Insertion order is deliberately not alphabetical: packed ties follow ord.
_TIED_TARGETS = ('cpu:z', 'cpu:a', 'cpu:m')


def _old_windows_view_sql():
    """Previous compact windows view: one UNION ALL branch per packed slot."""
    parts = []
    for table in ('window_hot', 'window_cold'):
        join = (
            'p.series_id = k.series_id'
            if table == 'window_hot' else
            f'(p.series_id / {SERIES_BLOCK}) = (k.series_id / {SERIES_BLOCK}) '
            f'AND p.series_id = k.series_id'
        )
        for slot in range(HOT_SLOTS):
            parts.append(
                'SELECT k.metric AS metric, k.target_id AS target_id, '
                f'p.base_start + {slot} * p.stride AS bucket_start, '
                'p.bucket_seconds AS bucket_seconds, '
                f'p.min{slot} AS value_min, p.max{slot} AS value_max, '
                f'p.sum{slot} AS value_sum, p.cnt{slot} AS sample_count '
                f'FROM series_keys AS k JOIN {table} AS p ON {join} '
                f'WHERE (p.present & {1 << slot}) != 0'
            )
    return 'CREATE VIEW windows AS\n' + '\nUNION ALL\n'.join(parts)


class PackedOrdCrossJoinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def open(self, db_name, layout='compact'):
        store = MetricsStore(self.config(db_name), layout=layout)
        self.addCleanup(store.close)
        return store

    def _insert_tied(self, store, start, width, values):
        for target, value in zip(_TIED_TARGETS, values):
            store.insert_window(
                'cpu.utilization', target, start, width,
                float(value), float(value), float(value), 1)

    def _targets(self, path, **kwargs):
        return [
            row['target_id']
            for row in read_history(path, 'cpu.utilization', **kwargs)
        ]

    def test_packed_ord_sql_expands_slots_with_two_cross_joins(self):
        sql = _packed_ord_sql()
        self.assertEqual(sql.count('CROSS JOIN'), 2)
        self.assertEqual(sql.count('UNION ALL'), 1 + (HOT_SLOTS - 1) * 2)
        self.assertIn('(p.present & (1 << s.slot)) != 0', sql)
        self.assertIn('CAST(CASE s.slot', sql)
        self.assertIn('AS INTEGER) AS ord', sql)
        self.assertIn('p.series_id = k.series_id', sql)
        self.assertIn(
            f'(p.series_id / {SERIES_BLOCK}) = (k.series_id / {SERIES_BLOCK})', sql)
        self.assertNotIn('p.ord0 AS ord', sql)
        source = inspect.getsource(read_history)
        self.assertIn('FROM metrics_history_v1', source)
        self.assertIn('packed.ord', source)

    def test_identical_timestamps_follow_insertion_ord_across_series(self):
        store = self.open('ties.sqlite3')
        self._insert_tied(store, 0, 10, (3, 1, 2))
        path = store.config.storage.path
        rows = read_history(path, 'cpu.utilization')
        self.assertEqual([row['target_id'] for row in rows], list(_TIED_TARGETS))
        self.assertEqual([row['bucket_start'] for row in rows], [0, 0, 0])
        self.assertEqual([row['max'] for row in rows], [3.0, 1.0, 2.0])
        for row in rows:
            self.assertIsInstance(row['bucket_start'], int)
            self.assertIsInstance(row['bucket_seconds'], int)
            self.assertIsInstance(row['count'], int)
            self.assertIsInstance(row['min'], float)
            self.assertIsInstance(row['max'], float)
            self.assertIsInstance(row['sum'], float)
            self.assertIsInstance(row['average'], float)
        limited = read_history(path, 'cpu.utilization', limit=1)
        self.assertEqual(limited[0]['target_id'], 'cpu:z')
        newest = read_history(path, 'cpu.utilization', limit=1, newest=True)
        self.assertEqual(newest[0]['target_id'], 'cpu:m')
        newest_all = read_history(path, 'cpu.utilization', newest=True)
        self.assertEqual(
            [row['target_id'] for row in newest_all], list(_TIED_TARGETS))
        after = read_history(path, 'cpu.utilization', after=(0, 10), limit=10)
        self.assertEqual(after, [])
        one = read_history(path, 'cpu.utilization', target_id='cpu:a')
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]['max'], 1.0)

    def test_holes_hot_and_cold_keep_ord_among_tied_starts(self):
        store = self.open('pages.sqlite3')
        # Seal cpu:z into one cold page, leave a hole on slot 1.
        for index in range(HOT_SLOTS):
            if index == 1:
                continue
            store.insert_window(
                'cpu.utilization', 'cpu:z', index * 10, 10,
                float(index + 1), float(index + 1), float(index + 1), 1)
        store.insert_window('cpu.utilization', 'cpu:a', 0, 10, 8, 8, 8, 1)
        store.insert_window('cpu.utilization', 'cpu:m', 0, 10, 9, 9, 9, 1)
        store.insert_window('cpu.utilization', 'cpu:a', 20, 10, 4, 4, 4, 1)
        path = store.config.storage.path
        self.assertEqual(
            store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 1)
        self.assertGreater(
            store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 0)
        at_zero = [
            row['target_id']
            for row in read_history(path, 'cpu.utilization', start=0, end=10)
        ]
        self.assertEqual(at_zero, ['cpu:z', 'cpu:a', 'cpu:m'])
        hole = read_history(path, 'cpu.utilization', start=10, end=20)
        self.assertEqual(hole, [])
        at_twenty = [
            (row['target_id'], row['bucket_start'])
            for row in read_history(path, 'cpu.utilization', start=20, end=30)
        ]
        self.assertEqual(at_twenty, [('cpu:z', 20), ('cpu:a', 20)])
        newest = read_history(path, 'cpu.utilization', start=0, end=10, newest=True)
        self.assertEqual(
            [row['target_id'] for row in newest], ['cpu:z', 'cpu:a', 'cpu:m'])

    def test_same_start_different_width_orders_width_then_ord(self):
        store = self.open('widths.sqlite3')
        store.insert_window('cpu.utilization', 'cpu:z', 0, 20, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'cpu:a', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'cpu:m', 0, 10, 3, 3, 3, 1)
        path = store.config.storage.path
        rows = read_history(path, 'cpu.utilization')
        self.assertEqual(
            [(row['target_id'], row['bucket_seconds']) for row in rows],
            [('cpu:a', 10), ('cpu:m', 10), ('cpu:z', 20)])
        after = read_history(path, 'cpu.utilization', after=(0, 10))
        self.assertEqual(
            [(row['target_id'], row['bucket_seconds']) for row in after],
            [('cpu:z', 20)])

    def test_classic_c5_table_keeps_rowid_tie_order(self):
        store = self.open('classic.sqlite3', layout='classic')
        self._insert_tied(store, 0, 10, (3, 1, 2))
        path = store.config.storage.path
        self.assertEqual(self._targets(path), list(_TIED_TARGETS))
        self.assertEqual(
            self._targets(path, limit=1, newest=True), ['cpu:m'])
        source = inspect.getsource(read_history)
        self.assertIn('FROM metrics_history_v1', source)

    def test_previous_union_windows_view_keeps_packed_ord(self):
        store = self.open('legacy-view.sqlite3')
        self._insert_tied(store, 0, 10, (3, 1, 2))
        store.insert_window('cpu.utilization', 'cpu:z', 10, 10, 4, 4, 4, 1)
        path = store.config.storage.path
        before = [
            (row['target_id'], row['bucket_start'], row['max'])
            for row in read_history(path, 'cpu.utilization')
        ]
        store.conn.execute('DROP VIEW IF EXISTS metrics_history_v1')
        store.conn.execute('DROP VIEW IF EXISTS windows')
        store.conn.execute(_old_windows_view_sql())
        store.conn.execute(METRICS_HISTORY_VIEW)
        store.conn.commit()
        store.close()
        after = [
            (row['target_id'], row['bucket_start'], row['max'])
            for row in read_history(path, 'cpu.utilization')
        ]
        self.assertEqual(after, before)
        self.assertEqual(
            [item[0] for item in after if item[1] == 0], list(_TIED_TARGETS))
        conn = connect_database(path, readonly=True)
        self.addCleanup(conn.close)
        public = [
            tuple(row) for row in conn.execute(
                '''SELECT target_id, bucket_start, max
                   FROM metrics_history_v1
                   WHERE metric=?
                   ORDER BY bucket_start, bucket_seconds''',
                ('cpu.utilization',))]
        reader = [
            (row['target_id'], row['bucket_start'], row['max'])
            for row in read_history(path, 'cpu.utilization')
        ]
        # Public view order without packed.ord is not the reader contract;
        # values still come from metrics_history_v1.
        self.assertEqual(
            sorted(public),
            sorted((row[0], row[1], row[2]) for row in reader))
        self.assertEqual(
            conn.execute(
                "SELECT type FROM sqlite_master WHERE name='metrics_history_v1'"
            ).fetchone()[0],
            'view')
        self.assertIsInstance(
            conn.execute(
                'SELECT max FROM metrics_history_v1 WHERE target_id=?',
                ('cpu:a',)).fetchone()[0],
            float)

    def test_read_history_matches_public_view_for_one_target(self):
        store = self.open('public.sqlite3')
        self._insert_tied(store, 0, 10, (3, 1, 2))
        store.insert_window('cpu.utilization', 'cpu:a', 10, 10, 5, 5, 5, 1)
        path = store.config.storage.path
        source = inspect.getsource(read_history)
        self.assertIn('FROM metrics_history_v1', source)
        conn = sqlite3.connect(path)
        try:
            public = [
                tuple(row) for row in conn.execute(
                    '''SELECT bucket_start, bucket_end, bucket_seconds,
                              min, max, sum, count, average
                       FROM metrics_history_v1
                       WHERE metric=? AND target_id=?
                       ORDER BY bucket_start, bucket_seconds''',
                    ('cpu.utilization', 'cpu:a'))]
        finally:
            conn.close()
        history = [
            (row['bucket_start'], row['bucket_end'], row['bucket_seconds'],
             row['min'], row['max'], row['sum'], row['count'], row['average'])
            for row in read_history(path, 'cpu.utilization', target_id='cpu:a')]
        self.assertEqual(history, public)


if __name__ == '__main__':
    unittest.main()
