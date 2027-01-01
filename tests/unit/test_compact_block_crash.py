"""Crash of one compact MetricsStore writer at a hot-block commit_poll boundary.

The child is a disposable Python process. It stops with os._exit immediately
before COMMIT or immediately after a successful COMMIT, without closing the
store. The parent stays alive, reopens the same temporary SQLite, and checks
integrity, packed ORD1, public history aggregates, cursors, latest values,
continued writes and the absence of duplicated or missing slots.
"""
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
EXIT_BEFORE_COMMIT = 81
EXIT_AFTER_COMMIT = 82
HOT_SLOTS = 8
INTERVAL = 10
BOUNDARY_SLOT = 80
CONTINUE_SLOT = 90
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
interval_seconds = 10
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

root, config_path, when, marker = sys.argv[1:5]
sys.path.insert(0, root)
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore

EXIT_BEFORE_COMMIT = 81
EXIT_AFTER_COMMIT = 82
BOUNDARY_SLOT = 80
marker = Path(marker)
cfg = load_metrics_config(config_path)
store = MetricsStore(cfg, layout='compact')
seen_commit = {'n': 0}

def trace(sql):
    text = str(sql).strip().rstrip(';').upper()
    if text == 'COMMIT':
        seen_commit['n'] += 1

store.conn.set_trace_callback(trace)
seen_commit['n'] = 0

def slot_ord(metric, target, start):
    series = store.conn.execute(
        'SELECT series_id FROM series_keys WHERE metric=? AND target_id=?',
        (metric, target)).fetchone()
    if series is None:
        return None
    series_id = int(series['series_id'])
    index = (int(start) // 10) % 8
    base = int(start) - index * 10
    for table in ('window_hot', 'window_cold'):
        row = store.conn.execute(
            'SELECT present, ord%d AS ordinal FROM %s '
            'WHERE series_id=? AND bucket_seconds=? AND base_start=?' % (index, table),
            (series_id, 10, base)).fetchone()
        if row is None:
            continue
        if int(row['present']) & (1 << index):
            return int(row['ordinal'])
    return None

def snapshot():
    cpu_cursor = store.cursor('cpu')
    memory_cursor = store.cursor('memory')
    hot = store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0]
    cold = store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0]
    latest = store.conn.execute(
        "SELECT value FROM latest WHERE metric=? AND target_id=?",
        ('cpu.utilization', 'host')).fetchone()
    return cpu_cursor, memory_cursor, hot, cold, slot_ord(
        'cpu.utilization', 'cpu:a', 10), None if latest is None else latest['value']

def cut(code, phase):
    cpu_cursor, memory_cursor, hot, cold, ord1, latest = snapshot()
    marker.write_text(
        '%s commit_traced=%d cpu_cursor=%s memory_cursor=%s hot=%s cold=%s '
        'ord1=%s latest=%s\n' % (
            phase, seen_commit['n'], cpu_cursor, memory_cursor, hot, cold, ord1, latest),
        encoding='utf-8')
    os._exit(code)

polls = (
    ('cpu', BOUNDARY_SLOT, 10, 180, (
        Observation('cpu.utilization', 6.0, None, 'host'),
        Observation('cpu.utilization', 7.0, None, 'cpu:a'),
    ), {}),
    ('memory', BOUNDARY_SLOT, 10, 180, (
        Observation('memory.available', 180.0, None),
        Observation('memory.used', 90.0, None),
    ), {}),
)

if when == 'normal':
    store.commit_polls(polls)
    store.close()
    raise SystemExit(0)

original_tx = store._tx

def hooked_tx(work):
    def wrapped():
        work()
        if when == 'before':
            cut(EXIT_BEFORE_COMMIT, 'before-commit')
    return original_tx(wrapped)

store._tx = hooked_tx
store.commit_polls(polls)
if when == 'after':
    cut(EXIT_AFTER_COMMIT, 'after-commit')
store.close()
sys.exit(3)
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


def _history(path, metric, target_id, start=None, end=None):
    from watch_dog.metrics.reader import read_history
    return read_history(
        path, metric, target_id=target_id, start=start, end=end, limit=50)


def _latest_map(path):
    from watch_dog.metrics.reader import read_latest
    found = {}
    for row in read_latest(path):
        found[(row['metric'], row['target_id'])] = (row['observed_at'], row['value'])
    return found


def _packed_ords(conn):
    found = []
    for table in ('window_hot', 'window_cold'):
        for row in conn.execute('SELECT * FROM %s' % table):
            present = int(row['present'])
            for index in range(HOT_SLOTS):
                if present & (1 << index):
                    found.append(int(row['ord%d' % index]))
    return found


def _page_slot(conn, metric, target, start, field):
    series = conn.execute(
        'SELECT series_id FROM series_keys WHERE metric=? AND target_id=?',
        (metric, target)).fetchone()
    if series is None:
        return None
    series_id = int(series['series_id'])
    index = (int(start) // INTERVAL) % HOT_SLOTS
    base = int(start) - index * INTERVAL
    for table in ('window_hot', 'window_cold'):
        row = conn.execute(
            'SELECT present, %s%d AS value FROM %s '
            'WHERE series_id=? AND bucket_seconds=? AND base_start=?'
            % (field, index, table),
            (series_id, INTERVAL, base)).fetchone()
        if row is None:
            continue
        if int(row['present']) & (1 << index):
            return row['value']
    return None


class CutblockCrashTests(unittest.TestCase):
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
        db_path = self.seed(config_path)
        return config_path, db_path

    def seed(self, config_path):
        _ensure_root_on_path()
        from watch_dog.metrics.compact import LAYOUT_NAME, detect_layout
        from watch_dog.metrics.config import load_metrics_config
        from watch_dog.metrics.sources import Observation
        from watch_dog.metrics.storage import MetricsStore

        cfg = load_metrics_config(config_path)
        store = MetricsStore(cfg, layout='compact')
        try:
            self.assertEqual(store._layout, 'compact')
            self.assertEqual(detect_layout(store.conn), 'compact')
            self.assertEqual(
                store.conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()[0],
                LAYOUT_NAME)
            self.assertEqual(
                store.conn.execute("SELECT type FROM sqlite_master WHERE name='windows'").fetchone()[0],
                'view')
            store.commit_polls((
                ('cpu', 0, 10, 100, (
                    Observation('cpu.utilization', 2.0, None, 'host'),
                ), {}),
                ('memory', 0, 10, 100, (
                    Observation('memory.available', 100.0, None),
                    Observation('memory.used', 50.0, None),
                ), {}),
            ))
            store.commit_poll(
                'cpu', 10, 10, 110, (Observation('cpu.utilization', 4.0, None, 'cpu:a'),))
            store.commit_poll(
                'memory', 10, 10, 110, (Observation('memory.available', 110.0, None),))
            store.commit_polls((
                ('cpu', 20, 10, 120, (
                    Observation('cpu.utilization', 8.0, None, 'host'),
                    Observation('cpu.utilization', 1.5, None, 'cpu:a'),
                ), {}),
                ('memory', 20, 10, 120, (
                    Observation('memory.used', 70.0, None),
                ), {}),
            ))
            store.commit_poll(
                'cpu', 30, 10, 130, (Observation('cpu.utilization', 3.5, None, 'cpu:a'),))
            store.commit_poll(
                'memory', 30, 10, 130, (Observation('memory.available', 130.0, None),))
            store.commit_poll(
                'cpu', 40, 10, 140, (Observation('cpu.utilization', 3.0, None, 'host'),))
            store.commit_poll(
                'cpu', 50, 10, 150, (Observation('cpu.utilization', 2.5, None, 'cpu:a'),))
            store.commit_poll(
                'cpu', 60, 10, 160, (Observation('cpu.utilization', 5.0, None, 'host'),))
            self.assertEqual(store.cursor('cpu'), 60)
            self.assertEqual(store.cursor('memory'), 30)
            self.assertGreater(
                store.conn.execute('SELECT COUNT(*) FROM window_hot').fetchone()[0], 0)
            self.assertEqual(
                store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 0)
            self.assertIsNone(_page_slot(store.conn, 'cpu.utilization', 'host', 10, 'ord'))
            self.assertIsNotNone(_page_slot(store.conn, 'cpu.utilization', 'cpu:a', 10, 'ord'))
            self.assertIsNone(_page_slot(store.conn, 'cpu.utilization', 'cpu:a', 0, 'ord'))
            ords = _packed_ords(store.conn)
            self.assertEqual(len(ords), len(set(ords)))
            self.assertTrue(all(value >= 1 for value in ords))
        finally:
            store.close()
        return cfg.storage.path

    def run_child(self, mode, config_path):
        self.assertLess(self.launches, 6)
        helper = self.root / ('child-%d.py' % self.launches)
        helper.write_text(_CHILD, encoding='utf-8')
        marker = self.root / ('reached-%d.txt' % self.launches)
        self.launches += 1
        result = subprocess.run(
            [sys.executable, '-B', str(helper), str(ROOT), str(config_path), mode, str(marker)],
            cwd=str(ROOT), timeout=10, capture_output=True, text=True)
        return result, marker

    def reopen(self, config_path):
        _ensure_root_on_path()
        from watch_dog.metrics.compact import detect_layout
        from watch_dog.metrics.config import load_metrics_config
        from watch_dog.metrics.storage import MetricsStore
        store = MetricsStore(load_metrics_config(config_path), layout='compact')
        self.addCleanup(store.close)
        self.assertEqual(store._layout, 'compact')
        self.assertEqual(detect_layout(store.conn), 'compact')
        self.assertEqual(store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        return store

    def assert_integrity(self, path):
        from watch_dog.storage import connect_database
        conn = connect_database(path, readonly=True)
        try:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        finally:
            conn.close()

    def public_snapshot(self, path):
        host = _history(path, 'cpu.utilization', 'host')
        spare = _history(path, 'cpu.utilization', 'cpu:a')
        available = _history(path, 'memory.available', 'host')
        used = _history(path, 'memory.used', 'host')
        return {
            'host': host,
            'spare': spare,
            'available': available,
            'used': used,
            'host_fold': _fold(host),
            'spare_fold': _fold(spare),
            'available_fold': _fold(available),
            'used_fold': _fold(used),
            'latest': _latest_map(path),
            'host_starts': [int(row['bucket_start']) for row in host],
            'spare_starts': [int(row['bucket_start']) for row in spare],
            'available_starts': [int(row['bucket_start']) for row in available],
            'used_starts': [int(row['bucket_start']) for row in used],
        }

    def assert_seeded(self, snap):
        self.assertEqual(snap['host_starts'], [0, 20, 40, 60])
        self.assertEqual(snap['spare_starts'], [10, 20, 30, 50])
        self.assertEqual(snap['available_starts'], [0, 10, 30])
        self.assertEqual(snap['used_starts'], [0, 20])
        self.assertEqual(snap['host_fold'], (4, 18.0, 2.0, 8.0))
        self.assertEqual(snap['spare_fold'], (4, 11.5, 1.5, 4.0))
        self.assertEqual(snap['available_fold'], (3, 340.0, 100.0, 130.0))
        self.assertEqual(snap['used_fold'], (2, 120.0, 50.0, 70.0))
        self.assertEqual(snap['latest'][('cpu.utilization', 'host')], ('1970-01-01T00:02:40Z', 5.0))
        self.assertEqual(snap['latest'][('cpu.utilization', 'cpu:a')], ('1970-01-01T00:02:30Z', 2.5))
        self.assertEqual(snap['latest'][('memory.available', 'host')], ('1970-01-01T00:02:10Z', 130.0))
        self.assertEqual(snap['latest'][('memory.used', 'host')], ('1970-01-01T00:02:00Z', 70.0))

    def assert_boundary(self, snap):
        self.assertEqual(snap['host_starts'], [0, 20, 40, 60, 80])
        self.assertEqual(snap['spare_starts'], [10, 20, 30, 50, 80])
        self.assertEqual(snap['available_starts'], [0, 10, 30, 80])
        self.assertEqual(snap['used_starts'], [0, 20, 80])
        self.assertEqual(snap['host_fold'], (5, 24.0, 2.0, 8.0))
        self.assertEqual(snap['spare_fold'], (5, 18.5, 1.5, 7.0))
        self.assertEqual(snap['available_fold'], (4, 520.0, 100.0, 180.0))
        self.assertEqual(snap['used_fold'], (3, 210.0, 50.0, 90.0))
        self.assertEqual(snap['latest'][('cpu.utilization', 'host')], ('1970-01-01T00:03:00Z', 6.0))
        self.assertEqual(snap['latest'][('cpu.utilization', 'cpu:a')], ('1970-01-01T00:03:00Z', 7.0))
        self.assertEqual(snap['latest'][('memory.available', 'host')], ('1970-01-01T00:03:00Z', 180.0))
        self.assertEqual(snap['latest'][('memory.used', 'host')], ('1970-01-01T00:03:00Z', 90.0))
        self.assertNotEqual(snap['host_fold'][0], 8)
        self.assertEqual(len(snap['host_starts']), len(set(snap['host_starts'])))

    def assert_pages_after_boundary(self, store):
        self.assertEqual(store.cursor('cpu'), BOUNDARY_SLOT)
        self.assertEqual(store.cursor('memory'), BOUNDARY_SLOT)
        cold_bases = {
            int(row['base_start'])
            for row in store.conn.execute('SELECT base_start FROM window_cold')}
        hot_bases = {
            int(row['base_start'])
            for row in store.conn.execute('SELECT base_start FROM window_hot')}
        self.assertIn(0, cold_bases)
        self.assertIn(BOUNDARY_SLOT, hot_bases)
        self.assertIsNone(_page_slot(store.conn, 'cpu.utilization', 'host', 10, 'ord'))
        ord1 = _page_slot(store.conn, 'cpu.utilization', 'cpu:a', 10, 'ord')
        self.assertIsNotNone(ord1)
        self.assertGreaterEqual(int(ord1), 1)
        ords = _packed_ords(store.conn)
        self.assertEqual(len(ords), len(set(ords)))
        from watch_dog.metrics.reader import read_history
        tied = [
            row['target_id']
            for row in read_history(store.config.storage.path, 'cpu.utilization', start=20, end=30)
        ]
        self.assertEqual(tied, ['host', 'cpu:a'])
        hole = read_history(
            store.config.storage.path, 'cpu.utilization', target_id='host', start=10, end=20)
        self.assertEqual(hole, [])

    def continue_write(self, store, path):
        from watch_dog.metrics.sources import Observation
        store.commit_polls((
            ('cpu', CONTINUE_SLOT, 10, 190, (
                Observation('cpu.utilization', 1.25, None, 'host'),
                Observation('cpu.utilization', 9.0, None, 'cpu:a'),
            ), {}),
            ('memory', CONTINUE_SLOT, 10, 190, (
                Observation('memory.available', 190.0, None),
                Observation('memory.used', 95.0, None),
            ), {}),
        ))
        host = _history(path, 'cpu.utilization', 'host', 90, 100)
        spare = _history(path, 'cpu.utilization', 'cpu:a', 90, 100)
        self.assertEqual(len(host), 1)
        self.assertEqual(
            (int(host[0]['bucket_start']), int(host[0]['count']), float(host[0]['sum'])),
            (90, 1, 1.25))
        self.assertEqual(
            (int(spare[0]['bucket_start']), int(spare[0]['count']), float(spare[0]['sum'])),
            (90, 1, 9.0))
        self.assertEqual(store.cursor('cpu'), CONTINUE_SLOT)
        self.assertEqual(_fold(_history(path, 'cpu.utilization', 'host')), (6, 25.25, 1.25, 8.0))
        store.commit_poll(
            'cpu', CONTINUE_SLOT, 10, 300, (Observation('cpu.utilization', 99.0, None, 'host'),))
        self.assertEqual(
            [int(row['count']) for row in _history(path, 'cpu.utilization', 'host', 90, 100)],
            [1])

    def test_hot_block_crash_before_and_after_commit_keeps_ord_and_totals(self):
        normal_cfg, normal_db = self.prepare('normal')
        before_cfg, before_db = self.prepare('before')
        after_cfg, after_db = self.prepare('after')

        seeded = self.public_snapshot(normal_db)
        self.assert_seeded(seeded)
        self.assertEqual(self.public_snapshot(before_db)['host_fold'], seeded['host_fold'])
        self.assertEqual(self.public_snapshot(after_db)['spare_fold'], seeded['spare_fold'])

        normal, normal_marker = self.run_child('normal', normal_cfg)
        self.assertEqual(normal.returncode, 0, normal.stderr)
        before, before_marker = self.run_child('before', before_cfg)
        self.assertEqual(before.returncode, EXIT_BEFORE_COMMIT, before.stderr)
        self.assertTrue(before_marker.is_file(), 'child exited without writing the checkpoint marker')
        after, after_marker = self.run_child('after', after_cfg)
        self.assertEqual(after.returncode, EXIT_AFTER_COMMIT, after.stderr)
        self.assertTrue(after_marker.is_file(), 'child exited without writing the checkpoint marker')

        before_text = before_marker.read_text(encoding='utf-8')
        after_text = after_marker.read_text(encoding='utf-8')
        self.assertIn('before-commit', before_text)
        self.assertIn('commit_traced=0', before_text)
        self.assertIn('cpu_cursor=80', before_text)
        self.assertIn('ord1=', before_text)
        self.assertIn('after-commit', after_text)
        self.assertIn('commit_traced=1', after_text)
        self.assertIn('cpu_cursor=80', after_text)
        self.assertIn('latest=6.0', after_text)

        self.assert_integrity(normal_db)
        self.assert_integrity(before_db)
        self.assert_integrity(after_db)

        normal_snap = self.public_snapshot(normal_db)
        self.assert_boundary(normal_snap)
        before_snap = self.public_snapshot(before_db)
        self.assert_seeded(before_snap)
        self.assertEqual(before_snap['host_fold'], seeded['host_fold'])
        self.assertEqual(before_snap['host_starts'], [0, 20, 40, 60])
        after_snap = self.public_snapshot(after_db)
        self.assert_boundary(after_snap)
        self.assertEqual(after_snap['host_fold'], normal_snap['host_fold'])
        self.assertEqual(after_snap['spare_starts'], normal_snap['spare_starts'])
        self.assertEqual(after_snap['latest'], normal_snap['latest'])

        before_store = self.reopen(before_cfg)
        self.assertEqual(before_store.cursor('cpu'), 60)
        self.assertEqual(before_store.cursor('memory'), 30)
        self.assertEqual(
            before_store.conn.execute('SELECT COUNT(*) FROM window_cold').fetchone()[0], 0)
        self.assertIsNotNone(_page_slot(before_store.conn, 'cpu.utilization', 'cpu:a', 10, 'ord'))
        from watch_dog.metrics.sources import Observation
        before_store.commit_polls((
            ('cpu', BOUNDARY_SLOT, 10, 180, (
                Observation('cpu.utilization', 6.0, None, 'host'),
                Observation('cpu.utilization', 7.0, None, 'cpu:a'),
            ), {}),
            ('memory', BOUNDARY_SLOT, 10, 180, (
                Observation('memory.available', 180.0, None),
                Observation('memory.used', 90.0, None),
            ), {}),
        ))
        self.assert_boundary(self.public_snapshot(before_db))
        self.assert_pages_after_boundary(before_store)
        self.continue_write(before_store, before_db)
        self.assertEqual(before_store.rollup(220) >= 1, True)
        rolled = _history(before_db, 'cpu.utilization', 'host')
        self.assertTrue(any(int(row['bucket_seconds']) == 20 for row in rolled))
        self.assertEqual(_fold(rolled)[0], 6)
        self.assertEqual(_fold(rolled)[1], 25.25)
        before_store.commit_poll(
            'cpu', 0, 10, 400, (Observation('cpu.utilization', 50.0, None, 'host'),))
        self.assertEqual(_fold(_history(before_db, 'cpu.utilization', 'host'))[0], 6)

        after_store = self.reopen(after_cfg)
        self.assert_pages_after_boundary(after_store)
        after_store.commit_polls((
            ('cpu', BOUNDARY_SLOT, 10, 200, (
                Observation('cpu.utilization', 99.0, None, 'host'),
                Observation('cpu.utilization', 99.0, None, 'cpu:a'),
            ), {}),
            ('memory', BOUNDARY_SLOT, 10, 200, (
                Observation('memory.available', 1.0, None),
                Observation('memory.used', 1.0, None),
            ), {}),
        ))
        self.assert_boundary(self.public_snapshot(after_db))
        self.continue_write(after_store, after_db)
        self.assertEqual(_fold(_history(after_db, 'cpu.utilization', 'host'))[0], 6)

        normal_store = self.reopen(normal_cfg)
        self.assert_pages_after_boundary(normal_store)
        self.continue_write(normal_store, normal_db)
        self.assertEqual(
            _fold(_history(normal_db, 'cpu.utilization', 'host')),
            _fold(_history(before_db, 'cpu.utilization', 'host')))
        self.assert_integrity(normal_db)
        self.assert_integrity(before_db)
        self.assert_integrity(after_db)
        self.assertEqual(self.launches, 3)
        self.assertLessEqual(self.launches, 6)

        raw = sqlite3.connect(normal_db)
        try:
            self.assertEqual(raw.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        finally:
            raw.close()


if __name__ == '__main__':
    unittest.main()
