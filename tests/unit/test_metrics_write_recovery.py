"""Background write errors recover on the next deadline; CPU keeps collecting.
Synthetic sqlite3.Error only. These checks do not raise SQLITE_FULL.
"""
from pathlib import Path
import sqlite3, tempfile, threading, unittest
from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.runner import run_metrics
from watch_dog.metrics.sources import HostReading, Observation, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStore
_START, _LEAK = 1_800_000_000, 'disk I/O error SQLITE_IOERR token=do-not-log'
_OFF = ('memory', 'swap', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')
class _Log:
    def __init__(self):
        self.lines = []
    def line(self, message):
        self.lines.append(message)

class _Clock:
    def __init__(self, stop):
        self.stop, self.now, self.mono, self.sleeps = stop, float(_START), 0.0, 0
    def wall(self):
        return self.now
    def monotonic(self):
        return self.mono
    def sleep(self, seconds, stop):
        self.sleeps += 1
        threading.Event().wait(0.1)
        self.now += 10; self.mono += 10
        if self.sleeps >= 4:
            stop.set(); self.stop.set()

class _Host:
    def __init__(self):
        self.reads = 0
    def read(self):
        self.reads += 1
        return HostReading(12.5, True, None, 1000, 400, None, 100, 10, None)

class _Idle:
    def bind_clock(self, clock):
        return None
    def read(self, group, config, at):
        return ()
    def read_smart(self):
        poll = type('SmartPoll', (), {})()
        poll.observations = (Observation('smart.passed', 1.0, None, 'host', 'smartctl'),)
        poll.targets = frozenset({'host'})
        return poll

class _FaultStore:
    def __init__(self, store, times=None):
        self._store, self.times, self.calls = store, times, []
    def __getattr__(self, name):
        return getattr(self._store, name)
    def commit_poll(self, group, *args, **kwargs):
        if group in ('volumes', 'smart'):
            self.calls.append(group)
            if self.times is None or self.calls.count(group) <= self.times:
                raise sqlite3.OperationalError(_LEAK)
        return self._store.commit_poll(group, *args, **kwargs)

def _census(_include=None):
    return VolumeCensus(True, None, (VolumeInfo('vol-a', 'vol-a', ('/mnt/a',), 4096, None, True),))

def _latest(path, metric, target_id='host'):
    rows = [row for row in read_latest(path) if row['metric'] == metric and row['target_id'] == target_id]
    return None if not rows else rows[0]['value']

class JobWriteErrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.thread_errors, previous = [], threading.excepthook
        threading.excepthook = lambda args: self.thread_errors.append(args.exc_value)
        self.addCleanup(lambda: setattr(threading, 'excepthook', previous))

    def open_store(self, name):
        body = ('[storage]\npath = "%s"\nretention_seconds = 100000\n[[storage.stages]]\n'
                'start_age_seconds = 0\nbucket_seconds = 10\n[cpu]\ninterval_seconds = 10\n'
                '[volumes]\nenabled = true\ninterval_seconds = 10\n[smart]\nenabled = true\n'
                'interval_seconds = 10\n' % name) + ''.join('[%s]\nenabled = false\n' % g for g in _OFF)
        path = Path(self.tmp.name) / (name + '.toml')
        path.write_text(body, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store

    def run_collector(self, store, log):
        stop, host = threading.Event(), _Host()
        run_metrics(store.config, stop, host=host, volumes=_census, clock=_Clock(stop),
                    store=store, log=log, extended=_Idle(), combine_fast=True, rollup_pause=lambda: None)
        return host

    def assert_alive(self, store, host, log):
        text = '\n'.join(log.lines)
        self.assertEqual(self.thread_errors, [])
        self.assertGreaterEqual(host.reads, 2)
        self.assertGreaterEqual(store.cursor('cpu'), _START)
        self.assertEqual(_latest(store.config.storage.path, 'cpu.utilization'), 12.5)
        for leak in (_LEAK, 'disk I/O error', 'SQLITE_IOERR', 'OperationalError'):
            self.assertNotIn(leak, text)

    def test_temporary_background_error_recovers_on_next_deadline(self):
        store, log = self.open_store('recover'), _Log()
        wrapped = _FaultStore(store, times=1)
        host = self.run_collector(wrapped, log)
        self.assert_alive(store, host, log)
        self.assertGreaterEqual(min(wrapped.calls.count('volumes'), wrapped.calls.count('smart')), 2)
        self.assertLessEqual(len(wrapped.calls), 10)
        self.assertGreaterEqual(min(store.cursor('volumes'), store.cursor('smart')), _START + 10)
        self.assertEqual((_latest(store.config.storage.path, 'volume.available', 'vol-a'),
                          _latest(store.config.storage.path, 'smart.passed')), (1.0, 1.0))
        self.assertEqual((log.lines.count('watch-dog-metrics: volume sample was not stored'),
                          log.lines.count('watch-dog-metrics: smart sample was not stored')), (1, 1))

    def test_persistent_background_error_does_not_busy_loop(self):
        store, log = self.open_store('persist'), _Log()
        wrapped = _FaultStore(store)
        self.assert_alive(store, self.run_collector(wrapped, log), log)
        for group, message in (('volumes', 'volume'), ('smart', 'smart')):
            self.assertTrue(1 <= wrapped.calls.count(group) <= 6)
            self.assertIsNone(store.cursor(group))
            self.assertEqual(log.lines.count('watch-dog-metrics: %s sample was not stored' % message),
                             wrapped.calls.count(group))
