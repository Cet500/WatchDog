"""Check packed series widths.

Every stored width stays reachable, including a rare older width behind many
pages of another width. Lookups survive holes, late inserts, rollback, reopen
and classic restore. Checks use public packed APIs and the windows view.
"""
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    HOT_SLOTS, covers_slot, delete_window_range, expired_after, expired_head,
    forget_bounds, has_window, latest_before,
)
from watch_dog.metrics.config import load_metrics_config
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


def _view_widths(conn, target):
    return tuple(sorted({
        int(row[0]) for row in conn.execute(
            "SELECT bucket_seconds FROM windows WHERE metric='cpu.utilization' AND target_id=?",
            (target,))}))


class SeriesWidthLookupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self, db_name, layout='compact'):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        kwargs = {} if layout is None else {'layout': layout}
        store = MetricsStore(load_metrics_config(path), **kwargs)
        self.addCleanup(store.close)
        return store

    def fill_narrow(self, store, pages=3, target='host', origin=0):
        for index in range(pages * HOT_SLOTS):
            start = origin + index * 10
            store.insert_window(
                'cpu.utilization', target, start, 10, float(index + 1),
                float(index + 1), float(index + 1), 1)

    def test_many_pages_keep_every_other_stored_width(self):
        store = self.open('many-pages.sqlite3')
        self.fill_narrow(store, pages=4)
        store.insert_window('cpu.utilization', 'host', 0, 20, 2, 9, 11, 2)
        store.insert_window('cpu.utilization', 'host', 0, 40, 4, 40, 44, 2)
        store.insert_window('cpu.utilization', 'host', 80, 20, 8, 21, 29, 2)
        self.assertEqual(_view_widths(store.conn, 'host'), (10, 20, 40))
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 81)
        self.assertEqual((previous['bucket_start'], previous['value_max']), (80, 21))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 30, 10, 40))
        self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'host', 1000)['bucket_start'], 310)

    def test_rare_older_width_stays_reachable_behind_later_pages(self):
        store = self.open('rare-old.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 40, 1, 40, 41, 2)
        store.insert_window('cpu.utilization', 'host', -40, 40, 2, 8, 10, 2)
        self.fill_narrow(store, pages=3)
        store.insert_window('cpu.utilization', 'host', 5, 10, 3, 7, 10, 2)
        self.assertEqual(_view_widths(store.conn, 'host'), (10, 40))
        self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', -40, 40))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        self.assertEqual(expired_head(store.conn, 'cpu.utilization', 'host', 10)[:2], (-40, 40))
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 0)
        self.assertEqual((previous['bucket_start'], previous['value_max']), (-40, 8))

    def test_hot_only_width_and_gapped_cold_width_are_both_required(self):
        store = self.open('hot-cold.sqlite3')
        self.fill_narrow(store, pages=2)
        store.insert_window('cpu.utilization', 'host', 0, 20, 2, 20, 22, 2)
        self.assertEqual(int(store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0]), 1)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 20))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))
        self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'host', 1)['value_max'], 20)
        self.assertEqual(_view_widths(store.conn, 'host'), (10, 20))

    def test_late_older_window_of_a_new_width_stays_visible(self):
        store = self.open('late-width.sqlite3')
        self.fill_narrow(store, pages=2)
        store.insert_window('cpu.utilization', 'host', 200, 10, 9, 9, 9, 1)
        self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'host', 201)['bucket_start'], 200)
        store.insert_window('cpu.utilization', 'host', 0, 40, 1, 40, 41, 2)
        self.assertEqual(_view_widths(store.conn, 'host'), (10, 40))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 20, 10, 40))
        forget_bounds(store.conn)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 30, 10, 40))

    def test_equal_start_unaligned_and_ord_keep_wider_parent(self):
        store = self.open('ord-gap.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 20, 9, 9, 9, 1)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 5, 10, 3, 8, 11, 2)
        store.insert_window('cpu.utilization', 'host', 40, 10, 4, 4, 4, 1)
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual((previous['bucket_start'], previous['value_min']), (0, 9.0))
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        head = expired_head(store.conn, 'cpu.utilization', 'host', 50)
        self.assertEqual(head[:2], (0, 20))
        nxt = expired_after(store.conn, 'cpu.utilization', 'host', head[0], head[2], 50)
        self.assertEqual(nxt[:2], (0, 10))
        self.assertEqual(expired_after(store.conn, 'cpu.utilization', 'host', nxt[0], nxt[2], 50)[:2], (5, 10))

    def test_txn_new_width_is_visible_and_rollback_drops_it(self):
        store = self.open('txn-width.sqlite3')
        self.fill_narrow(store, pages=2)
        store.insert_window('cpu.utilization', 'host', 0, 20, 2, 20, 22, 2)
        kept = _view_widths(store.conn, 'host')

        def boom():
            self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'host', 1)['value_max'], 20)
            store.insert_window('cpu.utilization', 'host', 0, 40, 4, 40, 44, 2)
            self.assertEqual(_view_widths(store.conn, 'host'), (10, 20, 40))
            self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'host', 1)['value_max'], 40)
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertEqual(_view_widths(store.conn, 'host'), kept)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 0, 40))
        store.insert_window('cpu.utilization', 'host', 0, 40, 5, 41, 46, 2)
        self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'host', 1)['value_max'], 41)

    def test_commit_sql_width_and_last_page_delete_refresh_lookups(self):
        store = self.open('invalidate.sqlite3')
        self.fill_narrow(store, pages=2)
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 0, 20, 2, 20, 22, 2)")
        store.conn.commit()
        self.assertEqual(_view_widths(store.conn, 'host'), (10, 20))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))
        store.conn.execute(
            "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_seconds=20")
        store.conn.commit()
        self.assertEqual(_view_widths(store.conn, 'host'), (10,))
        self.assertFalse(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))
        store.insert_window('cpu.utilization', 'host', 80, 20, 8, 22, 30, 2)
        store._tx(lambda: delete_window_range(store.conn, 'cpu.utilization', 'host', 10, 0, 1000))
        self.assertEqual(_view_widths(store.conn, 'host'), (20,))
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 100)
        self.assertEqual((previous['bucket_start'], previous['value_max']), (80, 22))

    def test_neighbor_targets_keep_separate_width_sets(self):
        store = self.open('neighbors.sqlite3')
        self.fill_narrow(store, pages=2, target='alpha')
        store.insert_window('cpu.utilization', 'beta', 0, 20, 2, 20, 22, 2)
        store.insert_window('cpu.utilization', 'beta', 0, 40, 4, 40, 44, 2)
        store.insert_window('cpu.utilization', 'gamma', 5, 10, 3, 7, 10, 2)
        self.assertEqual(_view_widths(store.conn, 'alpha'), (10,))
        self.assertEqual(_view_widths(store.conn, 'beta'), (20, 40))
        self.assertEqual(_view_widths(store.conn, 'gamma'), (10,))
        self.assertFalse(covers_slot(store.conn, 'cpu.utilization', 'alpha', 0, 10, 40))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'beta', 10, 10, 40))
        self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'beta', 1)['value_max'], 40)
        self.assertEqual(latest_before(store.conn, 'cpu.utilization', 'gamma', 6)['bucket_start'], 5)
        self.assertIsNone(latest_before(store.conn, 'cpu.utilization', 'missing', 10))

    def test_reopen_restore_and_remigrate_keep_widths_gaps_and_ties(self):
        packed = self.open('roundtrip.sqlite3')
        packed.insert_window('cpu.utilization', 'host', 0, 20, 1, 40, 8, 2)
        packed.insert_window('cpu.utilization', 'host', 0, 10, 2, 9, 4, 2)
        packed.insert_window('cpu.utilization', 'host', 5, 10, 1, 4, 5, 2)
        packed.insert_window('cpu.utilization', 'host', -20, 10, -1, 1, 0, 1)
        self.fill_narrow(packed, pages=2, origin=80)
        kept = [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in packed.windows()]
        cfg = packed.config
        packed.close()
        again = MetricsStore(cfg, layout=None)
        self.addCleanup(again.close)
        self.assertEqual(_view_widths(again.conn, 'host'), (10, 20))
        self.assertEqual(latest_before(again.conn, 'cpu.utilization', 'host', 1)['value_max'], 40)
        self.assertFalse(has_window(again.conn, 'cpu.utilization', 'host', 10, 10))
        again.close()
        restored = MetricsStore(cfg, layout='classic')
        self.addCleanup(restored.close)
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in restored.windows()],
            kept)
        restored.close()
        remounted = MetricsStore(cfg, layout='compact')
        self.addCleanup(remounted.close)
        self.assertEqual(
            [(row['bucket_start'], row['bucket_seconds'], row['value_max']) for row in remounted.windows()],
            kept)
        self.assertEqual(latest_before(remounted.conn, 'cpu.utilization', 'host', 1)['value_max'], 40)
        self.assertEqual(expired_head(remounted.conn, 'cpu.utilization', 'host', 10)[0], -20)
