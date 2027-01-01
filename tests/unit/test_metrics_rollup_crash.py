"""Crash of one MetricsStore.rollup writer at a known transaction point.

The child is a disposable Python process. Exit without finalize happens only
there, via os._exit and a unique return code. The parent reopens the same
temporary SQLite, checks integrity, public history aggregates, continued
writes, and the absence of double counting. This is a writer crash, not a
power-loss simulation.
"""
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
_BEFORE_COMMIT = 41
_AFTER_COMMIT = 42
_NOW = 200
_CLOSED = (0, 20)
_LIVE = (110, 140)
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


def _history(path, start, end):
    from watch_dog.metrics.reader import read_history
    return read_history(
        path, 'cpu.utilization', target_id='host', start=start, end=end, limit=50)


def _seed(config_path):
    _ensure_root_on_path()
    from watch_dog.metrics.config import load_metrics_config
    from watch_dog.metrics.sources import Observation
    from watch_dog.metrics.storage import MetricsStore

    cfg = load_metrics_config(config_path)
    with MetricsStore(cfg) as store:
        for slot, value in ((0, 2.0), (10, 8.0), (110, 4.0), (120, 5.0)):
            store.commit_poll(
                'cpu', slot, 10, slot + 10,
                (Observation('cpu.utilization', value, None),))
    return cfg.storage.path


def _child_main(argv):
    _ensure_root_on_path()
    from watch_dog.metrics.config import load_metrics_config
    from watch_dog.metrics.storage import MetricsStore

    mode, config_path, now_text = argv[1], argv[2], argv[3]
    now = int(now_text)
    store = MetricsStore(load_metrics_config(config_path))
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


class CutrollCrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def prepare(self, name):
        folder = self.root / name
        folder.mkdir()
        config_path = folder / 'metrics.toml'
        config_path.write_text(_CONFIG.replace('__DB__', 'metrics.sqlite3'), encoding='utf-8')
        db_path = _seed(config_path)
        return config_path, db_path

    def run_child(self, mode, config_path):
        proc = subprocess.run(
            [sys.executable, '-B', str(Path(__file__).resolve()), mode, str(config_path), str(_NOW)],
            cwd=str(ROOT), timeout=10, capture_output=True, text=True)
        return proc

    def reopen(self, config_path):
        _ensure_root_on_path()
        from watch_dog.metrics.config import load_metrics_config
        from watch_dog.metrics.storage import MetricsStore
        store = MetricsStore(load_metrics_config(config_path))
        self.addCleanup(store.close)
        return store

    def assert_integrity(self, path):
        from watch_dog.storage import connect_database
        conn = connect_database(path, readonly=True)
        try:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        finally:
            conn.close()

    def public_snapshot(self, path):
        closed = _history(path, *_CLOSED)
        live = _history(path, *_LIVE)
        return closed, live, _fold(closed), _fold(live)

    def continue_write(self, store, path):
        from watch_dog.metrics.sources import Observation
        store.commit_poll(
            'cpu', 130, 10, 140, (Observation('cpu.utilization', 6.0, None),))
        added = _history(path, 130, 140)
        self.assertEqual(len(added), 1)
        self.assertEqual((int(added[0]['bucket_start']), int(added[0]['count']), float(added[0]['sum'])),
                         (130, 1, 6.0))

    def test_rollup_crash_before_and_after_commit_keeps_range_totals(self):
        raw_count, raw_sum, raw_min, raw_max = 2, 10.0, 2.0, 8.0
        live_count, live_sum = 2, 9.0

        normal_cfg, normal_db = self.prepare('normal')
        before_cfg, before_db = self.prepare('before')
        after_cfg, after_db = self.prepare('after')

        seeded_closed, seeded_live, seeded_fold, seeded_live_fold = self.public_snapshot(normal_db)
        self.assertEqual(len(seeded_closed), 2)
        self.assertTrue(all(int(row['bucket_seconds']) == 10 for row in seeded_closed))
        self.assertEqual(seeded_fold, (raw_count, raw_sum, raw_min, raw_max))
        self.assertEqual(seeded_live_fold[:2], (live_count, live_sum))
        self.assertEqual(self.public_snapshot(before_db)[2:], (seeded_fold, seeded_live_fold))
        self.assertEqual(self.public_snapshot(after_db)[2:], (seeded_fold, seeded_live_fold))

        normal = self.run_child('normal', normal_cfg)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        before = self.run_child('before-commit', before_cfg)
        self.assertEqual(before.returncode, _BEFORE_COMMIT, before.stderr)
        after = self.run_child('after-commit', after_cfg)
        self.assertEqual(after.returncode, _AFTER_COMMIT, after.stderr)

        self.assert_integrity(normal_db)
        self.assert_integrity(before_db)
        self.assert_integrity(after_db)

        normal_closed, normal_live, normal_fold, normal_live_fold = self.public_snapshot(normal_db)
        self.assertEqual(len(normal_closed), 1)
        self.assertEqual(int(normal_closed[0]['bucket_seconds']), 20)
        self.assertEqual(normal_fold, (raw_count, raw_sum, raw_min, raw_max))
        self.assertEqual(normal_live_fold[:2], (live_count, live_sum))
        self.assertEqual([(int(row['bucket_start']), int(row['bucket_seconds'])) for row in normal_live],
                         [(110, 10), (120, 10)])

        before_closed, before_live, before_fold, before_live_fold = self.public_snapshot(before_db)
        self.assertEqual(before_fold, seeded_fold)
        self.assertEqual(before_live_fold, seeded_live_fold)
        self.assertEqual(len(before_closed), 2)
        self.assertTrue(all(int(row['bucket_seconds']) == 10 for row in before_closed))
        self.assertEqual([(int(row['bucket_start']), int(row['count'])) for row in before_closed],
                         [(0, 1), (10, 1)])
        self.assertNotEqual(before_fold[0], raw_count * 2)
        self.assertEqual([(int(row['bucket_start']), int(row['bucket_seconds'])) for row in before_live],
                         [(110, 10), (120, 10)])

        after_closed, after_live, after_fold, after_live_fold = self.public_snapshot(after_db)
        self.assertEqual(after_fold, normal_fold)
        self.assertEqual(after_live_fold, normal_live_fold)
        self.assertEqual(
            [(int(row['bucket_start']), int(row['bucket_seconds']), int(row['count']), float(row['sum']))
             for row in after_closed],
            [(int(row['bucket_start']), int(row['bucket_seconds']), int(row['count']), float(row['sum']))
             for row in normal_closed])
        self.assertEqual(len(after_closed), 1)
        self.assertNotEqual(after_fold[0], raw_count * 2)

        before_store = self.reopen(before_cfg)
        self.assertEqual(before_store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(before_store.rollup(_NOW), 1)
        retried_closed, retried_live, retried_fold, retried_live_fold = self.public_snapshot(before_db)
        self.assertEqual(retried_fold, normal_fold)
        self.assertEqual(retried_live_fold, normal_live_fold)
        self.assertEqual(len(retried_closed), 1)
        self.assertEqual(int(retried_closed[0]['bucket_seconds']), 20)
        self.continue_write(before_store, before_db)
        self.assertEqual(_fold(_history(before_db, *_CLOSED)), normal_fold)

        after_store = self.reopen(after_cfg)
        self.assertEqual(after_store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(after_store.rollup(_NOW), 0)
        again_closed, again_live, again_fold, again_live_fold = self.public_snapshot(after_db)
        self.assertEqual(again_fold, normal_fold)
        self.assertEqual(again_live_fold, normal_live_fold)
        self.assertEqual(len(again_closed), 1)
        self.continue_write(after_store, after_db)
        self.assertEqual(_fold(_history(after_db, *_CLOSED)), normal_fold)

        normal_store = self.reopen(normal_cfg)
        self.assertEqual(normal_store.rollup(_NOW), 0)
        self.continue_write(normal_store, normal_db)
        self.assertEqual(_fold(_history(normal_db, *_CLOSED)), normal_fold)
        self.assert_integrity(normal_db)
        self.assert_integrity(before_db)
        self.assert_integrity(after_db)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        _child_main(sys.argv)
    else:
        unittest.main()
