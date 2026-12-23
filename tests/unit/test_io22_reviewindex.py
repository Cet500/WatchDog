"""Independent acceptance of the windows-index hypothesis.

The checks below are separate from tests/unit/test_io22_index.py. They cover
rollback onto the previous index SQL, public views, width-bound cache
invalidation, disappeared targets, plans, and stage profiles that do not match
the collection interval.
"""
import inspect
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import PRODUCT_ID, SCHEMA_VERSION, load_metrics_config
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.storage import (
    WINDOW_CHILD_FIRST_SQL,
    WINDOW_CHILD_MIN_OPEN_SQL,
    WINDOW_CHILD_MIN_SQL,
    WINDOW_CHILD_SPAN_SQL,
    WINDOW_EXPIRED_HEAD_SQL,
    WINDOW_EXPIRED_LATER_SQL,
    WINDOW_EXPIRED_SAME_SQL,
    WINDOW_TARGET_AFTER_SQL,
    WINDOW_TARGET_FROM_SQL,
    MetricsStore,
    _width_bound_key,
)


CPU = '''
[storage]
path = "{name}"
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
[swap]
enabled = false
[volumes]
enabled = false
'''

OLD_INDEX_SQL = '''
CREATE INDEX IF NOT EXISTS windows_by_metric_width
    ON windows(metric, bucket_seconds, bucket_start);
CREATE INDEX IF NOT EXISTS windows_by_start
    ON windows(bucket_start);
'''

HISTORY_COLUMNS = [
    'metric', 'target_id', 'bucket_start', 'bucket_end', 'bucket_seconds',
    'bucket_start_utc', 'bucket_end_utc', 'min', 'max', 'sum', 'count', 'average',
]
LATEST_COLUMNS = [
    'metric', 'target_id', 'display_path', 'observed_at', 'value', 'unit', 'reason', 'state',
]


def _plan(conn, sql, args):
    return '\n'.join(row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, args))


def _indexes(conn):
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='windows'")}


class IndexReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text):
        store = MetricsStore(self.config(text))
        self.addCleanup(store.close)
        return store

    def _bound(self, store, metric='cpu.utilization', width=10):
        row = store.conn.execute(
            'SELECT value FROM metadata WHERE key=?',
            (_width_bound_key(metric, width),)).fetchone()
        return None if row is None else row['value']

    def _rows(self, store, width=None):
        rows = store.windows()
        if width is not None:
            rows = [row for row in rows if row['bucket_seconds'] == width]
        return sorted(
            (row['target_id'], row['bucket_start'], row['value_sum'], row['sample_count'])
            for row in rows)

    def test_pre_epoch_window_waits_until_legacy_cutoff_then_folds_without_loss(self):
        store = self.open(CPU.format(name='epoch.sqlite3'))
        store.insert_window('cpu.utilization', 'gone', -40, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'gone', -30, 10, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'gone', -20, 10, 4, 4, 4, 1)
        store.insert_window('cpu.utilization', 'gone', -10, 10, 5, 5, 5, 1)
        store.insert_window('cpu.utilization', 'host', 0, 10, 7, 7, 7, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 8, 8, 8, 1)
        store.insert_window('cpu.utilization', 'host', 40, 10, 9, 9, 9, 1)
        before = self._rows(store)
        samples = sum(row[3] for row in before)
        total = sum(row[2] for row in before)
        # now=95 -> cutoff=-5. previous_storage returns 0 while cutoff < parent width.
        self.assertEqual(store.rollup(95), 0)
        self.assertEqual(self._rows(store), before)
        # now=110 -> cutoff=10, still below parent width 20.
        self.assertEqual(store.rollup(110), 0)
        self.assertEqual(self._rows(store), before)
        # now=120 -> cutoff=20. Closed parents fold; host 40 stays young.
        self.assertEqual(store.rollup(120), 3)
        self.assertEqual(
            self._rows(store, 20),
            [('gone', -40, 3, 2), ('gone', -20, 9, 2), ('host', 0, 15, 2)])
        self.assertEqual(self._rows(store, 10), [('host', 40, 9, 1)])
        self.assertEqual(sum(row[3] for row in self._rows(store)), samples)
        self.assertEqual(sum(row[2] for row in self._rows(store)), total)
        self.assertEqual(self._bound(store), '40')

    def test_legacy_seed_keeps_a_negative_bound_until_cutoff_reaches_parent_width(self):
        path = self.root / 'legacy.sqlite3'
        self._write_legacy(path, (
            ('gone', -20, 10, 1, 1, 1, 1),
            ('gone', -10, 10, 3, 3, 3, 1),
            ('host', 0, 10, 4, 4, 4, 1),
            ('host', 10, 10, 6, 6, 6, 1),
        ))
        store = self.open(CPU.format(name='legacy.sqlite3'))
        self.assertNotIn('windows_by_metric_width', _indexes(store.conn))
        self.assertEqual(self._bound(store), '-20')
        before = self._rows(store)
        history_before = [
            (row['bucket_start'], row['min'], row['max'], row['sum'], row['count'])
            for row in read_history(path, 'cpu.utilization', 'gone')]
        # now=110 -> cutoff=10 < parent width 20: identity with the seeded rows.
        self.assertEqual(store.rollup(110), 0)
        self.assertEqual(self._rows(store), before)
        self.assertEqual(
            [(row['bucket_start'], row['min'], row['max'], row['sum'], row['count'])
             for row in read_history(path, 'cpu.utilization', 'gone')],
            history_before)
        self.assertEqual(store.rollup(120), 2)
        self.assertEqual(
            self._rows(store, 20),
            [('gone', -20, 4, 2), ('host', 0, 10, 2)])
        self.assertEqual(self._rows(store, 10), [])
        self.assertEqual(sum(row[3] for row in self._rows(store)), 4)
        history = read_history(path, 'cpu.utilization', 'gone')
        self.assertEqual(
            [(row['bucket_start'], row['min'], row['max'], row['sum'], row['count']) for row in history],
            [(-20, 1, 3, 4, 2)])
        self._assert_public_history(path, 'cpu.utilization', 'gone')

    def test_late_negative_insert_lowers_the_bound_and_restart_reloads_it(self):
        store = self.open(CPU.format(name='late.sqlite3'))
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 1, 1, 1, 1)
        before = self._rows(store)
        self.assertEqual(store.rollup(20), 0)
        self.assertEqual(self._rows(store), before)
        store.insert_window('cpu.utilization', 'gone', -20, 10, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'gone', -10, 10, 3, 3, 3, 1)
        pending = self._rows(store)
        self.assertEqual(store.rollup(110), 0)
        self.assertEqual(self._rows(store), pending)
        self.assertEqual(store.rollup(120), 2)
        self.assertEqual(
            self._rows(store, 20),
            [('gone', -20, 5, 2), ('host', 0, 2, 2)])
        self.assertEqual(self._rows(store, 10), [])
        token = self._bound(store)
        store.close()
        again = self.open(CPU.format(name='late.sqlite3'))
        self.assertEqual(again._width_min, {})
        self.assertEqual(self._bound(again), token)
        again.insert_window('cpu.utilization', 'host', -30, 10, 9, 9, 9, 1)
        self.assertEqual(self._bound(again), '-30')
        kept = self._rows(again)
        # now=110 still keeps the late pre-epoch child: cutoff=10 < parent width.
        self.assertEqual(again.rollup(110), 0)
        self.assertEqual(self._rows(again), kept)
        # -30 belongs to parent [-40, -20), which closes once cutoff reaches 20.
        self.assertEqual(again.rollup(120), 1)
        self.assertFalse(any(
            row['bucket_start'] == -30 and row['bucket_seconds'] == 10 for row in again.windows()))
        self.assertTrue(any(
            row['target_id'] == 'host' and row['bucket_start'] == -40
            and row['bucket_seconds'] == 20 and row['value_sum'] == 9
            for row in again.windows()))
        self.assertEqual(
            [(row['bucket_start'], row['value_sum'])
             for row in again.windows()
             if row['target_id'] == 'host' and row['bucket_seconds'] == 20],
            [(-40, 9.0), (0, 2.0)])
        self.assertEqual(sum(row['sample_count'] for row in again.windows()), 5)

    def test_clock_forward_and_backward_keep_the_rows_that_are_not_yet_closed(self):
        store = self.open(CPU.format(name='clock.sqlite3'))
        store.insert_window('cpu.utilization', 'host', 100, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 110, 10, 4, 4, 4, 1)
        store.insert_window('cpu.utilization', 'host', 200, 10, 8, 8, 8, 1)
        self.assertEqual(store.rollup(220), 1)
        self.assertEqual(self._bound(store), '200')
        self.assertTrue(any(row['bucket_start'] == 100 and row['bucket_seconds'] == 20 for row in store.windows()))
        self.assertEqual(store.rollup(120), 0)
        self.assertTrue(any(row['bucket_start'] == 200 and row['bucket_seconds'] == 10 for row in store.windows()))
        store.close()
        restarted = self.open(CPU.format(name='clock.sqlite3'))
        self.assertEqual(self._bound(restarted), '200')
        restarted.insert_window('cpu.utilization', 'host', 40, 10, 6, 6, 6, 1)
        self.assertEqual(self._bound(restarted), '40')
        self.assertEqual(restarted.rollup(220), 1)
        self.assertTrue(any(
            row['bucket_start'] == 40 and row['bucket_seconds'] == 20 and row['value_sum'] == 6
            for row in restarted.windows()))
        self.assertFalse(any(
            row['bucket_start'] == 40 and row['bucket_seconds'] == 10 for row in restarted.windows()))
        self.assertTrue(any(
            row['bucket_start'] == 200 and row['bucket_seconds'] == 10 for row in restarted.windows()))
        self.assertEqual(restarted.rollup(1220), 1)
        self.assertTrue(any(
            row['bucket_start'] == 200 and row['bucket_seconds'] == 20 and row['value_sum'] == 8
            for row in restarted.windows()))

    def test_failed_rollup_drops_the_uncommitted_bound(self):
        store = self.open(CPU.format(name='fail.sqlite3'))
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 3, 3, 3, 1)
        before = store.windows()

        def interrupt(_conn):
            raise RuntimeError('interrupted')

        store.after_parent_insert = interrupt
        with self.assertRaises(RuntimeError):
            store.rollup(120)
        store.after_parent_insert = None
        self.assertEqual(store._width_min, {})
        self.assertIsNone(self._bound(store))
        self.assertEqual(store.windows(), before)
        self.assertEqual(store.rollup(120), 1)
        parent = next(row for row in store.windows() if row['bucket_seconds'] == 20)
        self.assertEqual(
            (parent['bucket_start'], parent['value_min'], parent['value_max'], parent['value_sum'], parent['sample_count']),
            (0, 1, 3, 4, 2))

    def test_stale_non_negative_bound_hides_pre_epoch_rows_until_the_old_index_is_rebuilt(self):
        store = self.open(CPU.format(name='stale.sqlite3'))
        store.insert_window('cpu.utilization', 'gone', -20, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'gone', -10, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 0, 10, 2, 2, 2, 1)
        store.conn.execute(
            '''INSERT INTO metadata(key, value) VALUES(?, '0')
               ON CONFLICT(key) DO UPDATE SET value='0' ''',
            (_width_bound_key('cpu.utilization', 10),))
        store.conn.commit()
        store._width_min.clear()
        before = self._rows(store)
        self.assertEqual(store.rollup(110), 0)
        self.assertEqual(self._rows(store), before)
        # cutoff=20 is enough to fold, but the stale bound still hides starts below 0.
        self.assertEqual(store.rollup(120), 1)
        self.assertEqual(
            self._rows(store, 10),
            [('gone', -20, 1, 1), ('gone', -10, 1, 1)])
        self.assertEqual(self._rows(store, 20), [('host', 0, 2, 1)])
        path = store.config.storage.path
        store.close()
        raw = sqlite3.connect(path)
        raw.executescript(OLD_INDEX_SQL)
        raw.commit()
        raw.close()
        healed = self.open(CPU.format(name='stale.sqlite3'))
        self.assertEqual(self._bound(healed), '-20')
        self.assertFalse(_indexes(healed.conn) & {'windows_by_metric_width', 'windows_by_start'})
        held = self._rows(healed)
        self.assertEqual(healed.rollup(110), 0)
        self.assertEqual(self._rows(healed), held)
        self.assertEqual(healed.rollup(120), 1)
        self.assertEqual(self._rows(healed, 20), [('gone', -20, 2, 2), ('host', 0, 2, 1)])
        self.assertEqual(self._rows(healed, 10), [])
        self.assertEqual(sum(row[3] for row in self._rows(healed)), 3)

    def test_disappeared_targets_fold_and_then_expire_without_a_latest_row(self):
        store = self.open(CPU.format(name='gone.sqlite3'))
        for name in ('gone-a', 'gone-b', 'gone-c'):
            store.insert_window('cpu.utilization', name, 0, 10, 1, 1, 1, 1)
            store.insert_window('cpu.utilization', name, 10, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'live', 500, 10, 4, 4, 4, 1)
        self.assertEqual(store.conn.execute(
            "SELECT COUNT(*) FROM latest WHERE target_id LIKE 'gone-%'").fetchone()[0], 0)
        self.assertEqual(store.rollup(200), 3)
        self.assertEqual(
            sorted(row['target_id'] for row in store.windows() if row['bucket_seconds'] == 20),
            ['gone-a', 'gone-b', 'gone-c'])
        self.assertEqual(self._rows(store, 10), [('live', 500, 4, 1)])
        store.close()

        short = CPU.format(name='gone.sqlite3').replace('retention_seconds = 100000', 'retention_seconds = 30')
        retained = self.open(short)
        self.assertEqual(retained.retention_seconds(), 30)
        # Parents at 0 end at 20. now=60 and retention=30 make cutoff=30, so each is due.
        for _ in range(4):
            self.assertEqual(retained.rollup(60, batch_limit=1), 0)
            if not any(row['target_id'].startswith('gone-') for row in retained.windows()):
                break
        self.assertFalse(any(row['target_id'].startswith('gone-') for row in retained.windows()))
        self.assertEqual(self._rows(retained, 10), [('live', 500, 4, 1)])

    def test_rare_interval_skips_narrower_stages_and_retention_still_moves(self):
        store = self.open('''
[storage]
path = "rare.sqlite3"
retention_seconds = 40
[[storage.stages]]
start_age_seconds = 10
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 40
bucket_seconds = 20
[cpu]
interval_seconds = 30
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
''')
        profile = store.conn.execute(
            "SELECT profile FROM series WHERE metric='cpu.utilization'").fetchone()[0]
        self.assertEqual(json.loads(profile), [[0, 30]])
        store.insert_window('cpu.utilization', 'gone', 0, 30, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'live', 90, 30, 2, 2, 2, 1)
        store.insert_window('cpu.utilization', 'live', 10, 30, 3, 3, 3, 1)
        self.assertEqual(store.rollup(100), 0)
        self.assertFalse(any(row['bucket_seconds'] != 30 for row in store.windows()))
        left = {(row['target_id'], row['bucket_start']) for row in store.windows()}
        self.assertEqual(left, {('live', 90)})

    def test_one_child_in_a_parent_window_still_folds(self):
        store = self.open(CPU.format(name='gap.sqlite3'))
        store.insert_window('cpu.utilization', 'host', 10, 10, 4, 9, 4, 1)
        self.assertEqual(store.rollup(120), 1)
        self.assertEqual(
            self._rows(store, 20),
            [('host', 0, 4, 1)])
        self.assertEqual(self._rows(store, 10), [])

    def test_hot_plans_use_the_primary_key(self):
        store = self.open(CPU.format(name='plan.sqlite3'))
        for target in ('gone', 'host'):
            for start in range(-200, 400, 10):
                store.insert_window('cpu.utilization', target, start, 10, 1, 1, 1, 1)
            store.insert_window('cpu.utilization', target, 0, 20, 1, 1, 1, 1)
        plans = {
            'target': _plan(store.conn, WINDOW_TARGET_FROM_SQL, ('cpu.utilization', '')),
            'target_after': _plan(store.conn, WINDOW_TARGET_AFTER_SQL, ('cpu.utilization', 'gone')),
            'child': _plan(store.conn, WINDOW_CHILD_MIN_SQL, ('cpu.utilization', 'host', -40, 20, 10)),
            'child_open': _plan(store.conn, WINDOW_CHILD_MIN_OPEN_SQL, ('cpu.utilization', 'host', 0, 10)),
            'first': _plan(store.conn, WINDOW_CHILD_FIRST_SQL, ('cpu.utilization', 'host', 10)),
            'span': _plan(store.conn, WINDOW_CHILD_SPAN_SQL, ('cpu.utilization', 'host', -40, -20, 10)),
            'expired': _plan(store.conn, WINDOW_EXPIRED_HEAD_SQL, ('cpu.utilization', 'gone', 0)),
            'expired_same': _plan(store.conn, WINDOW_EXPIRED_SAME_SQL, ('cpu.utilization', 'host', 0, 10)),
            'expired_later': _plan(store.conn, WINDOW_EXPIRED_LATER_SQL, ('cpu.utilization', 'host', -40, 20)),
        }
        for name, plan in plans.items():
            compact = plan.replace(' ', '').upper()
            self.assertIn('SEARCH', compact, name)
            self.assertNotIn('SCAN', compact, name)
            self.assertNotIn('TEMPB-TREE', compact, name)
            self.assertIn('SQLITE_AUTOINDEX_WINDOWS_1', compact, name)
            self.assertNotIn('WINDOWS_BY_METRIC_WIDTH', plan, name)
        ensure = inspect.getsource(MetricsStore._ensure_width_bound)
        self.assertNotIn('_seek_min_from', ensure)
        self.assertIn('_earliest_child_start', ensure)
        body = inspect.getsource(MetricsStore)
        self.assertEqual(body.count('_seed_width_bounds'), 2)

    def test_new_and_legacy_files_round_trip_through_old_index_sql_and_views(self):
        fresh = self.open(CPU.format(name='fresh.sqlite3'))
        fresh.insert_window('cpu.utilization', 'host', 0, 10, 1, 4, 5, 1)
        fresh.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        fresh.commit_poll('cpu', 20, 10, 20, ())
        path = fresh.config.storage.path
        self._assert_views(fresh.conn)
        self.assertEqual(fresh.conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
        self.assertNotEqual(fresh.conn.execute('PRAGMA synchronous').fetchone()[0], 0)
        self.assertEqual(fresh.conn.execute(
            "SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], SCHEMA_VERSION)
        fresh.close()
        self._install_old_indexes(path)
        raw = sqlite3.connect(path)
        minimum = raw.execute(
            'SELECT MIN(bucket_start) FROM windows WHERE metric=? AND bucket_seconds=?',
            ('cpu.utilization', 10)).fetchone()[0]
        self.assertEqual(minimum, 0)
        self.assertIn('windows_by_metric_width', _plan(
            raw, 'SELECT MIN(bucket_start) FROM windows WHERE metric=? AND bucket_seconds=?',
            ('cpu.utilization', 10)))
        self._assert_views(raw)
        raw.close()
        before = read_history(path, 'cpu.utilization', 'host')
        self._assert_public_history(path, 'cpu.utilization', 'host')
        reopened = self.open(CPU.format(name='fresh.sqlite3'))
        self.assertFalse(_indexes(reopened.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertEqual(self._bound(reopened), '0')
        self.assertEqual(read_history(path, 'cpu.utilization', 'host'), before)
        self._assert_public_history(path, 'cpu.utilization', 'host')
        reopened.close()

        legacy = self.root / 'old.sqlite3'
        self._write_legacy(legacy, (
            ('host', 0, 10, 2, 8, 10, 2),
            ('host', 10, 10, 4, 4, 4, 1),
        ))
        migrated = self.open(CPU.format(name='old.sqlite3'))
        self.assertFalse(_indexes(migrated.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertEqual(self._bound(migrated), '0')
        migrated.close()
        self._install_old_indexes(legacy)
        rolled = sqlite3.connect(legacy)
        self.assertIn('windows_by_start', _indexes(rolled))
        self._assert_views(rolled)
        self.assertEqual(rolled.execute(
            "SELECT value FROM metadata WHERE key='product_id'").fetchone()[0], PRODUCT_ID)
        rolled.close()
        again = self.open(CPU.format(name='old.sqlite3'))
        self.assertFalse(_indexes(again.conn) & {'windows_by_metric_width', 'windows_by_start'})
        self.assertEqual(
            [(row['bucket_start'], row['max'], row['count'])
             for row in read_history(legacy, 'cpu.utilization', 'host')],
            [(0, 8, 2), (10, 4, 1)])
        self._assert_public_history(legacy, 'cpu.utilization', 'host')
        self._install_old_indexes(legacy)
        self.assertEqual(
            [(row['bucket_start'], row['max'], row['count'])
             for row in read_history(legacy, 'cpu.utilization', 'host')],
            [(0, 8, 2), (10, 4, 1)])
        self._assert_public_history(legacy, 'cpu.utilization', 'host')

    def _assert_public_history(self, path, metric, target_id):
        source = inspect.getsource(read_history)
        self.assertIn('FROM metrics_history_v1', source)
        conn = sqlite3.connect(path)
        try:
            public = [
                tuple(row) for row in conn.execute(
                    '''SELECT bucket_start, bucket_end, bucket_seconds, min, max, sum, count, average
                       FROM metrics_history_v1
                       WHERE metric=? AND target_id=?
                       ORDER BY bucket_start, bucket_seconds''',
                    (metric, target_id))]
        finally:
            conn.close()
        history = [
            (row['bucket_start'], row['bucket_end'], row['bucket_seconds'],
             row['min'], row['max'], row['sum'], row['count'], row['average'])
            for row in read_history(path, metric, target_id)]
        self.assertEqual(history, public)

    def _assert_views(self, conn):
        history = [row[1] for row in conn.execute('PRAGMA table_info(metrics_history_v1)')]
        latest = [row[1] for row in conn.execute('PRAGMA table_info(metrics_latest_v1)')]
        self.assertEqual(history, HISTORY_COLUMNS)
        self.assertEqual(latest, LATEST_COLUMNS)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM metrics_series_v1').fetchone()[0] > 0, True)
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='metrics_device_links_v1'").fetchone())
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='metrics_smart_baselines_v1'").fetchone())

    def _install_old_indexes(self, path):
        conn = sqlite3.connect(path)
        conn.executescript(OLD_INDEX_SQL)
        conn.commit()
        conn.close()

    def _write_legacy(self, path, windows):
        conn = sqlite3.connect(path)
        conn.executescript('''
            CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE series(
                metric TEXT PRIMARY KEY, unit TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL, profile TEXT NOT NULL);
            CREATE TABLE windows(
                metric TEXT NOT NULL, target_id TEXT NOT NULL,
                bucket_start INTEGER NOT NULL, bucket_seconds INTEGER NOT NULL,
                value_min REAL NOT NULL, value_max REAL NOT NULL, value_sum REAL NOT NULL,
                sample_count INTEGER NOT NULL CHECK(sample_count > 0),
                PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds));
            CREATE TABLE latest(
                metric TEXT NOT NULL, target_id TEXT NOT NULL, observed_at INTEGER,
                value REAL, reason TEXT, display_path TEXT, details TEXT,
                PRIMARY KEY(metric, target_id));
            CREATE TABLE cursors(group_name TEXT PRIMARY KEY, last_slot_start INTEGER NOT NULL);
        ''')
        conn.executescript(OLD_INDEX_SQL)
        conn.execute("INSERT INTO metadata VALUES ('product_id', ?)", (PRODUCT_ID,))
        conn.execute("INSERT INTO metadata VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        conn.execute("INSERT INTO metadata VALUES ('retention_seconds', '100000')")
        conn.execute(
            "INSERT INTO series VALUES ('cpu.utilization', 'percent', 10, ?)",
            (json.dumps([[0, 10], [100, 20]]),))
        for target, start, width, value_min, value_max, value_sum, count in windows:
            conn.execute(
                'INSERT INTO windows VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                ('cpu.utilization', target, start, width, value_min, value_max, value_sum, count))
        conn.commit()
        conn.close()


if __name__ == '__main__':
    unittest.main()
