"""Metrics snapshot freshness, public-view rollback, invalid CPU times and swap errors."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3, sys, tempfile, unittest
from unittest.mock import patch
from watch_dog.metrics import reader
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import present_latest, read_latest, read_latest_snapshot
from watch_dog.metrics.sources import Observation, PsutilHost, host_observations
from watch_dog.metrics.storage import MetricsStore

BASE, UTC = 1_800_000_000, timezone.utc
NOW = datetime.fromtimestamp(BASE + 5, UTC)
OFF = ''.join(f'[{n}]\nenabled = false\n' for n in (
    'memory', 'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'smart', 'pressure'))

class Guard:
    def __init__(self, conn):
        self._conn, self.did_rollback, self.closed = conn, False, False
    def execute(self, sql, args=()):
        if 'FROM metrics_series_v1' in str(sql):
            raise sqlite3.OperationalError('public view failed')
        if sql == 'ROLLBACK':
            self.did_rollback = True; raise sqlite3.Error('rollback failed')
        return self._conn.execute(sql, args)
    def close(self):
        self.closed = True; self._conn.close()
    def __getattr__(self, name):
        return getattr(self._conn, name)
    def __setattr__(self, name, value):
        if name in ('_conn', 'did_rollback', 'closed'): object.__setattr__(self, name, value)
        else: setattr(self._conn, name, value)

def times(user, idle):
    return type('T', (), {'_asdict': lambda self: {
        'user': user, 'nice': 0.0, 'system': 0.0, 'idle': idle, 'iowait': 0.0,
        'irq': 0.0, 'softirq': 0.0, 'steal': 0.0, 'guest': 0.0, 'guest_nice': 0.0}})()

class Fake:
    def __init__(self, samples):
        self.samples, self.swap_fail = list(samples), False
    def cpu_times(self, percpu=False):
        return self.samples.pop(0)
    def swap_memory(self):
        if self.swap_fail: raise OSError('swap')
        return type('S', (), {'total': 10, 'used': 3})()

class CpuFaultTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root = Path(tmp.name); self.db = root / 'metrics.sqlite3'
        toml = root / 'watch-dog-metrics.toml'
        toml.write_text('[storage]\npath = "metrics.sqlite3"\n[cpu]\nenabled = true\n'
                        'interval_seconds = 5\n' + OFF, encoding='utf-8')
        store = MetricsStore(load_metrics_config(toml)); self.addCleanup(store.close)
        store.commit_poll('cpu', BASE, 5, BASE, (Observation('cpu.utilization', 12.5, None),))
        store.close(); self.stamp = read_latest(self.db)[0]['observed_at']
    def row(self, **extra):
        item = {'metric': 'cpu.utilization', 'target_id': 'host', 'observed_at': self.stamp,
                'value': 12.5, 'reason': None, 'state': 'ok'}
        item.update(extra); return item

    def test_missing_damaged_naive_and_unknown_period(self):
        missing = present_latest(self.row(observed_at=None), 5, NOW)
        self.assertEqual((missing['observation_state'], missing['age_seconds']), ('missing', None))
        self.assertEqual(present_latest(self.row(observed_at=''), 5, NOW)['observation_state'], 'missing')
        for stamp, now in (('bad', NOW), ('2027-01-15T08:00:00', NOW),
                           (self.stamp, datetime(2027, 1, 15, 8, 0)), (123, NOW)):
            bad = present_latest(self.row(observed_at=stamp), 5, now)
            self.assertEqual((bad['observation_state'], bad['age_seconds']), ('clock_invalid', None))
        unknown = present_latest(self.row(), None, NOW)
        self.assertEqual(unknown['observation_state'], 'stale')
        self.assertIsNone(unknown['interval_seconds']); self.assertIsNone(unknown['freshness_limit_seconds'])
        self.assertEqual(present_latest(self.row(), 0, NOW)['observation_state'], 'stale')

    def test_snapshot_null_stamp_zero_period_view_fail_and_close(self):
        self.assertEqual(read_latest_snapshot(self.db, NOW)[0]['observation_state'], 'fresh')
        conn = sqlite3.connect(self.db); conn.execute('UPDATE latest SET observed_at=NULL'); conn.commit(); conn.close()
        self.assertEqual(read_latest_snapshot(self.db, NOW)[0]['observation_state'], 'missing')
        conn = sqlite3.connect(self.db); conn.execute('UPDATE latest SET observed_at=?', (BASE,))
        conn.execute('UPDATE series SET interval_seconds=0'); conn.commit(); conn.close()
        skipped = read_latest_snapshot(self.db, NOW)[0]
        self.assertEqual((skipped['observation_state'], skipped['freshness_limit_seconds']), ('stale', None))
        opened, real_open = [], reader._open
        def wrapped(path):
            guard = Guard(real_open(path)); opened.append(guard); return guard
        with patch.object(reader, '_open', wrapped):
            with self.assertRaises(sqlite3.OperationalError):
                read_latest_snapshot(self.db, NOW)
        self.assertTrue(opened[0].did_rollback); self.assertTrue(opened[0].closed)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0]._conn.execute('SELECT 1')
        conn = sqlite3.connect(self.db); conn.execute('DROP VIEW metrics_series_v1'); conn.commit(); conn.close()
        with self.assertRaises(sqlite3.Error):
            read_latest_snapshot(self.db, NOW)
        check = sqlite3.connect(self.db); self.assertEqual(check.execute('SELECT 1 FROM metadata').fetchone()[0], 1); check.close()

    def test_cpu_invalid_times_keep_window_and_swap_error(self):
        fake = Fake([times(0.0, 100.0), times(float('nan'), 50.0), times(-5.0, 100.0),
                     times(15.0, 185.0), times(20.0, 80.0), times(10.0, 90.0)])
        original = sys.modules.get('psutil'); sys.modules['psutil'] = fake
        try:
            host = PsutilHost()
            self.assertFalse(host.read_due(('cpu', 'swap')).cpu_ready)
            bad = host.read_due(('cpu',))
            self.assertEqual((bad.cpu_percent, bad.cpu_ready, bad.cpu_error), (None, False, 'source_error'))
            self.assertEqual(host.read_due(('cpu',)).cpu_error, 'source_error')
            good = host.read_due(('cpu',))
            self.assertTrue(good.cpu_ready); self.assertAlmostEqual(good.cpu_percent, 15.0)
            host.read_due(('cpu',))
            rewound = host.read_due(('cpu',))
            self.assertEqual((rewound.cpu_percent, rewound.cpu_ready, rewound.cpu_error), (None, True, None))
            fake.swap_fail = True
            swap = host.read_due(('swap',))
            self.assertEqual(swap.swap_error, 'source_error')
            point = {item.metric: item for item in host_observations(swap)}['swap.used']
            self.assertEqual((point.value, point.reason), (None, 'source_error'))
        finally:
            if original is None: sys.modules.pop('psutil', None)
            else: sys.modules['psutil'] = original
