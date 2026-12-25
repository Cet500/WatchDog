"""Compare grouped series with Classic on synthetic data.

The compact layout keeps an ordinary ``window_hot`` primary key and groups the cold
secondary index by ``series_id / 8``. These tests compare public windows,
history, rollup, closed-range rejection, retention and packed lookups with a
Classic file after the same inserts. Series on the block edges 7/8 and 15/16
must stay distinct.
"""
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, SERIES_BLOCK, child_span, covers_slot, expired_after, expired_head,
    first_child_start, has_window, latest_before, metric_child_groups, metric_min_start,
    min_child_start, window_targets,
)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest, read_series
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
[cores]
enabled = false
''' + _OFF

_MULTI = '''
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
interval_seconds = 10
[cores]
interval_seconds = 10
''' + _OFF

_RETENTION = '''
[storage]
path = "__DB__"
retention_seconds = 80
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 40
bucket_seconds = 20
[cpu]
interval_seconds = 10
[memory]
interval_seconds = 10
[cores]
interval_seconds = 10
''' + _OFF

_CORE_TARGETS = tuple(f'core:{index:02d}' for index in range(16))


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


def _history_tuple(row):
    return (
        row['bucket_start'], row['bucket_end'], row['bucket_seconds'],
        float(row['min']), float(row['max']), float(row['sum']), int(row['count']),
        float(row['average']),
    )


def _latest_tuple(row):
    value = None if row['value'] is None else float(row['value'])
    return (
        row['metric'], row['target_id'], row['display_path'], row['observed_at'],
        value, row['unit'], row['reason'], row['state'],
    )


class CompactSeriesEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='series-equivalence-')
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

    def snapshot(self, store, metrics):
        path = store.config.storage.path
        history = {}
        for metric in metrics:
            history[metric] = [
                (row['target_id'],) + _history_tuple(row)
                for row in read_history(path, metric, limit=10000)
            ]
            for target in sorted({item[0] for item in history[metric]}):
                history[(metric, target)] = [
                    _history_tuple(row)
                    for row in read_history(path, metric, target_id=target, limit=10000)
                ]
                history[(metric, target, 'hour')] = [
                    _history_tuple(row)
                    for row in read_history(
                        path, metric, target_id=target, start=0, end=3600, limit=1000)
                ]
        public = [
            (
                row['metric'], row['target_id'], int(row['bucket_start']),
                int(row['bucket_seconds']), float(row['min']), float(row['max']),
                float(row['sum']), int(row['count']),
            )
            for row in store.conn.execute(
                '''SELECT metric, target_id, bucket_start, bucket_seconds,
                          min, max, sum, count
                   FROM metrics_history_v1
                   ORDER BY metric, target_id, bucket_start, bucket_seconds''')
        ]
        return {
            'windows': _windows(store.windows()),
            'public': public,
            'history': history,
            'latest': [_latest_tuple(row) for row in read_latest(path)],
            'series': [
                (row['metric'], row['target_id'], row['unit'], int(row['interval_seconds']))
                for row in read_series(path)
            ],
        }

    def assert_same(self, classic, packed, metrics):
        left = self.snapshot(classic, metrics)
        right = self.snapshot(packed, metrics)
        self.assertEqual(left['windows'], right['windows'])
        self.assertEqual(left['public'], right['public'])
        self.assertEqual(left['history'], right['history'])
        self.assertEqual(left['latest'], right['latest'])
        self.assertEqual(left['series'], right['series'])

    def series_map(self, store):
        return {
            (row['metric'], row['target_id']): int(row['series_id'])
            for row in store.conn.execute(
                'SELECT series_id, metric, target_id FROM series_keys')
        }

    def fill_boundary_series(self, store):
        store.insert_window('cpu.utilization', 'host', 0, 10, 1.5, 1.5, 1.5, 1)
        store.insert_window('memory.used', 'host', 0, 10, 100, 100, 100, 1)
        store.insert_window('memory.available', 'host', 0, 10, 200, 200, 200, 1)
        for index, target in enumerate(_CORE_TARGETS):
            value = float(10 + index)
            store.insert_window('cpu.core.utilization', target, 0, 10, value, value, value, 1)
            store.insert_window(
                'cpu.core.utilization', target, 10, 10, value + 0.5, value + 0.5, value + 0.5, 1)

    def test_series_block_edges_keep_distinct_public_history(self):
        classic, packed = self.pair(_MULTI, 'edges')
        for store in (classic, packed):
            self.fill_boundary_series(store)
        mapping = self.series_map(packed)
        ids = sorted(mapping.values())
        self.assertEqual(ids, list(range(1, 20)))
        edge_ids = {7, 8, 15, 16}
        self.assertTrue(edge_ids <= set(ids))
        by_id = {series_id: key for key, series_id in mapping.items()}
        self.assertEqual(7 // SERIES_BLOCK, 0)
        self.assertEqual(8 // SERIES_BLOCK, 1)
        self.assertEqual(15 // SERIES_BLOCK, 1)
        self.assertEqual(16 // SERIES_BLOCK, 2)
        self.assertNotEqual(7 // SERIES_BLOCK, 8 // SERIES_BLOCK)
        self.assertNotEqual(15 // SERIES_BLOCK, 16 // SERIES_BLOCK)
        metrics = ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization')
        self.assert_same(classic, packed, metrics)
        path = packed.config.storage.path
        for series_id in (7, 8, 15, 16):
            metric, target = by_id[series_id]
            rows = read_history(path, metric, target_id=target)
            self.assertEqual(len(rows), 2)
            neighbour = by_id[series_id + 1] if series_id < 19 else by_id[series_id - 1]
            other = read_history(path, neighbour[0], target_id=neighbour[1])
            self.assertNotEqual(
                [(row['min'], row['max']) for row in rows],
                [(row['min'], row['max']) for row in other])
        mixed = packed.conn.execute(
            '''SELECT COUNT(*) FROM window_hot
               WHERE series_id / 8 = 7 / 8 AND series_id = 8''').fetchone()[0]
        self.assertEqual(int(mixed), 0)
        mixed_cold = packed.conn.execute(
            '''SELECT COUNT(*) FROM window_cold
               WHERE series_id / 8 = 15 / 8 AND series_id = 16''').fetchone()[0]
        self.assertEqual(int(mixed_cold), 0)

    def test_same_block_neighbours_do_not_share_slots_or_targets(self):
        classic, packed = self.pair(_MULTI, 'neighbours')
        for store in (classic, packed):
            self.fill_boundary_series(store)
            store.insert_window('cpu.core.utilization', 'core:03', 80, 10, 77, 77, 77, 1)
            store.insert_window('cpu.core.utilization', 'core:04', 90, 10, 88, 88, 88, 1)
            store.insert_window('cpu.core.utilization', 'core:05', 70, 10, 89, 89, 89, 1)
            store.insert_window('cpu.core.utilization', 'core:11', 60, 10, 151, 151, 151, 1)
        mapping = self.series_map(packed)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:03')], 7)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:04')], 8)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:05')], 9)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:11')], 15)
        self.assertEqual(
            mapping[('cpu.core.utilization', 'core:04')] // SERIES_BLOCK,
            mapping[('cpu.core.utilization', 'core:05')] // SERIES_BLOCK)
        self.assertEqual(
            mapping[('cpu.core.utilization', 'core:11')] // SERIES_BLOCK,
            mapping[('cpu.core.utilization', 'core:04')] // SERIES_BLOCK)
        self.assertNotEqual(
            mapping[('cpu.core.utilization', 'core:03')] // SERIES_BLOCK,
            mapping[('cpu.core.utilization', 'core:04')] // SERIES_BLOCK)
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:03', 80, 10))
        self.assertFalse(has_window(packed.conn, 'cpu.core.utilization', 'core:04', 80, 10))
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:04', 90, 10))
        self.assertFalse(has_window(packed.conn, 'cpu.core.utilization', 'core:03', 90, 10))
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:05', 70, 10))
        self.assertFalse(has_window(packed.conn, 'cpu.core.utilization', 'core:04', 70, 10))
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:11', 60, 10))
        self.assertFalse(has_window(packed.conn, 'cpu.core.utilization', 'core:12', 60, 10))
        targets = window_targets(packed.conn, 'cpu.core.utilization')
        self.assertEqual(targets, list(_CORE_TARGETS))
        self.assertEqual(
            first_child_start(packed.conn, 'cpu.core.utilization', 'core:03', 10), 0)
        self.assertEqual(
            min_child_start(packed.conn, 'cpu.core.utilization', 'core:04', 10, 80, 100), 90)
        self.assertEqual(
            min_child_start(packed.conn, 'cpu.core.utilization', 'core:05', 10, 70, 80), 70)
        self.assert_same(
            classic, packed,
            ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))

    def test_seal_merge_late_fill_and_older_page_match_classic(self):
        classic, packed = self.pair(_CPU, 'seal')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 80, 10, 8, 8, 8, 1)
            store.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 2)
            store.insert_window('cpu.utilization', 'host', 20, 10, 3, 9, 12, 2)
            for start in (10, 30, 40, 50, 60, 70):
                value = float(start)
                store.insert_window(
                    'cpu.utilization', 'host', start, 10, value, value, value, 1)
            store.insert_window('cpu.utilization', 'host', 160, 10, 16, 16, 16, 1)
            store.insert_window('cpu.utilization', 'host', 90, 10, 9, 9, 9, 1)
        self.assertEqual(
            store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0] >= 1, True)
        self.assert_same(classic, packed, ('cpu.utilization',))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()],
            list(range(0, 100, 10)) + [160])
        peak = next(row for row in packed.windows() if row['bucket_start'] == 20)
        self.assertEqual(peak['value_max'], 9)
        previous = latest_before(packed.conn, 'cpu.utilization', 'host', 160)
        self.assertEqual(previous['bucket_start'], 90)
        classic_prev = classic.conn.execute(
            '''SELECT bucket_start, value_max FROM windows
               WHERE metric=? AND target_id=? AND bucket_start < ?
               ORDER BY bucket_start DESC LIMIT 1''',
            ('cpu.utilization', 'host', 160)).fetchone()
        self.assertEqual(int(classic_prev['bucket_start']), previous['bucket_start'])
        self.assertEqual(float(classic_prev['value_max']), float(previous['value_max']))

    def test_unaligned_negative_and_nonstandard_starts_match_classic(self):
        classic, packed = self.pair(_CPU, 'unaligned')
        rows = (
            (5, 10, 1, 4, 5, 2),
            (-20, 10, -1, 1, 0, 1),
            (-70, 10, 2, 2, 2, 1),
            (-10, 10, 3, 3, 3, 1),
            (0, 10, 4, 4, 4, 1),
            (15, 10, 6, 6, 6, 1),
        )
        for store in (classic, packed):
            for start, width, vmin, vmax, vsum, count in rows:
                store.insert_window(
                    'cpu.utilization', 'host', start, width, vmin, vmax, vsum, count)
        self.assert_same(classic, packed, ('cpu.utilization',))
        previous = latest_before(packed.conn, 'cpu.utilization', 'host', 6)
        self.assertEqual(previous['bucket_start'], 5)
        self.assertEqual(
            first_child_start(packed.conn, 'cpu.utilization', 'host', 10), -70)
        span = child_span(packed.conn, 'cpu.utilization', 'host', 10, -70, 20)
        classic_span = classic.conn.execute(
            '''SELECT MIN(value_min) AS value_min, MAX(value_max) AS value_max,
                      SUM(value_sum) AS value_sum, SUM(sample_count) AS sample_count
               FROM windows
               WHERE metric=? AND target_id=? AND bucket_start>=? AND bucket_start<?
                 AND bucket_seconds=?''',
            ('cpu.utilization', 'host', -70, 20, 10)).fetchone()
        self.assertEqual(float(span['value_min']), float(classic_span['value_min']))
        self.assertEqual(float(span['value_max']), float(classic_span['value_max']))
        self.assertEqual(float(span['value_sum']), float(classic_span['value_sum']))
        self.assertEqual(int(span['sample_count']), int(classic_span['sample_count']))

    def test_delayed_poll_gap_fill_and_closed_range_match_classic(self):
        classic, packed = self.pair(_CPU, 'delay')
        for store in (classic, packed):
            store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 99.5, None),))
            store.commit_poll('cpu', 20, 10, 140, (Observation('cpu.utilization', 1.1, None),))
            store.commit_poll('cpu', 10, 10, 150, (Observation('cpu.utilization', 4.0, None),))
            store.commit_poll('cpu', 0, 10, 999, (Observation('cpu.utilization', 5.0, None),))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [0, 10, 20])
        self.assert_same(classic, packed, ('cpu.utilization',))
        for store in (classic, packed):
            self.assertEqual(store.rollup(120), 1)
        self.assert_same(classic, packed, ('cpu.utilization',))
        parent = next(row for row in packed.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (4.0, 99.5, 103.5, 2))
        for store in (classic, packed):
            store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 50, None),))
            store.commit_poll('cpu', 30, 10, 210, (Observation('cpu.utilization', 3, None),))
        self.assertTrue(covers_slot(packed.conn, 'cpu.utilization', 'host', 10, 10, 40))
        self.assertFalse(covers_slot(packed.conn, 'cpu.utilization', 'host', 30, 10, 40))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows() if row['bucket_seconds'] == 10],
            [20, 30])
        self.assert_same(classic, packed, ('cpu.utilization',))

    def test_gapped_rollup_across_block_edges_matches_classic(self):
        classic, packed = self.pair(_MULTI, 'gap-roll')
        for store in (classic, packed):
            self.fill_boundary_series(store)
            store.insert_window('cpu.core.utilization', 'core:03', 40, 10, 70, 70, 70, 1)
            store.insert_window('cpu.core.utilization', 'core:04', 50, 10, 80, 80, 80, 1)
            store.insert_window('cpu.core.utilization', 'core:11', 40, 10, 150, 150, 150, 1)
            store.insert_window('cpu.core.utilization', 'core:12', 50, 10, 160, 160, 160, 1)
        span7 = child_span(packed.conn, 'cpu.core.utilization', 'core:03', 10, 40, 60)
        span8 = child_span(packed.conn, 'cpu.core.utilization', 'core:04', 10, 40, 60)
        self.assertEqual(span7['value_max'], 70)
        self.assertEqual(span8['value_max'], 80)
        self.assertIsNone(child_span(packed.conn, 'cpu.core.utilization', 'core:03', 10, 50, 60))
        for store in (classic, packed):
            published = store.rollup(160)
            self.assertGreater(published, 0)
        mapping = self.series_map(packed)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:03')], 7)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:04')], 8)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:11')], 15)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:12')], 16)
        self.assert_same(
            classic, packed,
            ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))
        parents = {
            (row['target_id'], row['bucket_start'], row['value_max'], row['sample_count'])
            for row in packed.windows()
            if row['metric'] == 'cpu.core.utilization' and row['bucket_seconds'] == 20
        }
        self.assertIn(('core:03', 40, 70, 1), parents)
        self.assertIn(('core:04', 40, 80, 1), parents)
        self.assertIn(('core:11', 40, 150, 1), parents)
        self.assertIn(('core:12', 40, 160, 1), parents)

    def test_long_history_rollup_and_second_pass_match_classic(self):
        classic, packed = self.pair(_CPU, 'long')
        for store in (classic, packed):
            for index in range(48):
                value = 99.0 if index == 17 else float(index)
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
            self.assertGreater(store.rollup(400), 0)
            self.assertEqual(store.rollup(400), 0)
            store.insert_window('cpu.utilization', 'host', 480, 10, 48, 48, 48, 1)
            store.insert_window('cpu.utilization', 'host', 490, 10, 49, 49, 49, 1)
            self.assertGreaterEqual(store.rollup(700), 0)
        self.assert_same(classic, packed, ('cpu.utilization',))
        widths = {int(row['bucket_seconds']) for row in packed.windows()}
        self.assertTrue(widths & {20, 40})
        peak = max(float(row['value_max']) for row in packed.windows())
        self.assertEqual(peak, 99.0)
        history = read_history(
            packed.config.storage.path, 'cpu.utilization', target_id='host',
            start=0, end=200, limit=1000)
        self.assertTrue(history)
        newest = read_history(
            packed.config.storage.path, 'cpu.utilization', target_id='host',
            limit=1, newest=True)
        classic_newest = read_history(
            classic.config.storage.path, 'cpu.utilization', target_id='host',
            limit=1, newest=True)
        self.assertEqual(_history_tuple(newest[0]), _history_tuple(classic_newest[0]))

    def test_retention_aging_keeps_later_peak_and_neighbour_series(self):
        classic, packed = self.pair(_RETENTION, 'age')
        for store in (classic, packed):
            self.fill_boundary_series(store)
            for index in range(2, 12):
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10,
                    float(index), float(index), float(index), 1)
            store.insert_window('cpu.utilization', 'host', 120, 10, 99, 99, 99, 1)
            store.rollup(200)
            store.insert_window('cpu.core.utilization', 'core:03', 180, 10, 73, 73, 73, 1)
            store.insert_window('cpu.core.utilization', 'core:04', 180, 10, 84, 84, 84, 1)
            store.insert_window('cpu.core.utilization', 'core:12', 180, 10, 162, 162, 162, 1)
        self.assert_same(
            classic, packed,
            ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))
        remaining = [
            row for row in packed.windows() if row['metric'] == 'cpu.utilization']
        self.assertTrue(remaining)
        self.assertEqual(max(row['value_max'] for row in remaining), 99)
        cores = {
            (row['target_id'], row['bucket_start'], row['value_max'])
            for row in packed.windows()
            if row['target_id'] in ('core:03', 'core:04', 'core:12')
            and row['bucket_start'] == 180
        }
        self.assertEqual(
            cores, {('core:03', 180, 73), ('core:04', 180, 84), ('core:12', 180, 162)})
        mapping = self.series_map(packed)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:03')], 7)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:12')], 16)

    def test_tied_history_without_target_follows_insertion_order(self):
        classic, packed = self.pair(_MULTI, 'ties')
        order = ('core:04', 'core:03', 'core:12', 'core:11', 'host')
        for store in (classic, packed):
            store.insert_window('cpu.core.utilization', 'core:04', 0, 10, 8, 8, 8, 1)
            store.insert_window('cpu.core.utilization', 'core:03', 0, 10, 7, 7, 7, 1)
            store.insert_window('cpu.core.utilization', 'core:12', 0, 10, 16, 16, 16, 1)
            store.insert_window('cpu.core.utilization', 'core:11', 0, 10, 15, 15, 15, 1)
            store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        classic_tied = [
            row['target_id']
            for row in read_history(classic.config.storage.path, 'cpu.core.utilization')
        ]
        packed_tied = [
            row['target_id']
            for row in read_history(packed.config.storage.path, 'cpu.core.utilization')
        ]
        self.assertEqual(classic_tied, packed_tied)
        self.assertEqual(packed_tied, ['core:04', 'core:03', 'core:12', 'core:11'])
        self.assertEqual(order[0], packed_tied[0])
        self.assert_same(classic, packed, ('cpu.utilization', 'cpu.core.utilization'))

    def test_reopen_recalc_and_classic_roundtrip_keep_history(self):
        packed = self.open(_MULTI, 'roundtrip.sqlite3', 'compact')
        self.fill_boundary_series(packed)
        packed.rollup(160)
        path = packed.config.storage.path
        before = self.snapshot(
            packed,
            ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))
        packed.close()
        again = MetricsStore(self.config(_MULTI, 'roundtrip.sqlite3'), layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(
            self.snapshot(
                again,
                ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization')),
            before)
        again.rollup(160)
        self.assertEqual(
            self.snapshot(
                again,
                ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))['windows'],
            before['windows'])
        again.close()
        restored = MetricsStore(self.config(_MULTI, 'roundtrip.sqlite3'), layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        self.assertEqual(_windows(restored.windows()), before['windows'])
        restored.close()
        packed_again = MetricsStore(self.config(_MULTI, 'roundtrip.sqlite3'), layout='compact')
        self.addCleanup(packed_again.close)
        self.assertEqual(_windows(packed_again.windows()), before['windows'])
        restored_history = [
            (row['target_id'], row['bucket_start'], row['bucket_seconds'], float(row['max']))
            for row in read_history(path, 'cpu.core.utilization', limit=10000)
        ]
        packed_history = [
            (row['target_id'], row['bucket_start'], row['bucket_seconds'], float(row['max']))
            for row in read_history(
                packed_again.config.storage.path, 'cpu.core.utilization', limit=10000)
        ]
        self.assertEqual(packed_history, restored_history)
        self.assertTrue(packed_history)

    def test_partial_delete_then_refill_does_not_touch_block_neighbour(self):
        classic, packed = self.pair(_MULTI, 'punch')
        for store in (classic, packed):
            self.fill_boundary_series(store)
            for index in range(2, HOT_SLOTS):
                store.insert_window(
                    'cpu.core.utilization', 'core:03', index * 10, 10,
                    7.0, 7.0, 7.0, 1)
                store.insert_window(
                    'cpu.core.utilization', 'core:04', index * 10, 10,
                    8.0, 8.0, 8.0, 1)

        def punch(store):
            store.conn.execute(
                '''DELETE FROM windows
                   WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?''',
                ('cpu.core.utilization', 'core:03', 30, 10))

        for store in (classic, packed):
            store._tx(lambda store=store: punch(store))
            store.insert_window(
                'cpu.core.utilization', 'core:03', 30, 10, 71, 71, 71, 1)
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:03', 20, 10))
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:04', 30, 10))
        neighbour = next(
            row for row in packed.windows()
            if row['target_id'] == 'core:04' and row['bucket_start'] == 30)
        self.assertEqual(neighbour['value_max'], 8.0)
        filled = next(
            row for row in packed.windows()
            if row['target_id'] == 'core:03' and row['bucket_start'] == 30)
        self.assertEqual(filled['value_max'], 71)
        self.assert_same(classic, packed, ('cpu.core.utilization', 'cpu.utilization'))

    def test_expired_walk_matches_classic_rowid_ties(self):
        classic, packed = self.pair(_CPU, 'expired')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 0, 20, 2, 9, 11, 2)
            store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
            store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
            store.insert_window('cpu.utilization', 'host', 40, 10, 4, 4, 4, 1)
        classic_rows = list(classic.conn.execute(
            '''SELECT bucket_start, bucket_seconds, rowid FROM windows
               WHERE metric=? AND target_id=? AND bucket_start < ?
               ORDER BY bucket_start, rowid''',
            ('cpu.utilization', 'host', 50)))
        packed_walk = []
        head = expired_head(packed.conn, 'cpu.utilization', 'host', 50)
        while head is not None:
            packed_walk.append(head)
            head = expired_after(
                packed.conn, 'cpu.utilization', 'host', head[0], head[2], 50)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in classic_rows],
            [(item[0], item[1]) for item in packed_walk])
        self.assertEqual(packed_walk[0][0], 0)
        self.assertEqual(packed_walk[0][1], 20)
        self.assert_same(classic, packed, ('cpu.utilization',))
        for store in (classic, packed):
            store.rollup(120)
        self.assert_same(classic, packed, ('cpu.utilization',))

    def test_delayed_fill_after_seal_keeps_block_neighbours_apart(self):
        classic, packed = self.pair(_MULTI, 'late-seal')
        for store in (classic, packed):
            self.fill_boundary_series(store)
            store.insert_window('cpu.core.utilization', 'core:03', 80, 10, 70, 70, 70, 1)
            store.insert_window('cpu.core.utilization', 'core:04', 80, 10, 80, 80, 80, 1)
            store.insert_window('cpu.core.utilization', 'core:11', 80, 10, 150, 150, 150, 1)
            store.insert_window('cpu.core.utilization', 'core:12', 80, 10, 160, 160, 160, 1)
            store.insert_window('cpu.core.utilization', 'core:03', 20, 10, 71, 71, 71, 1)
            store.insert_window('cpu.core.utilization', 'core:12', 30, 10, 161, 161, 161, 1)
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:03', 20, 10))
        self.assertFalse(has_window(packed.conn, 'cpu.core.utilization', 'core:04', 20, 10))
        self.assertTrue(has_window(packed.conn, 'cpu.core.utilization', 'core:12', 30, 10))
        self.assertFalse(has_window(packed.conn, 'cpu.core.utilization', 'core:11', 30, 10))
        self.assertEqual(
            latest_before(packed.conn, 'cpu.core.utilization', 'core:03', 80)['bucket_start'], 20)
        self.assertEqual(
            latest_before(packed.conn, 'cpu.core.utilization', 'core:04', 80)['bucket_start'], 10)
        self.assert_same(
            classic, packed,
            ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))
        for store in (classic, packed):
            store.rollup(200)
        self.assert_same(
            classic, packed,
            ('cpu.utilization', 'memory.used', 'memory.available', 'cpu.core.utilization'))

    def test_metric_wide_min_and_groups_respect_series_blocks(self):
        classic, packed = self.pair(_MULTI, 'metric-wide')
        for store in (classic, packed):
            store.insert_window('cpu.core.utilization', 'core:04', 10, 10, 8, 8, 8, 1)
            store.insert_window('cpu.core.utilization', 'core:03', 0, 10, 7, 7, 7, 1)
            store.insert_window('cpu.core.utilization', 'core:03', 10, 10, 17, 17, 17, 1)
            store.insert_window('cpu.core.utilization', 'core:12', 0, 10, 16, 16, 16, 1)
            store.insert_window('cpu.core.utilization', 'core:11', 20, 10, 15, 15, 15, 1)
        mapping = self.series_map(packed)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:04')], 1)
        self.assertEqual(mapping[('cpu.core.utilization', 'core:03')], 2)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10), 0)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 10, 20), 10)
        self.assertIsNone(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 30, 40))
        groups = metric_child_groups(packed.conn, 'cpu.core.utilization', 10, 0, 20)
        by_target = {group['target_id']: group for group in groups}
        self.assertEqual(sorted(by_target), ['core:03', 'core:04', 'core:12'])
        self.assertEqual(by_target['core:03']['sample_count'], 2)
        self.assertEqual(by_target['core:04']['value_max'], 8)
        self.assertEqual(by_target['core:12']['value_max'], 16)
        self.assertNotIn('core:11', by_target)
        classic_groups = list(classic.conn.execute(
            '''SELECT target_id, MIN(value_min) AS value_min, MAX(value_max) AS value_max,
                      SUM(value_sum) AS value_sum, SUM(sample_count) AS sample_count
               FROM windows
               WHERE metric=? AND bucket_seconds=? AND bucket_start>=? AND bucket_start<?
               GROUP BY target_id ORDER BY target_id''',
            ('cpu.core.utilization', 10, 0, 20)))
        self.assertEqual(
            [
                (row['target_id'], float(row['value_min']), float(row['value_max']),
                 float(row['value_sum']), int(row['sample_count']))
                for row in classic_groups
            ],
            [
                (group['target_id'], float(group['value_min']), float(group['value_max']),
                 float(group['value_sum']), int(group['sample_count']))
                for group in groups
            ])
        self.assert_same(classic, packed, ('cpu.core.utilization',))
        point = read_history(
            packed.config.storage.path, 'cpu.core.utilization', target_id='core:03',
            start=0, end=10, limit=10)
        classic_point = read_history(
            classic.config.storage.path, 'cpu.core.utilization', target_id='core:03',
            start=0, end=10, limit=10)
        self.assertEqual([_history_tuple(row) for row in point],
                         [_history_tuple(row) for row in classic_point])
        self.assertEqual(len(point), 1)


if __name__ == '__main__':
    unittest.main()
