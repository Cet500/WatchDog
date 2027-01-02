"""Additive latest.observed_at_us: write, read, upgrade, rollback, old writer."""
from collections import namedtuple
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest, read_latest_details, read_latest_precise
from watch_dog.metrics.runner import _poll_host
from watch_dog.metrics.sources import Observation, PsutilHost
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore, unix_microseconds

WALL = 1_700_000_000
WALL_US = WALL * 1_000_000 + 123_456
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores',
        'temperature', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cpu]\nenabled = true\ninterval_seconds = 10\n'
    '[memory]\nenabled = true\ninterval_seconds = 10\n' + OFF
)
CPU_ONLY = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cpu]\nenabled = true\ninterval_seconds = 10\n'
    '[memory]\nenabled = false\n' + OFF
)
Times = namedtuple('Times', 'user nice system idle iowait irq softirq steal guest guest_nice')
OLD_UPSERT = '''
INSERT INTO latest(metric, target_id, observed_at, value, reason, display_path, details)
VALUES(?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(metric, target_id) DO UPDATE SET
  observed_at=excluded.observed_at, value=excluded.value,
  reason=excluded.reason, display_path=excluded.display_path, details=excluded.details
'''
V1_LATEST = (
    'metric', 'target_id', 'display_path', 'observed_at', 'value', 'unit', 'reason', 'state')


def precise_observed_at(stamp, micros):
    if stamp is None or micros is None:
        return stamp
    return f'{stamp[:-1]}.{micros % 1_000_000:06d}Z'


class FakeCpu:
    def __init__(self):
        self.now = 0.0
        self.cpu_calls = 0

    def cpu_times(self, percpu=False):
        self.cpu_calls += 1
        busy = min(self.now, 40.0) * 0.25
        return Times(busy, 0.0, 0.0, max(self.now - busy, 0.0), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def virtual_memory(self):
        return type('M', (), {'total': 1000, 'available': 400})()

    def swap_memory(self):
        return type('S', (), {'total': 50, 'used': 10})()


class Log:
    def line(self, _text):
        return None


class TimestampUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.original_psutil = sys.modules.get('psutil')
        self.addCleanup(self._restore_psutil)

    def _restore_psutil(self):
        if self.original_psutil is None:
            sys.modules.pop('psutil', None)
        else:
            sys.modules['psutil'] = self.original_psutil

    def config(self, name, text=TOML):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, name, layout='classic', text=TOML):
        store = MetricsStore(self.config(name, text), layout=layout)
        self.addCleanup(store.close)
        return store

    def latest_row(self, store, metric='cpu.utilization', target='host'):
        return store.conn.execute(
            'SELECT observed_at, observed_at_us, value FROM latest WHERE metric=? AND target_id=?',
            (metric, target)).fetchone()

    def write_cpu(self, store, slot, value, observed_at=None, observed_at_us=None):
        stamp = slot if observed_at is None else observed_at
        store.commit_poll(
            'cpu', slot, 10, stamp, (Observation('cpu.utilization', value, None),),
            observed_at_us=observed_at_us)

    def columns(self, conn, name):
        return tuple(row['name'] for row in conn.execute(f'PRAGMA table_info({name})'))

    def test_unix_microseconds_keeps_fraction_inside_truncated_second(self):
        self.assertEqual(unix_microseconds(WALL + 0.123456), WALL_US)
        self.assertEqual(unix_microseconds(WALL), WALL * 1_000_000)
        self.assertIsNone(unix_microseconds(None))
        self.assertIsNone(unix_microseconds(float('nan')))

    def test_classic_and_compact_store_fraction_without_changing_seconds_or_slots(self):
        for layout in ('classic', 'compact'):
            with self.subTest(layout=layout):
                store = self.open(f'new-{layout}', layout=layout)
                self.write_cpu(store, WALL, 12.5, observed_at=WALL, observed_at_us=WALL_US)
                row = self.latest_row(store)
                self.assertEqual(row['observed_at'], WALL)
                self.assertEqual(row['observed_at_us'], WALL_US)
                window = store.windows()[0]
                self.assertEqual(window['bucket_start'], WALL)
                self.assertEqual(window['bucket_seconds'], 10)
                v1 = [item for item in read_latest(store.config.storage.path)
                      if item['metric'] == 'cpu.utilization'][0]
                self.assertEqual(tuple(v1), V1_LATEST)
                self.assertEqual(v1['observed_at'], '2023-11-14T22:13:20Z')
                us = [item for item in read_latest_precise(store.config.storage.path)
                      if item['metric'] == 'cpu.utilization'][0]
                self.assertEqual(us['value'], 12.5)
                self.assertEqual(us['observed_at'], '2023-11-14T22:13:20.123456Z')
                self.assertEqual(us['observed_at'], precise_observed_at(v1['observed_at'], WALL_US))
                self.assertEqual(us['observed_at_us'], WALL_US)
                self.assertEqual(us['state'], 'ok')
                self.assertNotIn('observed_at_us', self.columns(store.conn, 'metrics_latest_v1'))
                self.assertNotIn(
                    'observed_at_us', self.columns(store.conn, 'metrics_latest_details_v1'))

    def test_integer_write_leaves_precision_unknown(self):
        store = self.open('integer')
        self.write_cpu(store, WALL, 4.5)
        row = self.latest_row(store)
        self.assertEqual(row['observed_at'], WALL)
        self.assertIsNone(row['observed_at_us'])
        us = [item for item in read_latest_precise(store.config.storage.path)
              if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(us['value'], 4.5)
        self.assertEqual(us['observed_at'], '2023-11-14T22:13:20Z')
        self.assertIsNone(us['observed_at_us'])

    def test_upgrade_old_database_then_reopen_classic_and_compact(self):
        for layout in ('classic', 'compact'):
            with self.subTest(layout=layout):
                cfg = self.config(f'old-{layout}')
                store = MetricsStore(cfg, layout=layout)
                self.write_cpu(store, WALL, 7.0)
                path = cfg.storage.path
                store.close()
                conn = sqlite3.connect(path)
                conn.row_factory = sqlite3.Row
                conn.execute('DROP VIEW IF EXISTS metrics_latest_precise_v1')
                conn.execute('DROP TRIGGER IF EXISTS latest_observed_at_us_guard')
                conn.execute('ALTER TABLE latest DROP COLUMN observed_at_us')
                before = dict(conn.execute(
                    'SELECT metric, target_id, observed_at, value FROM latest '
                    'WHERE metric=?', ('cpu.utilization',)).fetchone())
                conn.commit()
                conn.close()
                old = [item for item in read_latest_precise(path)
                       if item['metric'] == 'cpu.utilization'][0]
                self.assertEqual(old['value'], 7.0)
                self.assertIsNone(old['observed_at_us'])
                upgraded = MetricsStore(cfg, layout=layout)
                self.addCleanup(upgraded.close)
                self.assertIn('observed_at_us', self.columns(upgraded.conn, 'latest'))
                row = self.latest_row(upgraded)
                self.assertEqual(row['observed_at'], before['observed_at'])
                self.assertEqual(row['value'], before['value'])
                self.assertIsNone(row['observed_at_us'])
                v1 = [item for item in read_latest(path) if item['metric'] == 'cpu.utilization'][0]
                self.assertEqual(tuple(v1), V1_LATEST)
                self.write_cpu(
                    upgraded, WALL + 10, 8.0, observed_at=WALL + 10,
                    observed_at_us=(WALL + 10) * 1_000_000 + 7)
                upgraded.close()
                again = MetricsStore(cfg, layout=layout)
                self.addCleanup(again.close)
                row = self.latest_row(again)
                self.assertEqual(row['observed_at'], WALL + 10)
                self.assertEqual(row['observed_at_us'], (WALL + 10) * 1_000_000 + 7)
                details = [item for item in read_latest_details(path)
                           if item['metric'] == 'cpu.utilization'][0]
                self.assertNotIn('observed_at_us', details)

    def test_old_writer_clears_fraction_including_same_second(self):
        store = self.open('rollback-writer')
        path = store.config.storage.path
        self.write_cpu(store, WALL, 11.0, observed_at=WALL, observed_at_us=WALL_US)
        store.close()
        conn = sqlite3.connect(path)
        conn.execute(OLD_UPSERT, ('cpu.utilization', 'host', WALL, 15.0, None, 'host', None))
        same = conn.execute(
            'SELECT observed_at, observed_at_us, value FROM latest WHERE metric=?',
            ('cpu.utilization',)).fetchone()
        conn.execute(OLD_UPSERT, ('cpu.utilization', 'host', WALL + 10, 16.0, None, 'host', None))
        later = conn.execute(
            'SELECT observed_at, observed_at_us, value FROM latest WHERE metric=?',
            ('cpu.utilization',)).fetchone()
        conn.commit()
        conn.close()
        self.assertEqual(same[0], WALL)
        self.assertEqual(same[2], 15.0)
        self.assertIsNone(same[1])
        self.assertEqual(later[0], WALL + 10)
        self.assertEqual(later[2], 16.0)
        self.assertIsNone(later[1])
        us = [item for item in read_latest_precise(path) if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(us['value'], 16.0)
        self.assertIsNone(us['observed_at_us'])
        v1 = [item for item in read_latest(path) if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(tuple(v1), V1_LATEST)

    def test_new_writer_same_microsecond_keeps_fraction_when_value_changes(self):
        store = self.open('same-us')
        self.write_cpu(store, WALL, 1.0, observed_at=WALL, observed_at_us=WALL_US)
        self.write_cpu(store, WALL + 10, 2.0, observed_at=WALL, observed_at_us=WALL_US)
        row = self.latest_row(store)
        self.assertEqual(row['value'], 2.0)
        self.assertEqual(row['observed_at_us'], WALL_US)

    def test_failed_write_rolls_back_fraction(self):
        store = self.open('fail-write', text=CPU_ONLY)
        self.write_cpu(store, WALL, 3.0, observed_at=WALL, observed_at_us=WALL_US)
        with self.assertRaises(MetricsStorageError):
            store.commit_poll(
                'cpu', WALL + 10, 10, WALL + 10,
                (Observation('cpu.utilization', 9.0, None),
                 Observation('memory.used', 1.0, None)),
                observed_at_us=WALL_US + 10_000_000)
        row = self.latest_row(store)
        self.assertEqual(row['observed_at'], WALL)
        self.assertEqual(row['observed_at_us'], WALL_US)
        self.assertEqual(row['value'], 3.0)
        self.assertEqual(store.cursor('cpu'), WALL)

    def test_cpu_first_sample_is_baseline_then_fraction_follows_wall(self):
        store = self.open('cpu-base')
        fake = FakeCpu()
        sys.modules['psutil'] = fake
        host = PsutilHost()
        groups = tuple(group for group in store.config.groups if group.enabled)
        fake.now = 0.25
        _poll_host(store, groups, host, WALL + 0.25, Log())
        self.assertIsNone(self.latest_row(store))
        self.assertEqual(fake.cpu_calls, 1)
        fake.now = 10.5
        _poll_host(store, groups, host, WALL + 10.5, Log())
        row = self.latest_row(store)
        self.assertEqual(row['observed_at'], WALL + 10)
        self.assertEqual(row['observed_at_us'], unix_microseconds(WALL + 10.5))
        self.assertEqual(fake.cpu_calls, 2)
        memory = self.latest_row(store, 'memory.used')
        self.assertEqual(memory['observed_at'], WALL + 10)
        self.assertEqual(memory['observed_at_us'], unix_microseconds(WALL + 10.5))

    def test_inconsistent_fraction_reads_as_unknown(self):
        store = self.open('mismatch')
        path = store.config.storage.path
        self.write_cpu(store, WALL, 5.0, observed_at=WALL, observed_at_us=WALL_US)
        store.close()
        conn = sqlite3.connect(path)
        conn.execute(
            'UPDATE latest SET observed_at_us=? WHERE metric=?',
            ((WALL + 5) * 1_000_000, 'cpu.utilization'))
        conn.commit()
        conn.close()
        us = [item for item in read_latest_precise(path) if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(us['value'], 5.0)
        self.assertEqual(us['observed_at'], '2023-11-14T22:13:20Z')
        self.assertIsNone(us['observed_at_us'])
        v1 = [item for item in read_latest(path) if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(v1['observed_at'], '2023-11-14T22:13:20Z')
