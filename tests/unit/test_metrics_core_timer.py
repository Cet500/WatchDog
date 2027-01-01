"""Timer flush of cores against a later source exception.

Synthetic counters only. An accepted background flush must keep the cores
slot. A rejected flush must not hide the missed observation window.
"""
from pathlib import Path
from unittest.mock import patch
import sqlite3
import tempfile
import threading
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import ExtendedSources
from watch_dog.metrics.runner import poll_fast_groups
from watch_dog.metrics.storage import MetricsStore

WALL0 = 1_000_000
SAMPLES = {0: ((0.0, 10.0),), 10: ((2.0, 20.0),), 20: ((11.0, 30.0),), 30: ((11.25, 40.0),)}
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'cpu', 'memory', 'swap', 'volumes', 'disk', 'swap_activity',
        'network', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cores]\nenabled = true\ninterval_seconds = 10\n'
    '[temperature]\nenabled = true\ninterval_seconds = 10\n' + OFF)


class Log:
    def line(self, _text):
        return None


class FlushGate:
    """Hold the next source until the timer flush of one cores slot finishes."""

    def __init__(self, inner, flushed):
        self._inner = inner
        self.flushed = flushed
        self.armed = False
        self.raised = False

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def read(self, group, config, at):
        if group == 'temperature' and self.armed:
            if not self.flushed.wait(2):
                raise TimeoutError('timer did not flush cores')
            self.raised = True
            raise RuntimeError('temperature source failed')
        return self._inner.read(group, config, at)


class StoreGate:
    def __init__(self, inner, slot, flushed, *, fail_cores=False):
        self._inner = inner
        self._slot = slot
        self.flushed = flushed
        self._fail = fail_cores
        self.config = inner.config
        self.timer_writes = []

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _hit(self, group, slot):
        return group == 'cores' and slot == self._slot

    def commit_polls(self, polls):
        hits = [poll for poll in polls if self._hit(poll[0], poll[1])]
        if hits:
            self.timer_writes.append(threading.current_thread().name)
        try:
            return self._inner.commit_polls(polls)
        finally:
            if hits:
                self.flushed.set()

    def commit_poll(self, group, slot, interval, observed_at, observations, **options):
        hit = self._hit(group, slot)
        if hit:
            self.timer_writes.append(threading.current_thread().name)
        try:
            if hit and self._fail:
                raise sqlite3.Error('synthetic cores write fault')
            return self._inner.commit_poll(
                group, slot, interval, observed_at, observations, **options)
        finally:
            if hit:
                self.flushed.set()


class CoreTimerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.samples = SAMPLES[0]
        for target, kwargs in (
            ('watch_dog.metrics.extended._core_samples', {'side_effect': lambda: self.samples}),
            ('watch_dog.metrics.extended._temperatures',
             {'return_value': {'chip': [{'label': 't', 'current': 40.0}]}}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store, ExtendedSources()

    def poll(self, store, sources, moment, writer=None):
        self.samples = SAMPLES[moment]
        groups = tuple(
            group for group in store.config.groups
            if group.enabled and group.name in ('cores', 'temperature'))
        poll_fast_groups(writer or store, groups, sources, store.config, WALL0 + moment, Log())

    def primed(self, name):
        store, inner = self.open(name)
        self.poll(store, inner, 0)
        self.poll(store, inner, 10)
        return store, inner

    def cores(self, store):
        return [row for row in store.windows() if row['metric'] == 'cpu.core.utilization']

    def gated(self, store, inner, *, fail_cores):
        flushed = threading.Event()
        sources = FlushGate(inner, flushed)
        writer = StoreGate(store, WALL0 + 20, flushed, fail_cores=fail_cores)
        sources.armed = True
        return sources, writer

    def on_timer(self, writer):
        self.assertTrue(writer.timer_writes)
        self.assertTrue(any(name != threading.main_thread().name for name in writer.timer_writes))

    def test_timer_flush_keeps_accepted_cores_after_next_source_error(self):
        store, inner = self.primed('kept')
        sources, writer = self.gated(store, inner, fail_cores=False)
        self.poll(store, sources, 20, writer)
        self.assertTrue(sources.raised)
        self.on_timer(writer)
        self.assertEqual(store.cursor('cores'), WALL0 + 20)
        self.assertEqual(inner._cores._previous, SAMPLES[20])
        self.assertEqual([row['bucket_start'] for row in self.cores(store)], [WALL0 + 10, WALL0 + 20])
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 90.0)
        sources.armed = False
        self.poll(store, inner, 30)
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 2.5)
        self.assertNotAlmostEqual(self.cores(store)[-1]['value_max'], 46.25)

    def test_timer_flush_reject_does_not_steal_the_cores_window(self):
        store, inner = self.primed('lost')
        accepted = inner._cores._previous
        sources, writer = self.gated(store, inner, fail_cores=True)
        with self.assertRaises(sqlite3.Error):
            self.poll(store, sources, 20, writer)
        self.assertTrue(sources.raised)
        self.on_timer(writer)
        self.assertEqual(store.cursor('cores'), WALL0 + 10)
        self.assertEqual(inner._cores._previous, accepted)
        self.assertEqual([row['bucket_start'] for row in self.cores(store)], [WALL0 + 10])
        sources.armed = False
        self.poll(store, inner, 30)
        self.assertEqual(
            [row['bucket_start'] for row in self.cores(store)], [WALL0 + 10, WALL0 + 30])
        self.assertAlmostEqual(self.cores(store)[-1]['value_max'], 46.25)
        self.assertNotAlmostEqual(self.cores(store)[-1]['value_max'], 2.5)

if __name__ == '__main__':
    unittest.main()
