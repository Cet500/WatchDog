"""Compact transaction edges: cache lifetime, rollback, nested writes, ordinals.

Packed lookups may reuse pages only while SQLite holds the open transaction.
Commit, rollback and close drop that cache so a later reader cannot see a page
that SQLite already discarded.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.compact import (
    covers_slot, expired_after, expired_head, forget_bounds, has_window,
    latest_before, window_targets,
)
from watch_dog.metrics.config import load_metrics_config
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


def _windows(rows):
    return [
        (
            row['metric'], row['target_id'], int(row['bucket_start']), int(row['bucket_seconds']),
            float(row['value_min']), float(row['value_max']), float(row['value_sum']),
            int(row['sample_count']),
        )
        for row in rows
    ]


class CompactTxnEdgeTests(unittest.TestCase):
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

    def test_rollback_drops_the_new_slot_and_keeps_the_old_peak(self):
        store = self.open(_CPU, 'rollback-slot.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 8, 9, 2)

        def boom():
            store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
            self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', 0, 10))
        self.assertEqual(store.windows()[0]['value_max'], 8)
        store.insert_window('cpu.utilization', 'host', 10, 10, 4, 4, 4, 1)
        self.assertEqual(
            next(row['value_max'] for row in store.windows() if row['bucket_start'] == 10),
            4)

    def test_rollback_restores_a_deleted_window_and_drops_the_replacement(self):
        store = self.open(_CPU, 'rollback-both.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)

        def boom():
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=0")
            store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertEqual(
            [(int(row['bucket_start']), float(row['value_max'])) for row in store.windows()],
            [(0, 1.0)])

    def test_commit_does_not_keep_a_stale_missing_or_present_slot(self):
        store = self.open(_CPU, 'cache-commit.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        store.conn.execute(
            "INSERT INTO windows VALUES ('cpu.utilization', 'host', 10, 10, 5, 5, 5, 1)")
        store.conn.commit()
        self.assertTrue(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))
        store.conn.execute(
            "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_start=10")
        store.conn.commit()
        self.assertFalse(has_window(store.conn, 'cpu.utilization', 'host', 10, 10))

    def test_sql_write_in_the_same_transaction_is_visible_after_cache_fill(self):
        store = self.open(_CPU, 'cache-sql.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 2, 2, 1)

        def plant(conn):
            self.assertTrue(has_window(conn, 'cpu.utilization', 'host', 0, 10))
            conn.execute(
                '''INSERT INTO windows(
                       metric, target_id, bucket_start, bucket_seconds,
                       value_min, value_max, value_sum, sample_count)
                   VALUES ('cpu.utilization', 'host', 10, 10, 20, 20, 20, 1)''')
            self.assertTrue(has_window(conn, 'cpu.utilization', 'host', 10, 10))

        store.before_aggregate = plant
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (2, 20, 22, 2))

    def test_duplicate_batch_rolls_back_every_row_of_the_transaction(self):
        store = self.open(_CPU, 'batch.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        before = _windows(store.windows())
        with self.assertRaises(sqlite3.IntegrityError):
            store.insert_windows((
                ('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1),
                ('cpu.utilization', 'host', 0, 10, 9, 9, 9, 1),
            ))
        self.assertEqual(_windows(store.windows()), before)

    def test_nested_transaction_keeps_one_commit_and_one_rollback(self):
        store = self.open(_CPU, 'nested.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)

        def outer():
            store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)

            def inner():
                store.insert_window('cpu.utilization', 'host', 20, 10, 3, 3, 3, 1)

            store._tx(inner)

        store._tx(outer)
        self.assertEqual(
            [row['bucket_start'] for row in store.windows()], [0, 10, 20])

        def boom():
            store.insert_window('cpu.utilization', 'host', 30, 10, 4, 4, 4, 1)

            def inner():
                store.insert_window('cpu.utilization', 'host', 40, 10, 5, 5, 5, 1)
                raise RuntimeError('stop')

            store._tx(inner)

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertEqual(
            [row['bucket_start'] for row in store.windows()], [0, 10, 20])

    def test_commit_polls_writes_two_groups_in_one_transaction(self):
        store = self.open(_CPU_MEMORY, 'polls.sqlite3')
        store.commit_polls((
            ('cpu', 0, 10, 100, (Observation('cpu.utilization', 7, None),), {}),
            ('memory', 0, 10, 100, (Observation('memory.used', 11, None),), {}),
        ))
        rows = {(row['metric'], row['value_max']) for row in store.windows()}
        self.assertEqual(rows, {('cpu.utilization', 7), ('memory.used', 11)})
        store.commit_poll('cpu', 0, 10, 200, (Observation('cpu.utilization', 99, None),))
        cpu = next(row for row in store.windows() if row['metric'] == 'cpu.utilization')
        self.assertEqual(cpu['value_max'], 7)

    def test_misaligned_poll_slot_is_rejected_before_any_window(self):
        store = self.open(_CPU, 'slot.sqlite3')
        with self.assertRaises(MetricsStorageError):
            store.commit_poll('cpu', 5, 10, 100, (Observation('cpu.utilization', 1, None),))
        self.assertEqual(store.windows(), [])

    def test_rollup_interrupt_after_parent_insert_restores_children(self):
        store = self.open(_CPU, 'roll-interrupt.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        snapshot = _windows(store.windows())

        def interrupt(_conn):
            raise RuntimeError('stop')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assertEqual(_windows(store.windows()), snapshot)
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(parent['value_max'], 8)

    def test_closed_bound_survives_commit_and_rebuilds_after_rollback(self):
        store = self.open(_CPU, 'bound.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 8, 10, 2)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        self.assertEqual(store.rollup(120), 1)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        kept = _windows(store.windows())

        def boom():
            store.conn.execute(
                "DELETE FROM windows WHERE metric='cpu.utilization' AND bucket_seconds=20")
            self.assertFalse(covers_slot(
                store.conn, 'cpu.utilization', 'host', 0, 10, 40))
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        self.assertEqual(_windows(store.windows()), kept)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        forget_bounds(store.conn)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))

    def test_unread_child_width_stays_unread_until_the_next_closed_check(self):
        store = self.open(_CPU, 'unset-width.sqlite3')
        store.insert_window('cpu.utilization', 'host', 40, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 0, 20, 2, 9, 11, 2)
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 0, 10, 40))
        store.insert_window('cpu.utilization', 'host', 50, 10, 4, 4, 4, 1)
        self.assertFalse(covers_slot(store.conn, 'cpu.utilization', 'host', 50, 10, 40))
        self.assertTrue(covers_slot(store.conn, 'cpu.utilization', 'host', 10, 10, 40))

    def test_window_targets_cache_sees_a_series_inserted_in_the_same_transaction(self):
        store = self.open(_CPU, 'targets.sqlite3')
        store.insert_window('cpu.utilization', 'alpha', 0, 10, 1, 1, 1, 1)

        def work():
            self.assertEqual(window_targets(store.conn, 'cpu.utilization'), ['alpha'])
            store.insert_window('cpu.utilization', 'beta', 0, 10, 2, 2, 2, 1)
            self.assertEqual(window_targets(store.conn, 'cpu.utilization'), ['alpha', 'beta'])

        store._tx(work)
        self.assertEqual(window_targets(store.conn, 'cpu.utilization'), ['alpha', 'beta'])

    def test_equal_start_latest_before_keeps_the_wider_parent(self):
        store = self.open(_CPU, 'tie.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 0, 20, 9, 9, 9, 1)
        previous = latest_before(store.conn, 'cpu.utilization', 'host', 1)
        self.assertEqual(previous['bucket_start'], 0)
        self.assertEqual(previous['value_min'], 9.0)

    def test_ordinal_counter_rebuilds_after_rollback_so_retention_order_holds(self):
        store = self.open(_CPU, 'ord.sqlite3')
        store.insert_window('cpu.utilization', 'host', 0, 20, 9, 9, 9, 1)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)

        def boom():
            store.insert_window('cpu.utilization', 'host', 20, 10, 3, 3, 3, 1)
            raise RuntimeError('stop')

        with self.assertRaises(RuntimeError):
            store._tx(boom)
        store.insert_window('cpu.utilization', 'host', 20, 10, 4, 4, 4, 1)
        head = expired_head(store.conn, 'cpu.utilization', 'host', 30)
        self.assertEqual(head[:2], (0, 20))
        nxt = expired_after(store.conn, 'cpu.utilization', 'host', head[0], head[2], 30)
        self.assertEqual(nxt[:2], (0, 10))
        later = expired_after(store.conn, 'cpu.utilization', 'host', nxt[0], nxt[2], 30)
        self.assertEqual(later[0], 20)
        self.assertEqual(
            next(row['value_max'] for row in store.windows() if row['bucket_start'] == 20),
            4)


if __name__ == '__main__':
    unittest.main()
