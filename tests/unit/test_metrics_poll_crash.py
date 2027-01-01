"""Writer crash at a known commit_poll boundary on a real temporary SQLite file.

A child process stops with os._exit immediately before COMMIT or immediately
after a successful COMMIT, without closing the store. The parent reopens the
same database, checks integrity, contents, cursor/window/latest agreement,
continued writes and the absence of duplicated windows.
"""
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_history, read_latest
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore

ROOT = Path(__file__).resolve().parents[2]
EXIT_BEFORE_COMMIT = 71
EXIT_AFTER_COMMIT = 72
_CPU = '''
[storage]
path = "__DB__"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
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
_CHILD = r'''
import os
import sys
from pathlib import Path

root, config_path, when, slot, value, observed_at, marker = sys.argv[1:8]
sys.path.insert(0, root)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore

EXIT_BEFORE_COMMIT = 71
EXIT_AFTER_COMMIT = 72
slot = int(slot)
value = float(value)
observed_at = int(observed_at)
marker = Path(marker)
cfg = load_metrics_config(config_path)
store = MetricsStore(cfg)
seen_commit = {'n': 0}

def trace(sql):
    text = str(sql).strip().rstrip(';').upper()
    if text == 'COMMIT':
        seen_commit['n'] += 1

store.conn.set_trace_callback(trace)
seen_commit['n'] = 0

def snapshot():
    cursor = store.cursor('cpu')
    window = store.conn.execute(
        "SELECT sample_count, value_max FROM windows "
        "WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?",
        ('cpu.utilization', 'host', slot, 10)).fetchone()
    latest = store.conn.execute(
        "SELECT observed_at, value FROM latest WHERE metric=? AND target_id=?",
        ('cpu.utilization', 'host')).fetchone()
    return cursor, window, latest

def cut(code, phase):
    cursor, window, latest = snapshot()
    marker.write_text(
        '%s commit_traced=%d cursor=%s window=%s latest=%s\n' % (
            phase, seen_commit['n'], cursor,
            None if window is None else int(window['sample_count']),
            None if latest is None else latest['value']),
        encoding='utf-8')
    os._exit(code)

original_tx = store._tx

def hooked_tx(work):
    def wrapped():
        work()
        if when == 'before':
            cut(EXIT_BEFORE_COMMIT, 'before-commit')
    return original_tx(wrapped)

store._tx = hooked_tx
store.commit_poll('cpu', slot, 10, observed_at, (Observation('cpu.utilization', value, None),))
if when == 'after':
    cut(EXIT_AFTER_COMMIT, 'after-commit')
store.close()
sys.exit(3)
'''


def _cpu_latest(path):
    rows = [row for row in read_latest(path) if row['metric'] == 'cpu.utilization']
    return None if not rows else (rows[0]['observed_at'], rows[0]['value'])


def _history_starts(path):
    return [int(row['bucket_start']) for row in read_history(path, 'cpu.utilization', target_id='host', limit=20)]


class MetricsCommitPollCutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.launches = 0

    def config(self, db_name):
        path = self.root / f'{Path(db_name).stem}.toml'
        path.write_text(_CPU.replace('__DB__', db_name), encoding='utf-8')
        return load_metrics_config(path)

    def seed(self, cfg):
        store = MetricsStore(cfg)
        try:
            store.commit_poll('cpu', 0, 10, 100, (Observation('cpu.utilization', 4.5, None),))
            self.assertEqual(store.cursor('cpu'), 0)
            self.assertEqual(_history_starts(cfg.storage.path), [0])
            self.assertEqual(_cpu_latest(cfg.storage.path), ('1970-01-01T00:01:40Z', 4.5))
        finally:
            store.close()

    def run_child(self, cfg, when, slot, value, observed_at, expected):
        self.assertLess(self.launches, 5)
        helper = self.root / f'child-{self.launches}.py'
        helper.write_text(_CHILD, encoding='utf-8')
        marker = self.root / f'reached-{self.launches}.txt'
        self.launches += 1
        result = subprocess.run(
            [sys.executable, '-B', str(helper), str(ROOT), str(cfg.path), when,
             str(slot), str(value), str(observed_at), str(marker)],
            cwd=str(ROOT), timeout=10, capture_output=True, text=True)
        self.assertEqual(
            result.returncode, expected,
            'child did not stop at %s: rc=%s stdout=%r stderr=%r' % (
                when, result.returncode, result.stdout, result.stderr))
        self.assertTrue(marker.is_file(), 'child exited without writing the checkpoint marker')
        return marker.read_text(encoding='utf-8')

    def reopen(self, cfg):
        store = MetricsStore(cfg)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        return store

    def assert_poll(self, store, path, slot, value, observed_iso, starts):
        self.assertEqual(store.cursor('cpu'), slot)
        self.assertEqual(_history_starts(path), starts)
        self.assertEqual(_cpu_latest(path), (observed_iso, value))
        rows = [row for row in store.windows() if int(row['bucket_start']) == slot]
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]['sample_count']), 1)
        self.assertEqual(float(rows[0]['value_max']), value)

    def test_crash_before_commit_keeps_old_cursor_window_and_latest(self):
        cfg = self.config('before-commit.sqlite3')
        path = cfg.storage.path
        self.seed(cfg)
        marker = self.run_child(cfg, 'before', 10, 8.0, 110, EXIT_BEFORE_COMMIT)
        self.assertIn('before-commit', marker)
        self.assertIn('commit_traced=0', marker)
        self.assertIn('cursor=10', marker)
        self.assertIn('window=1', marker)
        self.assertIn('latest=8.0', marker)
        store = self.reopen(cfg)
        self.assertEqual(store.cursor('cpu'), 0)
        self.assertEqual(_history_starts(path), [0])
        self.assertEqual(_cpu_latest(path), ('1970-01-01T00:01:40Z', 4.5))
        self.assertEqual([int(row['bucket_start']) for row in store.windows()], [0])
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 8.0, None),))
        self.assert_poll(store, path, 10, 8.0, '1970-01-01T00:01:50Z', [0, 10])
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 8.0, None),))
        self.assert_poll(store, path, 10, 8.0, '1970-01-01T00:01:50Z', [0, 10])
        store.close()

    def test_crash_after_commit_keeps_new_cursor_window_and_latest(self):
        cfg = self.config('after-commit.sqlite3')
        path = cfg.storage.path
        self.seed(cfg)
        marker = self.run_child(cfg, 'after', 10, 8.0, 110, EXIT_AFTER_COMMIT)
        self.assertIn('after-commit', marker)
        self.assertIn('commit_traced=1', marker)
        self.assertIn('cursor=10', marker)
        self.assertIn('window=1', marker)
        self.assertIn('latest=8.0', marker)
        store = self.reopen(cfg)
        self.assert_poll(store, path, 10, 8.0, '1970-01-01T00:01:50Z', [0, 10])
        store.commit_poll('cpu', 10, 10, 200, (Observation('cpu.utilization', 99.0, None),))
        self.assert_poll(store, path, 10, 8.0, '1970-01-01T00:01:50Z', [0, 10])
        store.commit_poll('cpu', 20, 10, 120, (Observation('cpu.utilization', 1.25, None),))
        self.assert_poll(store, path, 20, 1.25, '1970-01-01T00:02:00Z', [0, 10, 20])
        store.close()

    def test_repeat_crash_in_same_database_then_continue(self):
        cfg = self.config('repeat-cut.sqlite3')
        path = cfg.storage.path
        self.seed(cfg)
        first = self.run_child(cfg, 'before', 10, 8.0, 110, EXIT_BEFORE_COMMIT)
        self.assertIn('before-commit', first)
        self.assertIn('commit_traced=0', first)
        store = self.reopen(cfg)
        self.assertEqual(store.cursor('cpu'), 0)
        self.assertEqual(_history_starts(path), [0])
        self.assertEqual(_cpu_latest(path), ('1970-01-01T00:01:40Z', 4.5))
        store.commit_poll('cpu', 10, 10, 110, (Observation('cpu.utilization', 8.0, None),))
        self.assert_poll(store, path, 10, 8.0, '1970-01-01T00:01:50Z', [0, 10])
        store.close()
        second = self.run_child(cfg, 'after', 20, 1.25, 120, EXIT_AFTER_COMMIT)
        self.assertIn('after-commit', second)
        self.assertIn('commit_traced=1', second)
        again = self.reopen(cfg)
        self.assert_poll(again, path, 20, 1.25, '1970-01-01T00:02:00Z', [0, 10, 20])
        again.commit_poll('cpu', 20, 10, 300, (Observation('cpu.utilization', 50.0, None),))
        self.assertEqual(
            [int(row['sample_count']) for row in again.windows() if int(row['bucket_start']) == 20],
            [1])
        again.commit_poll('cpu', 30, 10, 130, (Observation('cpu.utilization', 3.0, None),))
        self.assert_poll(again, path, 30, 3.0, '1970-01-01T00:02:10Z', [0, 10, 20, 30])
        raw = sqlite3.connect(path)
        try:
            self.assertEqual(raw.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            counts = dict(raw.execute(
                'SELECT bucket_start, COUNT(*) FROM windows GROUP BY bucket_start'))
            self.assertEqual(counts, {0: 1, 10: 1, 20: 1, 30: 1})
        finally:
            raw.close()
        again.close()
        self.assertEqual(self.launches, 2)
        self.assertLessEqual(self.launches, 5)


if __name__ == '__main__':
    unittest.main()
