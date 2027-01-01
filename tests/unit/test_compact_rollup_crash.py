"""Crash of one compact MetricsStore.rollup writer at a known COMMIT point.

The child is a disposable Python process in the parent TemporaryDirectory.
It opens layout='compact' (packed pages, insertion ordinals from 1) and
stops with os._exit immediately before COMMIT or immediately after a
successful COMMIT. The parent stays alive, reopens the same tiny SQLite,
and checks integrity, packed ordinals, cursor, latest, public min/max/sum,
closed versus still-current windows, first and last seconds, continued
writes, and the absence of double counting. This is a writer crash, not a
power-loss simulation.
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
_BEFORE_COMMIT = 51
_AFTER_COMMIT = 52
_NOW = 200
_NOW_BEFORE_EDGE = 199
_LAYOUT_TOKEN = 'compact-pages-v2'
_CONFIG = '''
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
# Host polls: closed parents [0,20) and the just-closed edge [80,100),
# then the still-current parent [100,120) and the live tail at 120.
_HOST_POLLS = (
    (0, 2.0), (10, 8.0), (80, 3.0), (90, 7.0),
    (100, 4.0), (110, 5.0), (120, 6.0),
)
_TIED_TARGETS = ('cpu:z', 'cpu:a')


def _ensure_root_on_path():
    root = str(ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def _fold(rows):
    if not rows:
        return (0, 0.0, None, None)
    return (
        sum(int(row['count']) for row in rows),
        sum(float(row['sum']) for row in rows),
        min(float(row['min']) for row in rows),
        max(float(row['max']) for row in rows),
    )


def _history(path, start=None, end=None, target_id='host'):
    from watch_dog.metrics.reader import read_history
    kwargs = {'limit': 50}
    if target_id is not None:
        kwargs['target_id'] = target_id
    if start is not None:
        kwargs['start'] = start
    if end is not None:
        kwargs['end'] = end
    return read_history(path, 'cpu.utilization', **kwargs)


def _cpu_latest(path):
    from watch_dog.metrics.reader import read_latest
    rows = [row for row in read_latest(path) if row['metric'] == 'cpu.utilization'
            and row['target_id'] == 'host']
    return None if not rows else (rows[0]['observed_at'], rows[0]['value'])


def _open_store(config_path):
    _ensure_root_on_path()
    from watch_dog.metrics.config import load_metrics_config
    from watch_dog.metrics.storage import MetricsStore
    return MetricsStore(load_metrics_config(config_path), layout='compact')


def _seed(config_path):
    _ensure_root_on_path()
    from watch_dog.metrics.compact import detect_layout
    from watch_dog.metrics.sources import Observation

    store = _open_store(config_path)
    try:
        if store._layout != 'compact' or detect_layout(store.conn) != 'compact':
            raise RuntimeError('seed opened a non-compact metrics database')
        for slot, value in _HOST_POLLS:
            store.commit_poll(
                'cpu', slot, 10, slot + 10,
                (Observation('cpu.utilization', value, None),))
        store.insert_window('cpu.utilization', 'cpu:z', 120, 10, 9.0, 9.0, 9.0, 1)
        store.insert_window('cpu.utilization', 'cpu:a', 120, 10, 1.0, 1.0, 1.0, 1)
        return store.config.storage.path
    finally:
        store.close()


def _child_main(argv):
    _ensure_root_on_path()
    from watch_dog.metrics.compact import detect_layout
    from watch_dog.metrics.storage import MetricsStore
    from watch_dog.metrics.config import load_metrics_config

    mode, config_path, now_text = argv[1], argv[2], argv[3]
    now = int(now_text)
    store = MetricsStore(load_metrics_config(config_path), layout='compact')
    if store._layout != 'compact' or detect_layout(store.conn) != 'compact':
        os._exit(6)
    if mode == 'normal':
        store.rollup(now)
        store.close()
        raise SystemExit(0)
    if mode == 'before-commit':
        def stop_before_commit(_conn):
            os._exit(_BEFORE_COMMIT)

        store.after_parent_insert = stop_before_commit
        store.rollup(now)
        os._exit(3)
    if mode == 'after-commit':
        published = store.rollup(now)
        if published < 1:
            os._exit(4)
        os._exit(_AFTER_COMMIT)
    os._exit(5)


class CutordCompactRollupCrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.launches = 0

    def prepare(self, name):
        folder = self.root / name
        folder.mkdir()
        config_path = folder / 'metrics.toml'
        config_path.write_text(_CONFIG.replace('__DB__', 'metrics.sqlite3'), encoding='utf-8')
        db_path = _seed(config_path)
        return config_path, db_path

    def run_child(self, mode, config_path, now=_NOW):
        self.assertLess(self.launches, 6)
        self.launches += 1
        proc = subprocess.run(
            [sys.executable, '-B', str(Path(__file__).resolve()),
             mode, str(config_path), str(now)],
            cwd=str(ROOT), timeout=10, capture_output=True, text=True)
        return proc

    def reopen(self, config_path):
        store = _open_store(config_path)
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'compact')
        return store

    def assert_compact_ord(self, path):
        _ensure_root_on_path()
        from watch_dog.metrics.compact import LAYOUT_NAME, detect_layout
        from watch_dog.metrics.reader import _packed_ord_sql
        from watch_dog.storage import connect_database

        conn = connect_database(path, readonly=True)
        try:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(detect_layout(conn), 'compact')
            self.assertEqual(LAYOUT_NAME, _LAYOUT_TOKEN)
            token = conn.execute(
                "SELECT value FROM metadata WHERE key='layout'").fetchone()[0]
            self.assertEqual(token, _LAYOUT_TOKEN)
            kind = conn.execute(
                "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0]
            self.assertEqual(kind, 'view')
            rows = list(conn.execute(
                'SELECT metric, target_id, bucket_start, bucket_seconds, ord FROM ('
                + _packed_ord_sql() + ')'))
            ords = [int(row['ord']) for row in rows]
            self.assertTrue(ords)
            self.assertGreaterEqual(min(ords), 1)
            self.assertEqual(len(ords), len(set(ords)))
            packed = conn.execute(
                'SELECT COUNT(*) FROM windows').fetchone()[0]
            self.assertEqual(int(packed), len(rows))
        finally:
            conn.close()

    def host_rows(self, path, start=None, end=None):
        return _history(path, start, end, target_id='host')

    def tied_order(self, path):
        rows = _history(path, 120, 130, target_id=None)
        return [row['target_id'] for row in rows]

    def window_keys(self, rows):
        return [
            (int(row['bucket_start']), int(row['bucket_seconds']),
             int(row['count']), float(row['sum']), float(row['min']), float(row['max']))
            for row in rows
        ]

    def assert_first_last_seconds(self, path, closed):
        first = self.host_rows(path, 0, 1)
        last_closed = self.host_rows(path, 19, 20)
        after_closed = self.host_rows(path, 20, 21)
        edge_first = self.host_rows(path, 80, 81)
        edge_last = self.host_rows(path, 99, 100)
        live_first = self.host_rows(path, 100, 101)
        live_last = self.host_rows(path, 129, 130)
        self.assertEqual(len(first), 1)
        self.assertEqual(int(first[0]['bucket_start']), 0)
        self.assertEqual(len(last_closed), 1)
        self.assertEqual(int(last_closed[0]['bucket_start']), 0 if closed else 10)
        self.assertEqual(after_closed, [])
        self.assertEqual(len(edge_first), 1)
        self.assertEqual(int(edge_first[0]['bucket_start']), 80)
        self.assertEqual(len(edge_last), 1)
        self.assertEqual(int(edge_last[0]['bucket_start']), 80 if closed else 90)
        self.assertEqual(len(live_first), 1)
        self.assertEqual(
            (int(live_first[0]['bucket_start']), int(live_first[0]['bucket_seconds'])),
            (100, 10))
        self.assertEqual(len(live_last), 1)
        self.assertEqual(
            (int(live_last[0]['bucket_start']), int(live_last[0]['bucket_seconds'])),
            (120, 10))

    def continue_write(self, store, path):
        from watch_dog.metrics.sources import Observation
        store.commit_poll(
            'cpu', 130, 10, 140, (Observation('cpu.utilization', 1.5, None),))
        added = self.host_rows(path, 130, 140)
        self.assertEqual(len(added), 1)
        self.assertEqual(
            (int(added[0]['bucket_start']), int(added[0]['bucket_seconds']),
             int(added[0]['count']), float(added[0]['sum'])),
            (130, 10, 1, 1.5))
        self.assertEqual(store.cursor('cpu'), 130)
        self.assertEqual(_cpu_latest(path), ('1970-01-01T00:02:20Z', 1.5))

    def test_compact_ord_rollup_crash_before_and_after_commit(self):
        raw_fold = (7, 35.0, 2.0, 8.0)
        closed_fold = (4, 20.0, 2.0, 8.0)
        live_fold = (3, 15.0, 4.0, 6.0)
        seeded_latest = ('1970-01-01T00:02:10Z', 6.0)
        seeded_ties = ['host', 'cpu:z', 'cpu:a']

        normal_cfg, normal_db = self.prepare('normal')
        before_cfg, before_db = self.prepare('before')
        after_cfg, after_db = self.prepare('after')

        for path in (normal_db, before_db, after_db):
            self.assert_compact_ord(path)
            seeded = self.host_rows(path)
            self.assertEqual(len(seeded), 7)
            self.assertTrue(all(int(row['bucket_seconds']) == 10 for row in seeded))
            self.assertEqual(_fold(seeded), raw_fold)
            self.assertEqual(_cpu_latest(path), seeded_latest)
            self.assertEqual(self.tied_order(path), seeded_ties)
            self.assert_first_last_seconds(path, closed=False)

        seed_store = self.reopen(normal_cfg)
        self.assertEqual(seed_store.cursor('cpu'), 120)
        seed_store.close()

        normal = self.run_child('normal', normal_cfg)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        before = self.run_child('before-commit', before_cfg)
        self.assertEqual(before.returncode, _BEFORE_COMMIT, before.stderr)
        after = self.run_child('after-commit', after_cfg)
        self.assertEqual(after.returncode, _AFTER_COMMIT, after.stderr)
        self.assertEqual(self.launches, 3)

        for path in (normal_db, before_db, after_db):
            self.assert_compact_ord(path)

        normal_rows = self.host_rows(normal_db)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in normal_rows],
            [(0, 20), (80, 20), (100, 10), (110, 10), (120, 10)])
        self.assertEqual(_fold(self.host_rows(normal_db, 0, 100)), closed_fold)
        self.assertEqual(_fold(self.host_rows(normal_db, 100, 130)), live_fold)
        self.assertEqual(_fold(normal_rows), raw_fold)
        self.assertEqual(_cpu_latest(normal_db), seeded_latest)
        self.assertEqual(self.tied_order(normal_db), seeded_ties)
        self.assert_first_last_seconds(normal_db, closed=True)

        before_rows = self.host_rows(before_db)
        self.assertEqual(_fold(before_rows), raw_fold)
        self.assertEqual(len(before_rows), 7)
        self.assertTrue(all(int(row['bucket_seconds']) == 10 for row in before_rows))
        self.assertEqual(
            [(int(row['bucket_start']), int(row['count'])) for row in before_rows],
            [(0, 1), (10, 1), (80, 1), (90, 1), (100, 1), (110, 1), (120, 1)])
        self.assertNotEqual(_fold(before_rows)[0], raw_fold[0] * 2)
        self.assertEqual(_cpu_latest(before_db), seeded_latest)
        self.assertEqual(self.tied_order(before_db), seeded_ties)
        self.assert_first_last_seconds(before_db, closed=False)

        after_rows = self.host_rows(after_db)
        self.assertEqual(self.window_keys(after_rows), self.window_keys(normal_rows))
        self.assertEqual(_fold(after_rows), raw_fold)
        self.assertEqual(_fold(self.host_rows(after_db, 0, 100)), closed_fold)
        self.assertNotEqual(_fold(after_rows)[0], raw_fold[0] + closed_fold[0])
        self.assertEqual(_cpu_latest(after_db), seeded_latest)
        self.assertEqual(self.tied_order(after_db), seeded_ties)
        self.assert_first_last_seconds(after_db, closed=True)

        before_store = self.reopen(before_cfg)
        self.assertEqual(before_store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(before_store.cursor('cpu'), 120)
        self.assertEqual(before_store.rollup(_NOW), 2)
        retried = self.host_rows(before_db)
        self.assertEqual(self.window_keys(retried), self.window_keys(normal_rows))
        self.assertEqual(_fold(retried), raw_fold)
        self.assert_compact_ord(before_db)
        self.assertEqual(self.tied_order(before_db), seeded_ties)
        self.continue_write(before_store, before_db)
        self.assertEqual(_fold(self.host_rows(before_db, 0, 100)), closed_fold)
        self.assert_first_last_seconds(before_db, closed=True)

        after_store = self.reopen(after_cfg)
        self.assertEqual(after_store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(after_store.cursor('cpu'), 120)
        self.assertEqual(after_store.rollup(_NOW), 0)
        again = self.host_rows(after_db)
        self.assertEqual(self.window_keys(again), self.window_keys(normal_rows))
        self.assertEqual(_fold(again), raw_fold)
        self.assert_compact_ord(after_db)
        self.continue_write(after_store, after_db)
        self.assertEqual(_fold(self.host_rows(after_db, 0, 100)), closed_fold)

        normal_store = self.reopen(normal_cfg)
        self.assertEqual(normal_store.cursor('cpu'), 120)
        self.assertEqual(normal_store.rollup(_NOW), 0)
        self.continue_write(normal_store, normal_db)
        self.assertEqual(_fold(self.host_rows(normal_db, 0, 100)), closed_fold)
        self.assertEqual(self.tied_order(normal_db), seeded_ties)
        for path in (normal_db, before_db, after_db):
            self.assert_compact_ord(path)

    def test_stage_edge_keeps_current_parent_until_cutoff(self):
        cfg, path = self.prepare('edge')
        store = self.reopen(cfg)
        self.assertEqual(store.cursor('cpu'), 120)
        self.assertEqual(_cpu_latest(path), ('1970-01-01T00:02:10Z', 6.0))
        published = store.rollup(_NOW_BEFORE_EDGE)
        self.assertEqual(published, 1)
        rows = self.host_rows(path)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in rows],
            [(0, 20), (80, 10), (90, 10), (100, 10), (110, 10), (120, 10)])
        self.assertEqual(_fold(self.host_rows(path, 0, 20)), (2, 10.0, 2.0, 8.0))
        self.assertEqual(_fold(self.host_rows(path, 80, 100)), (2, 10.0, 3.0, 7.0))
        self.assertEqual(self.host_rows(path, 0, 1)[0]['bucket_seconds'], 20)
        self.assertEqual(self.host_rows(path, 19, 20)[0]['bucket_start'], 0)
        self.assertEqual(self.host_rows(path, 80, 81)[0]['bucket_seconds'], 10)
        self.assertEqual(self.host_rows(path, 99, 100)[0]['bucket_start'], 90)
        self.assertEqual(store.cursor('cpu'), 120)
        self.assertEqual(_cpu_latest(path), ('1970-01-01T00:02:10Z', 6.0))
        self.assertEqual(self.tied_order(path), ['host', 'cpu:z', 'cpu:a'])
        self.assert_compact_ord(path)

        self.assertEqual(store.rollup(_NOW), 1)
        closed = self.host_rows(path)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds'])) for row in closed],
            [(0, 20), (80, 20), (100, 10), (110, 10), (120, 10)])
        self.assertEqual(_fold(closed), (7, 35.0, 2.0, 8.0))
        self.assertEqual(self.host_rows(path, 80, 81)[0]['bucket_seconds'], 20)
        self.assertEqual(self.host_rows(path, 99, 100)[0]['bucket_start'], 80)
        self.assertEqual(self.host_rows(path, 100, 101)[0]['bucket_seconds'], 10)
        self.assertEqual(store.rollup(_NOW), 0)
        from watch_dog.metrics.sources import Observation
        store.commit_poll(
            'cpu', 130, 10, 140, (Observation('cpu.utilization', 1.5, None),))
        self.assertEqual(store.cursor('cpu'), 130)
        self.assertEqual(_cpu_latest(path), ('1970-01-01T00:02:20Z', 1.5))
        self.assertEqual(_fold(self.host_rows(path, 0, 100)), (4, 20.0, 2.0, 8.0))
        self.assert_compact_ord(path)
        store.close()

        crash_cfg, crash_db = self.prepare('edge-crash')
        before = self.run_child('before-commit', crash_cfg, now=_NOW_BEFORE_EDGE)
        self.assertEqual(before.returncode, _BEFORE_COMMIT, before.stderr)
        self.assertEqual(self.launches, 1)
        crashed = self.host_rows(crash_db)
        self.assertEqual(len(crashed), 7)
        self.assertTrue(all(int(row['bucket_seconds']) == 10 for row in crashed))
        self.assertEqual(_fold(crashed), (7, 35.0, 2.0, 8.0))
        self.assert_compact_ord(crash_db)
        again = self.reopen(crash_cfg)
        self.assertEqual(again.cursor('cpu'), 120)
        self.assertEqual(_cpu_latest(crash_db), ('1970-01-01T00:02:10Z', 6.0))
        self.assertEqual(again.rollup(_NOW_BEFORE_EDGE), 1)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds']))
             for row in self.host_rows(crash_db)],
            [(0, 20), (80, 10), (90, 10), (100, 10), (110, 10), (120, 10)])
        self.continue_write(again, crash_db)
        self.assertEqual(_fold(self.host_rows(crash_db, 0, 20)), (2, 10.0, 2.0, 8.0))
        self.assert_compact_ord(crash_db)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        _child_main(sys.argv)
    else:
        unittest.main()
