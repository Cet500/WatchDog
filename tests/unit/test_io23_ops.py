"""Packed-page work stays bounded while metrics history grows.

Lookups used by rollup, closed ranges, retention and SMART read the series
index and the pages that overlap the requested range. They do not rescan or
decode the whole history on every call.
"""
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, child_span, covers_slot, delete_window, expired_after, expired_head,
    latest_before, min_child_start, ops, reset_ops,
)
from watch_dog.metrics.config import load_metrics_config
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
[cpu]
interval_seconds = 10
[memory]
enabled = false
''' + _OFF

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


def _fill(store, count, width=10, start=0):
    store.insert_windows(tuple(
        ('cpu.utilization', 'host', start + index * width, width,
         float(index + 1), float(index + 1), float(index + 1), 1)
        for index in range(count)))


class CompactOpsTests(unittest.TestCase):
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

    def _lookup_cost(self, store, history):
        reset_ops()
        last = (history - 1) * 10
        self.assertEqual(
            min_child_start(store.conn, 'cpu.utilization', 'host', 10, 0, last + 10),
            0)
        span = child_span(store.conn, 'cpu.utilization', 'host', 10, last - 10, last + 10)
        self.assertEqual(span['sample_count'], 2)
        self.assertFalse(covers_slot(
            store.conn, 'cpu.utilization', 'host', last, 10, 20))
        previous = latest_before(store.conn, 'cpu.utilization', 'host', last + 10)
        self.assertEqual(previous['bucket_start'], last)
        self.assertIsNone(expired_head(store.conn, 'cpu.utilization', 'host', 0))
        return ops()

    def test_range_lookups_do_not_grow_with_history(self):
        short = self.open(_CPU, 'ops-short.sqlite3')
        long = self.open(_CPU, 'ops-long.sqlite3')
        _fill(short, 32)
        _fill(long, 256)
        short_ops = self._lookup_cost(short, 32)
        long_ops = self._lookup_cost(long, 256)
        self.assertEqual(short_ops['full_scan'], 0)
        self.assertEqual(long_ops['full_scan'], 0)
        self.assertLess(short_ops['page_fetch'], 40)
        self.assertLess(long_ops['page_fetch'], 40)
        self.assertLessEqual(long_ops['page_fetch'], short_ops['page_fetch'] + 8)
        self.assertLess(long_ops['slot_decode'], 80)
        self.assertGreater(long.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 20)

    def test_idle_rollup_and_retention_stay_bounded(self):
        short = self.open(_CPU, 'roll-short.sqlite3')
        long = self.open(_CPU, 'roll-long.sqlite3')
        _fill(short, 32)
        _fill(long, 256)
        reset_ops()
        self.assertEqual(short.rollup(110), 0)
        short_ops = ops()
        reset_ops()
        self.assertEqual(long.rollup(110), 0)
        long_ops = ops()
        self.assertEqual(short_ops['full_scan'], 0)
        self.assertEqual(long_ops['full_scan'], 0)
        self.assertLess(long_ops['page_fetch'], 80)
        self.assertLessEqual(long_ops['page_fetch'], short_ops['page_fetch'] + 16)

        kept = self.open(_RETENTION, 'ret-long.sqlite3')
        _fill(kept, 256)
        reset_ops()
        head = expired_head(kept.conn, 'cpu.utilization', 'host', 10)
        self.assertEqual(head[0], 0)
        nxt = expired_after(kept.conn, 'cpu.utilization', 'host', head[0], head[2], 10)
        self.assertIsNone(nxt)
        cost = ops()
        self.assertEqual(cost['full_scan'], 0)
        self.assertLess(cost['page_fetch'], 40)

    def test_rollup_reads_only_the_parent_span(self):
        store = self.open(_CPU, 'roll-span.sqlite3')
        _fill(store, 256)
        reset_ops()
        published = store.rollup(160)
        self.assertGreater(published, 0)
        cost = ops()
        self.assertEqual(cost['full_scan'], 0)
        pages = store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0]
        self.assertGreater(pages, 8)
        self.assertLess(cost['page_fetch'], pages * 4)
        parents = [
            row for row in store.windows()
            if row['bucket_seconds'] == 20]
        self.assertEqual(len(parents), published)
        self.assertEqual(parents[0]['value_max'], 2.0)
        reset_ops()
        self.assertTrue(covers_slot(
            store.conn, 'cpu.utilization', 'host', 10, 10, 20))
        self.assertFalse(covers_slot(
            store.conn, 'cpu.utilization', 'host', 200, 10, 20))
        cover = ops()
        self.assertEqual(cover['full_scan'], 0)
        self.assertLess(cover['page_fetch'], 20)

    def test_closed_range_late_hole_and_reopen_keep_peaks(self):
        store = self.open(_CPU, 'late.sqlite3')
        for index in range(HOT_SLOTS):
            value = 99.0 if index == 3 else float(index + 1)
            store.insert_window(
                'cpu.utilization', 'host', index * 10, 10, value, value, value, 1)
        store.insert_window('cpu.utilization', 'host', 80, 10, 4, 4, 4, 1)
        store.insert_window('cpu.utilization', 'host', 90, 10, 5, 5, 5, 1)
        self.assertEqual(store.rollup(200), 5)
        before = store.windows()
        store.commit_poll('cpu', 30, 10, 300, (Observation('cpu.utilization', 50, None),))
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in store.windows()],
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in before])
        parent = next(row for row in store.windows() if row['bucket_start'] == 20)
        self.assertEqual(parent['value_max'], 99.0)

        def punch():
            self.assertTrue(delete_window(store.conn, 'cpu.utilization', 'host', 80, 20))
        store._tx(punch)
        store.insert_window('cpu.utilization', 'host', 80, 20, 1, 7, 8, 2)
        filled = next(
            row for row in store.windows()
            if row['bucket_start'] == 80 and row['bucket_seconds'] == 20)
        self.assertEqual(filled['value_max'], 7)
        path = store.config
        kept = [
            (row['bucket_start'], row['bucket_seconds'], row['value_max'])
            for row in store.windows()]
        store.close()
        again = MetricsStore(path, layout='compact')
        self.addCleanup(again.close)
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in again.windows()],
            kept)
        reset_ops()
        previous = latest_before(again.conn, 'cpu.utilization', 'host', 90)
        self.assertEqual(previous['bucket_start'], 80)
        self.assertLess(ops()['page_fetch'], 20)

    def test_rollup_rollback_and_classic_restore_survive_reopen(self):
        store = self.open(_CPU, 'rollback-ops.sqlite3')
        _fill(store, 16)
        snapshot = [
            (row['bucket_start'], row['bucket_seconds'], row['value_max'])
            for row in store.windows()]

        def interrupt(_conn):
            raise RuntimeError('stop')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(200)
        store.after_parent_insert = None
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in store.windows()],
            snapshot)
        self.assertEqual(store.rollup(200), 5)
        kept = [
            (row['bucket_start'], row['bucket_seconds'], row['value_min'], row['value_max'])
            for row in store.windows()]
        path = store.config
        store.close()
        restored = MetricsStore(path, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(restored._layout, 'classic')
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_min'], row['value_max'])
             for row in restored.windows()],
            kept)
        restored.close()
        packed = MetricsStore(path, layout='compact')
        self.addCleanup(packed.close)
        self.assertEqual(packed._layout, 'compact')
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_min'], row['value_max'])
             for row in packed.windows()],
            kept)

    def test_migration_copies_by_rowid_without_rescanning_packed_keys(self):
        classic = self.open(_CPU, 'migrate-ops.sqlite3', layout='classic')
        rows = tuple(
            ('cpu.utilization', 'host', index * 10, 10, 1.0, float(index), float(index), 1)
            for index in range(80))
        classic.insert_windows(rows)
        classic.close()
        reset_ops()
        migrated = self.open(_CPU, 'migrate-ops.sqlite3')
        self.assertEqual(migrated._layout, 'compact')
        self.assertEqual(len(migrated.windows()), 80)
        self.assertEqual(
            migrated.conn.execute(
                "SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
            'compact-pages-v2')
        self.assertIsNone(migrated.conn.execute(
            "SELECT value FROM metadata WHERE key='layout_copy'").fetchone())
        cost = ops()
        self.assertLess(cost['full_scan'], 12)
        migrated.close()
        again = self.open(_CPU, 'migrate-ops.sqlite3', layout=None)
        self.assertEqual(len(again.windows()), 80)
        self.assertEqual(str(again.conn.execute('PRAGMA journal_mode').fetchone()[0]).lower(), 'wal')
        self.assertEqual(int(again.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)


if __name__ == '__main__':
    unittest.main()
