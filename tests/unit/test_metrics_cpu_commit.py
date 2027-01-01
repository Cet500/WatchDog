"""CPU window after combined reject: keep a stored sample, rewind if CPU was not stored."""
from collections import namedtuple
from pathlib import Path
import sqlite3, sys, tempfile, unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.runner import _poll_host
from watch_dog.metrics.sources import PsutilHost
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore

Times = namedtuple('Times', 'user nice system idle iowait irq softirq steal guest guest_nice')
WALL0, GAP = 1_000_000, ((10.0, 2.5), (20.0, 90.0), (30.0, 2.5))
OFF = ''.join(f'[{n}]\nenabled = false\n' for n in (
    'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'smart', 'pressure'))
TOML = ('[storage]\npath = "metrics.sqlite3"\n[cpu]\nenabled = true\ninterval_seconds = 10\n'
        '[memory]\nenabled = true\ninterval_seconds = 10\n' + OFF)

class Fake:
    def __init__(self):
        self.now = 0.0
    def cpu_times(self, percpu=False):
        busy = prev = 0.0
        for until, rate in GAP:
            if self.now <= prev:
                break
            busy += (rate / 100.0) * (min(self.now, until) - prev)
            prev = until
            if self.now <= until:
                break
        return Times(busy, 0.0, 0.0, max(self.now - busy, 0.0), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    def virtual_memory(self):
        return type('M', (), {'total': 1000, 'available': 400})()
    def swap_memory(self):
        return type('S', (), {'total': 50, 'used': 10})()

class Log:
    def line(self, _text):
        return None

class Split:
    def __init__(self, inner, slot, fail_group):
        self._inner, self._slot, self._fail, self.config = inner, slot, fail_group, inner.config
    def __getattr__(self, name):
        return getattr(self._inner, name)
    def commit_polls(self, polls):
        if len(polls) > 1 and any(poll[1] == self._slot for poll in polls):
            raise MetricsStorageError('combined rejected')
        return self._inner.commit_polls(polls)
    def commit_poll(self, group, slot, interval, observed_at, observations, **options):
        if slot == self._slot and group == self._fail:
            raise sqlite3.Error('synthetic write fault')
        return self._inner.commit_poll(group, slot, interval, observed_at, observations, **options)

class CpuCommitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.original = Path(tmp.name), sys.modules.get('psutil')
        self.addCleanup(self._restore)
    def _restore(self):
        if self.original is None:
            sys.modules.pop('psutil', None)
        else:
            sys.modules['psutil'] = self.original
    def open(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        fake = Fake()
        sys.modules['psutil'] = fake
        return store, fake, PsutilHost()
    def poll(self, store, host, fake, moment):
        fake.now = float(moment)
        groups = tuple(g for g in store.config.groups if g.enabled and g.name in ('cpu', 'memory'))
        _poll_host(store, groups, host, WALL0 + moment, Log())
    def cpu(self, store):
        return [row for row in store.windows() if row['metric'] == 'cpu.utilization']
    def primed(self, name):
        store, fake, host = self.open(name)
        self.poll(store, host, fake, 0)
        self.poll(store, host, fake, 10)
        return store, fake, host

    def test_stored_cpu_keeps_window_after_later_sqlite_error(self):
        store, fake, host = self.primed('kept')
        with self.assertRaises(sqlite3.Error):
            self.poll(Split(store, WALL0 + 20, 'memory'), host, fake, 20)
        self.assertEqual(store.cursor('cpu'), WALL0 + 20)
        self.assertEqual(store.cursor('memory'), WALL0 + 10)
        self.assertAlmostEqual(self.cpu(store)[-1]['value_max'], 90.0)
        self.assertEqual(host._cpu_baseline, (9.25, 20.0))
        self.poll(store, host, fake, 30)
        self.assertAlmostEqual(self.cpu(store)[-1]['value_max'], 2.5)
        self.assertNotAlmostEqual(self.cpu(store)[-1]['value_max'], 46.25)

    def test_rejected_cpu_restores_previous_window_after_combined_reject(self):
        store, fake, host = self.primed('rewind')
        with self.assertRaises(sqlite3.Error):
            self.poll(Split(store, WALL0 + 20, 'cpu'), host, fake, 20)
        self.assertEqual(store.cursor('cpu'), WALL0 + 10)
        self.assertEqual(host._cpu_baseline, (0.25, 10.0))
        self.assertEqual([row['bucket_start'] for row in self.cpu(store)], [WALL0 + 10])
        self.poll(store, host, fake, 30)
        self.assertAlmostEqual(self.cpu(store)[-1]['value_max'], 46.25)
        self.assertNotAlmostEqual(self.cpu(store)[-1]['value_max'], 2.5)
