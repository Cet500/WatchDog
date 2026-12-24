"""Skipped slots stay holes; rollup keeps peaks, gaps and closed-range rejection.

A missing poll is not a stored zero. Parent windows aggregate only the children
that exist, and a late child cannot rewrite a closed parent.
"""
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    child_span, covers_slot, expired_after, expired_head, metric_child_groups,
    metric_min_start, min_child_start,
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

_CPU_PLAIN = '''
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


class CompactGapRollupTests(unittest.TestCase):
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

    def test_skipped_poll_leaves_a_hole_and_keeps_the_later_peak(self):
        classic = self.open(_CPU_PLAIN, 'gap-classic.sqlite3', layout='classic')
        packed = self.open(_CPU_PLAIN, 'gap-compact.sqlite3')
        for store in (classic, packed):
            store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 99.5, None),))
            store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 1.1, None),))
            store.commit_poll('cpu', 0, 10, 999, (Observation('cpu.utilization', 5, None),))
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [0, 20])
        self.assertEqual(packed.windows()[0]['value_max'], 99.5)
        newest = read_history(
            packed.config.storage.path, 'cpu.utilization', target_id='host',
            limit=1, newest=True)
        self.assertEqual(newest[0]['bucket_start'], 20)

    def test_late_fill_of_an_open_gap_is_stored_and_closed_gap_is_rejected(self):
        store = self.open(_CPU_PLAIN, 'late-gap.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 80, None),))
        store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 1, None),))
        store.commit_poll('cpu', 10, 10, 130, (Observation('cpu.utilization', 4, None),))
        self.assertEqual(
            [row['bucket_start'] for row in store.windows()], [0, 10, 20])
        self.assertEqual(store.rollup(120), 1)
        before = _windows(store.windows())
        store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 50, None),))
        self.assertEqual(_windows(store.windows()), before)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (4, 80, 84, 2))
        self.assertEqual(
            [row['bucket_start'] for row in store.windows() if row['bucket_seconds'] == 10],
            [20])

    def test_rollup_of_gapped_children_publishes_only_parents_that_have_samples(self):
        classic = self.open(_CPU_PLAIN, 'gap-roll-classic.sqlite3', layout='classic')
        packed = self.open(_CPU_PLAIN, 'gap-roll-compact.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 11, 2)
            store.insert_window('cpu.utilization', 'host', 30, 10, 1, 7, 8, 2)
            self.assertEqual(store.rollup(160), 2)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        parents = [
            (row['bucket_start'], row['value_max'], row['sample_count'])
            for row in packed.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(parents, [(0, 9, 2), (20, 7, 2)])
        self.assertTrue(covers_slot(packed.conn, 'cpu.utilization', 'host', 0, 10, 20))
        self.assertTrue(covers_slot(packed.conn, 'cpu.utilization', 'host', 10, 10, 20))
        self.assertTrue(covers_slot(packed.conn, 'cpu.utilization', 'host', 30, 10, 20))
        packed.commit_poll('cpu', 10, 10, 300, (Observation('cpu.utilization', 50, None),))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows() if row['bucket_seconds'] == 10],
            [])

    def test_current_slot_past_the_newest_parent_stays_open(self):
        store = self.open(_CPU, 'open-slot.sqlite3')
        store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 80, None),))
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 1, None),))
        self.assertEqual(store.rollup(120), 1)
        store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 3, None),))
        store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 99, None),))
        self.assertFalse(covers_slot(store.conn, 'cpu.utilization', 'host', 20, 10, 40))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))
        self.assertEqual(
            [row['bucket_start'] for row in store.windows() if row['bucket_seconds'] == 10],
            [20])
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 80)

    def test_empty_later_stage_and_short_clock_publish_nothing(self):
        store = self.open(_CPU, 'empty-stage.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 5, 6, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 8, 8, 8, 1)
        self.assertEqual(store.rollup(20), 0)
        self.assertEqual(store.rollup(120), 1)
        self.assertEqual(store.rollup(120), 0)
        self.assertEqual(store.rollup(200), 0)
        self.assertEqual(store.rollup(200, batch_limit=0), 0)
        rows = store.windows()
        self.assertEqual([(row['bucket_start'], row['bucket_seconds']) for row in rows], [(0, 20)])
        self.assertEqual(rows[0]['value_max'], 8)

    def test_three_stage_rollup_keeps_the_peak_across_widths(self):
        classic = self.open(_CPU, 'stage3-classic.sqlite3', layout='classic')
        packed = self.open(_CPU, 'stage3-compact.sqlite3')
        for store in (classic, packed):
            for index, value in enumerate((1, 2, 99, 4)):
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
            self.assertEqual(store.rollup(140), 2)
            self.assertEqual(store.rollup(460), 1)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        rows = packed.windows()
        self.assertEqual([(row['bucket_start'], row['bucket_seconds']) for row in rows], [(0, 40)])
        self.assertEqual(rows[0]['value_max'], 99)
        self.assertEqual(rows[0]['sample_count'], 4)

    def test_metric_wide_gap_on_one_target_does_not_hide_the_other_peak(self):
        classic = self.open(_CPU_TWO, 'wide-gap-classic.sqlite3', layout='classic')
        packed = self.open(_CPU_TWO, 'wide-gap.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.core.utilization', 'core:1', 10, 10, 1, 4, 5, 2)
            store.insert_window('cpu.core.utilization', 'core:0', 0, 10, 2, 9, 11, 2)
            store.insert_window('cpu.core.utilization', 'core:0', 10, 10, 6, 6, 6, 1)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10), 0)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 0, 20), 0)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 0, 10), 0)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 10, 20), 10)
        self.assertIsNone(metric_min_start(packed.conn, 'cpu.core.utilization', 0, 0, 20))
        self.assertIsNone(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 20, 40))
        self.assertEqual(metric_child_groups(packed.conn, 'cpu.core.utilization', 10, 20, 20), [])
        self.assertEqual(metric_child_groups(packed.conn, 'cpu.core.utilization', 10, 20, 10), [])
        self.assertEqual(metric_child_groups(packed.conn, 'cpu.core.utilization', 0, 0, 20), [])
        self.assertEqual(metric_child_groups(packed.conn, 'cpu.core.utilization', -10, 0, 20), [])
        groups = metric_child_groups(packed.conn, 'cpu.core.utilization', 10, 0, 20)
        self.assertEqual([group['target_id'] for group in groups], ['core:0', 'core:1'])
        self.assertEqual(
            (groups[0]['value_min'], groups[0]['value_max'], groups[0]['value_sum'],
             groups[0]['sample_count']),
            (2, 9, 17, 3))
        self.assertEqual(
            (groups[1]['value_min'], groups[1]['value_max'], groups[1]['value_sum'],
             groups[1]['sample_count']),
            (1, 4, 5, 2))
        for store in (classic, packed):
            self.assertEqual(store.rollup(120), 2)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        parents = [
            (row['target_id'], row['value_min'], row['value_max'], row['value_sum'],
             row['sample_count'])
            for row in packed.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(parents, [('core:0', 2, 9, 17, 3), ('core:1', 1, 4, 5, 2)])
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows() if row['bucket_seconds'] == 10],
            [])

    def test_metric_wide_gap_on_the_first_target_still_keeps_the_later_peak(self):
        classic = self.open(_CPU_TWO, 'wide-gap-first-classic.sqlite3', layout='classic')
        packed = self.open(_CPU_TWO, 'wide-gap-first.sqlite3')
        for store in (classic, packed):
            store.insert_window('cpu.core.utilization', 'core:0', 10, 10, 1, 4, 5, 2)
            store.insert_window('cpu.core.utilization', 'core:1', 0, 10, 2, 9, 11, 2)
            store.insert_window('cpu.core.utilization', 'core:1', 10, 10, 6, 6, 6, 1)
        self.assertEqual(metric_min_start(packed.conn, 'cpu.core.utilization', 10, 0, 20), 0)
        self.assertIsNone(min_child_start(packed.conn, 'cpu.core.utilization', 'core:0', 10, 0, 10))
        self.assertEqual(min_child_start(packed.conn, 'cpu.core.utilization', 'core:1', 10, 0, 20), 0)
        groups = metric_child_groups(packed.conn, 'cpu.core.utilization', 10, 0, 20)
        self.assertEqual([group['target_id'] for group in groups], ['core:0', 'core:1'])
        self.assertEqual(
            (groups[0]['value_min'], groups[0]['value_max'], groups[0]['value_sum'],
             groups[0]['sample_count']),
            (1, 4, 5, 2))
        self.assertEqual(
            (groups[1]['value_min'], groups[1]['value_max'], groups[1]['value_sum'],
             groups[1]['sample_count']),
            (2, 9, 17, 3))
        for store in (classic, packed):
            self.assertEqual(store.rollup(120), 2)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        parents = [
            (row['target_id'], row['value_min'], row['value_max'], row['value_sum'],
             row['sample_count'])
            for row in packed.windows() if row['bucket_seconds'] == 20]
        self.assertEqual(parents, [('core:0', 1, 4, 5, 2), ('core:1', 2, 9, 17, 3)])
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows() if row['bucket_seconds'] == 10],
            [])

    def test_child_span_and_min_start_respect_holes_and_bounds(self):
        store = self.open(_CPU_PLAIN, 'span.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 20, 10, 3, 8, 11, 2)
        store.insert_window('cpu.utilization', 'host', 40, 10, 4, 4, 4, 1)
        self.assertEqual(min_child_start(store.conn, 'cpu.utilization', 'host', 10, 0, 40), 0)
        self.assertEqual(min_child_start(store.conn, 'cpu.utilization', 'host', 10, 10, 40), 20)
        self.assertIsNone(min_child_start(store.conn, 'cpu.utilization', 'host', 10, 50, 80))
        span = child_span(store.conn, 'cpu.utilization', 'host', 10, 0, 30)
        self.assertEqual(
            (span['value_min'], span['value_max'], span['value_sum'], span['sample_count']),
            (1, 8, 12, 3))
        hole = child_span(store.conn, 'cpu.utilization', 'host', 10, 10, 20)
        self.assertIsNone(hole)

    def test_retention_punches_expired_prefix_and_keeps_the_later_peak(self):
        classic = self.open(_RETENTION, 'ret-classic.sqlite3', layout='classic')
        packed = self.open(_RETENTION, 'ret-compact.sqlite3')
        values = (1, 2, 3, 4, 99, 6, 7, 8)
        for store in (classic, packed):
            for index, value in enumerate(values):
                store.insert_window(
                    'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
            self.assertEqual(store.rollup(50), 0)
            self.assertEqual(store.rollup(100), 0)
        self.assertEqual(_windows(classic.windows()), _windows(packed.windows()))
        self.assertEqual(
            [row['bucket_start'] for row in packed.windows()], [40, 50, 60, 70])
        self.assertEqual(max(row['value_max'] for row in packed.windows()), 99)
        head = expired_head(packed.conn, 'cpu.utilization', 'host', 50)
        self.assertEqual(head[0], 40)
        nxt = expired_after(packed.conn, 'cpu.utilization', 'host', head[0], head[2], 50)
        self.assertIsNone(nxt)

    def test_batch_limit_publishes_one_parent_and_leaves_the_rest(self):
        store = self.open(_CPU_PLAIN, 'batch-limit.sqlite3')
        for index in range(6):
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10,
                float(index + 1), float(index + 1), float(index + 1), 1)
        self.assertEqual(store.rollup(200, batch_limit=1), 1)
        parents = [row for row in store.windows() if row['bucket_seconds'] == 20]
        children = [row for row in store.windows() if row['bucket_seconds'] == 10]
        self.assertEqual(len(parents), 1)
        self.assertEqual(parents[0]['bucket_start'], 0)
        self.assertEqual(parents[0]['value_max'], 2)
        self.assertEqual([row['bucket_start'] for row in children], [20, 30, 40, 50])
        self.assertEqual(store.rollup(200, batch_limit=1), 1)
        self.assertEqual(
            [row['bucket_start'] for row in store.windows() if row['bucket_seconds'] == 20],
            [0, 20])

    def test_existing_parent_absorbs_leftover_children_without_rewriting_the_peak(self):
        store = self.open(_CPU_PLAIN, 'existing-parent.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 20, 2, 9, 11, 2)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        published = store.rollup(120)
        self.assertGreaterEqual(published, 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 9)
        self.assertEqual(
            [row['bucket_start'] for row in store.windows() if row['bucket_seconds'] == 10],
            [])

    def test_deleted_parent_reopens_the_gap_and_keeps_the_later_peak(self):
        store = self.open(_CPU_PLAIN, 'reopen.sqlite3')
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
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max'])
             for row in store.windows()],
            [(0, 10, 9), (10, 10, 4), (40, 10, 7)])


if __name__ == '__main__':
    unittest.main()
