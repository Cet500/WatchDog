"""Classic→Compact read consistency for close series IDs around block 8.

The public reader still sees one history row per stored window. Neighbouring
series whose IDs fall inside or on either side of an 8-wide group must keep
their own min/max/sum/count after migrate and after rollback. Range queries
use the v1 half-open overlap, including holes, several widths and unaligned
starts. Target names that share a prefix stay distinct under exact match.
"""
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
[[storage.stages]]
start_age_seconds = 400
bucket_seconds = 40
[cpu]
interval_seconds = 10
[memory]
enabled = false
''' + _OFF

# Ten close IDs: 1..7 share the first integer-division group of 8, 8..10 the
# next. n1 is a prefix of n10, so a loose name match would mix those series.
_TARGETS = tuple(f'n{index}' for index in range(1, 11))
_HISTORY_COLUMNS = (
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
)


def _value(series_index, width, start):
    return float(series_index * 1000 + width + start)


def _history_tuple(row):
    return (
        row['target_id'],
        int(row['bucket_start']),
        int(row['bucket_end']),
        int(row['bucket_seconds']),
        float(row['min']),
        float(row['max']),
        float(row['sum']),
        int(row['count']),
        float(row['average']),
    )


def _range_tuple(row):
    return (
        int(row['bucket_start']),
        int(row['bucket_end']),
        int(row['bucket_seconds']),
        float(row['min']),
        float(row['max']),
        float(row['sum']),
        int(row['count']),
        float(row['average']),
    )


def _windows_tuple(row):
    return (
        row['metric'],
        row['target_id'],
        int(row['bucket_start']),
        int(row['bucket_seconds']),
        float(row['value_min']),
        float(row['value_max']),
        float(row['value_sum']),
        int(row['sample_count']),
    )


class ClassicToCompactSeriesBlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text(_CPU.replace('__DB__', 'metrics.sqlite3'), encoding='utf-8')
        self.config = load_metrics_config(path)
        self.db = self.config.storage.path

    def _fill_classic(self):
        store = MetricsStore(self.config, layout='classic')
        self.addCleanup(store.close)
        rows = []
        for series_index, target in enumerate(_TARGETS, start=1):
            # Full first page of eight aligned 10 s slots, then a hole, then a
            # later slot so a range can start or end inside the gap.
            starts_10 = (0, 10, 20, 30, 40, 50, 60, 70, 90)
            if series_index % 2 == 0:
                starts_10 = tuple(start for start in starts_10 if start != 30)
            else:
                starts_10 = tuple(start for start in starts_10 if start != 50)
            for start in starts_10:
                value = _value(series_index, 10, start)
                rows.append((
                    'cpu.utilization', target, start, 10, value, value, value, 1))
            for width, start in ((20, 0), (20, 40), (40, 0), (40, 80)):
                value = _value(series_index, width, start)
                rows.append((
                    'cpu.utilization', target, start, width,
                    value, value + 0.5, value + 1.0, 2))
            # Unaligned and negative starts sit off the 8-slot grid.
            if target in ('n7', 'n8', 'n1', 'n10'):
                value = _value(series_index, 10, 5)
                rows.append((
                    'cpu.utilization', target, 5, 10, value, value, value, 1))
                value = _value(series_index, 10, -20)
                rows.append((
                    'cpu.utilization', target, -20, 10, value, value, value, 1))
        store.insert_windows(tuple(rows))
        store.close()

    def _public_rows(self, target=None, start=None, end=None, limit=10000):
        return [
            _history_tuple(row)
            for row in read_history(
                self.db, 'cpu.utilization', target_id=target,
                start=start, end=end, limit=limit)
        ]

    def _old_reader_rows(self, target, start, end):
        conn = connect_database(self.db, readonly=True)
        try:
            columns = tuple(
                row['name'] for row in conn.execute('PRAGMA table_info(metrics_history_v1)'))
            self.assertEqual(columns, _HISTORY_COLUMNS)
            rows = conn.execute(HISTORY_RANGE_SQL, {
                'metric': 'cpu.utilization',
                'target_id': target,
                'start': start,
                'end': end,
                'limit': 10000,
            }).fetchall()
            windows = [
                _windows_tuple(row)
                for row in conn.execute(
                    '''SELECT metric, target_id, bucket_start, bucket_seconds,
                              value_min, value_max, value_sum, sample_count
                       FROM windows
                       WHERE metric=? AND target_id=?
                       ORDER BY bucket_start, bucket_seconds''',
                    ('cpu.utilization', target))
            ]
        finally:
            conn.close()
        return [_range_tuple(row) for row in rows], windows

    def _snapshot(self):
        per_target = {
            target: self._public_rows(target=target)
            for target in _TARGETS
        }
        mixed = self._public_rows()
        ranges = {}
        for target in ('n1', 'n7', 'n8', 'n9', 'n10'):
            for start, end in (
                (0, 80),
                (25, 55),
                (70, 90),
                (79, 80),
                (80, 81),
                (80, 80),
                (90, 70),
                (-20, -10),
                (5, 6),
                (0, 10),
                (10, 20),
            ):
                ranges[(target, start, end)] = self._public_rows(
                    target=target, start=start, end=end)
            old_rows, windows = self._old_reader_rows(target, 0, 80)
            ranges[(target, 'old', 0, 80)] = old_rows
            ranges[(target, 'windows')] = windows
        return {'per_target': per_target, 'mixed': mixed, 'ranges': ranges}

    def _assert_series_isolation(self, snapshot):
        mixed_targets = [row[0] for row in snapshot['mixed']]
        self.assertEqual(set(mixed_targets), set(_TARGETS))
        for series_index, target in enumerate(_TARGETS, start=1):
            rows = snapshot['per_target'][target]
            self.assertTrue(rows, target)
            self.assertTrue(all(row[0] == target for row in rows), target)
            lows = {row[4] for row in rows}
            self.assertTrue(
                all(series_index * 1000 - 50 <= low < series_index * 1000 + 200
                    for low in lows),
                (target, lows))
        # Exact name match: n1 must not absorb n10 even though n1 is a prefix.
        self.assertNotEqual(
            snapshot['per_target']['n1'], snapshot['per_target']['n10'])
        self.assertNotEqual(
            snapshot['per_target']['n7'], snapshot['per_target']['n8'])
        self.assertNotEqual(
            snapshot['per_target']['n8'], snapshot['per_target']['n9'])

    def _assert_exact_bounds(self, snapshot):
        for target, series_index in (('n7', 7), ('n8', 8), ('n1', 1), ('n10', 10)):
            full = snapshot['ranges'][(target, 0, 80)]
            starts_widths = {(row[1], row[3]) for row in full}
            # [0, 80) keeps windows that overlap that half-open interval.
            self.assertIn((0, 10), starts_widths)
            self.assertIn((70, 10), starts_widths)
            self.assertNotIn((90, 10), starts_widths)
            self.assertIn((0, 20), starts_widths)
            self.assertIn((40, 20), starts_widths)
            self.assertIn((0, 40), starts_widths)
            # Width 40 at start 80 ends at 120, so bucket_start < 80 is false.
            self.assertNotIn((80, 40), starts_widths)
            hole = snapshot['ranges'][(target, 70, 90)]
            hole_starts = {row[1] for row in hole if row[3] == 10}
            self.assertIn(70, hole_starts)
            self.assertNotIn(80, hole_starts)
            # 70+10=80 overlaps [79, 80); the same window ends at 80 so [80, 81)
            # does not include it. Width 40 at 80 starts at the open end.
            edge_before = snapshot['ranges'][(target, 79, 80)]
            self.assertIn((70, 10), {(row[1], row[3]) for row in edge_before})
            edge_after = snapshot['ranges'][(target, 80, 81)]
            after_keys = {(row[1], row[3]) for row in edge_after}
            self.assertNotIn((70, 10), after_keys)
            self.assertIn((80, 40), after_keys)
            self.assertEqual(snapshot['ranges'][(target, 80, 80)], [])
            self.assertEqual(snapshot['ranges'][(target, 90, 70)], [])
            unaligned = snapshot['ranges'][(target, 5, 6)]
            unaligned_keys = {(row[1], row[3]) for row in unaligned}
            # [5, 6) overlaps the aligned window [0, 10) and the unaligned
            # window that starts at 5. A hole is not invented at start 10.
            self.assertIn((0, 10), unaligned_keys)
            self.assertIn((5, 10), unaligned_keys)
            self.assertNotIn((10, 10), unaligned_keys)
            self.assertEqual(
                next(row[4] for row in unaligned if row[1] == 5 and row[3] == 10),
                _value(series_index, 10, 5))
            negative = snapshot['ranges'][(target, -20, -10)]
            self.assertEqual(
                [(row[1], row[3]) for row in negative],
                [(-20, 10)])
            # [10, 20) excludes the 10 s window that ends at 10, keeps start 10,
            # and still overlaps the 20 s and 40 s parents that began at 0.
            mid = {(row[1], row[3]) for row in snapshot['ranges'][(target, 10, 20)]}
            self.assertNotIn((0, 10), mid)
            self.assertIn((10, 10), mid)
            self.assertIn((0, 20), mid)
            self.assertIn((0, 40), mid)
            old_rows = snapshot['ranges'][(target, 'old', 0, 80)]
            self.assertEqual(old_rows, [row[1:] for row in full])
            windows = snapshot['ranges'][(target, 'windows')]
            public_keys = [
                (row[1], row[3], row[4], row[5], row[6], row[7])
                for row in snapshot['per_target'][target]
            ]
            window_keys = [
                (row[2], row[3], row[4], row[5], row[6], row[7])
                for row in windows
            ]
            self.assertEqual(window_keys, public_keys)

        # Gap ranges: even series skipped 30, odd series skipped 50.
        even_gap = snapshot['ranges'][('n8', 25, 55)]
        odd_gap = snapshot['ranges'][('n7', 25, 55)]
        self.assertNotIn(30, {row[1] for row in even_gap if row[3] == 10})
        self.assertIn(30, {row[1] for row in odd_gap if row[3] == 10})
        self.assertIn(50, {row[1] for row in even_gap if row[3] == 10})
        self.assertNotIn(50, {row[1] for row in odd_gap if row[3] == 10})

    def test_classic_compact_rollback_keeps_close_series_reads(self):
        self._fill_classic()
        classic = self._snapshot()
        self._assert_series_isolation(classic)
        self._assert_exact_bounds(classic)

        packed = MetricsStore(self.config, layout='compact')
        self.addCleanup(packed.close)
        self.assertEqual(packed._layout, 'compact')
        series_ids = [
            int(row['series_id'])
            for row in packed.conn.execute(
                '''SELECT series_id FROM series_keys
                   WHERE metric='cpu.utilization'
                   ORDER BY series_id''')
        ]
        packed.close()
        self.assertEqual(series_ids, list(range(1, 11)))
        # SQLite integer division: 7/8 == 0 and 8/8 == 1, so n7 and n8 sit on
        # the group boundary; n8 and n9 share the next group.
        self.assertEqual(series_ids[6] // 8, 0)
        self.assertEqual(series_ids[7] // 8, 1)
        self.assertEqual(series_ids[8] // 8, series_ids[7] // 8)

        compact = self._snapshot()
        self.assertEqual(compact, classic)
        self._assert_series_isolation(compact)
        self._assert_exact_bounds(compact)

        restored = MetricsStore(self.config, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        restored.close()
        rolled = self._snapshot()
        self.assertEqual(rolled, classic)
        self._assert_series_isolation(rolled)
        self._assert_exact_bounds(rolled)


if __name__ == '__main__':
    unittest.main()
