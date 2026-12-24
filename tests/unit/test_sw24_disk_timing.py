"""Disk coverage uses the monotonic gap at the counter read.

Host commit can block before diskstats. Cycle-start wall then ages, and a
nominal 5 s slot must not become the denominator for a longer I/O interval.
The collector stamps time at the disk read, keeps wall and slot on that
sample, and leaves the gap unknown when the read or the clock fails.
"""
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import ExtendedSources
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.runner import _poll_extended, poll_fast_groups, run_metrics
from watch_dog.metrics.sources import HostReading
from watch_dog.metrics.storage import MetricsStore


DELAY = 21.17
START_WALL = 1_000_000.0
STALE_WALL = 1_000_005.0


def _diskstats(name, writes=0, write_sectors=0, write_ms=0, io_ms=0):
    fields = [
        8, 0, name, 0, 0, 0, 0, writes, 0, write_sectors, write_ms,
        0, io_ms, io_ms,
    ]
    return ' '.join(str(item) for item in fields)


def _coverage(store):
    return [
        row for row in store.windows()
        if row['metric'] == 'disk.coverage_seconds' and row['target_id'] == 'disk:sda'
    ]


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


class _Log:
    def line(self, text):
        pass


class _Clock:
    def __init__(self, stop_after=40.0):
        self.mono = 0.0
        self.now = START_WALL
        self.stop_after = stop_after

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        self.mono += seconds
        self.now += seconds
        if self.mono > self.stop_after:
            stop.set()

    def advance(self, seconds, *, wall=True):
        self.mono += seconds
        if wall:
            self.now += seconds


class _Host:
    def read(self):
        return HostReading(cpu_percent=10, cpu_ready=True, memory_total=1, memory_available=1,
                           swap_total=0, swap_used=0)


class _DelayStore:
    """Block one later host commit and age the injected clock."""

    def __init__(self, store, clock, delay):
        self._store = store
        self._clock = clock
        self._delay = delay
        self.cpu_commits = 0
        self.delayed = False

    def __getattr__(self, name):
        return getattr(self._store, name)

    def _delay_host(self, group):
        if group != 'cpu':
            return
        self.cpu_commits += 1
        if self.cpu_commits >= 2 and not self.delayed:
            self.delayed = True
            self._clock.advance(self._delay)

    def commit_poll(self, group, *args, **kwargs):
        self._delay_host(group)
        return self._store.commit_poll(group, *args, **kwargs)

    def commit_polls(self, polls):
        if any(poll[0] == 'cpu' for poll in polls):
            self._delay_host('cpu')
        return self._store.commit_polls(polls)


class DiskTimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.texts = [
            _diskstats('sda'),
            _diskstats('sda', writes=8, write_sectors=16, write_ms=21_170, io_ms=21_170),
            _diskstats('sda', writes=10, write_sectors=20, write_ms=21_370, io_ms=21_370),
        ]
        self.reads = {'n': 0}

    def config(self):
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text(
            '[storage]\npath = "metrics.sqlite3"\n'
            '[cpu]\ninterval_seconds = 5\n'
            '[memory]\nenabled = false\n'
            '[swap]\nenabled = false\n'
            '[volumes]\nenabled = false\n'
            '[disk]\ninterval_seconds = 5\ninclude = ["sda"]\n'
            '[swap_activity]\nenabled = true\ninterval_seconds = 5\n'
            '[network]\nenabled = false\n'
            '[cores]\nenabled = false\n'
            '[temperature]\nenabled = false\n'
            '[smart]\nenabled = false\n'
            '[pressure]\nenabled = false\n',
            encoding='utf-8')
        return load_metrics_config(path)

    def disk_config(self):
        return SimpleNamespace(disk_include=('sda',), network_include=None,
                               network_external=(), network_docker=())

    def read_stats(self):
        index = min(self.reads['n'], len(self.texts) - 1)
        self.reads['n'] += 1
        return self.texts[index]

    def linux_diskstats(self):
        stack = ExitStack()
        stack.enter_context(patch('watch_dog.metrics.extended.sys', SimpleNamespace(platform='linux')))
        stack.enter_context(patch('watch_dog.metrics.extended._read_proc_diskstats', self.read_stats))
        stack.enter_context(patch(
            'watch_dog.metrics.extended.read_disk_identity', lambda _root, _name: None))
        stack.enter_context(patch('watch_dog.metrics.extended._is_loop_disk', lambda _name: False))
        return stack

    def test_bound_clock_ignores_a_stale_caller_stamp(self):
        clock = _Clock()
        sources = ExtendedSources(clock)
        config = self.disk_config()
        with self.linux_diskstats():
            first = sources.read_counters('disk', config, START_WALL)
            clock.advance(DELAY)
            second = sources.read_counters('disk', config, STALE_WALL)
        self.assertEqual(first.sampled_mono, 0.0)
        self.assertEqual(first.sampled_wall, START_WALL)
        values = _by_metric(second.observations)
        self.assertAlmostEqual(values['disk.coverage_seconds'], DELAY)
        self.assertAlmostEqual(second.sampled_mono, DELAY)
        self.assertAlmostEqual(second.sampled_wall, START_WALL + DELAY)
        self.assertNotAlmostEqual(values['disk.coverage_seconds'], STALE_WALL - START_WALL)
        self.assertAlmostEqual(values['disk.utilization'], 1)
        self.assertEqual(self.reads['n'], 2)

    def test_unbound_read_counters_keeps_the_explicit_at_stamp(self):
        sources = ExtendedSources()
        config = self.disk_config()
        with self.linux_diskstats():
            sources.read('disk', config, 1_000)
            poll = sources.read_counters('disk', config, 1_004)
        values = _by_metric(poll.observations)
        self.assertEqual(values['disk.coverage_seconds'], 4)
        self.assertEqual(values['disk.write_operations_per_second'], 2)
        self.assertIsNone(poll.sampled_mono)

    def test_clock_failure_is_unknown_and_does_not_invent_coverage(self):
        clock = _Clock()
        sources = ExtendedSources(clock)
        config = self.disk_config()
        with self.linux_diskstats():
            sources.read_counters('disk', config, START_WALL)
            clock.mono = float('nan')
            with self.assertRaises(OSError):
                sources.read_counters('disk', config, START_WALL + 5)
            clock.mono = 5.0
            clock.now = START_WALL + 5
            resumed = sources.read_counters('disk', config, START_WALL + 5)
            clock.advance(4)
            later = sources.read_counters('disk', config, START_WALL + 9)
        self.assertFalse(any(
            point.metric == 'disk.coverage_seconds' for point in resumed.observations))
        values = _by_metric(later.observations)
        self.assertAlmostEqual(values['disk.coverage_seconds'], 4)

    def test_failed_diskstats_read_leaves_the_gap_unknown(self):
        clock = _Clock()
        sources = ExtendedSources(clock)
        config = self.disk_config()
        calls = {'n': 0}

        def read_stats():
            calls['n'] += 1
            if calls['n'] == 2:
                raise OSError('diskstats unavailable')
            return self.texts[0] if calls['n'] == 1 else self.texts[2]

        with patch('watch_dog.metrics.extended.sys', SimpleNamespace(platform='linux')), \
                patch('watch_dog.metrics.extended._read_proc_diskstats', read_stats), \
                patch('watch_dog.metrics.extended.read_disk_identity', lambda _root, _name: None), \
                patch('watch_dog.metrics.extended._is_loop_disk', lambda _name: False):
            sources.read_counters('disk', config, START_WALL)
            clock.advance(5)
            with self.assertRaises(OSError):
                sources.read_counters('disk', config, START_WALL + 5)
            clock.advance(5)
            resumed = sources.read_counters('disk', config, START_WALL + 10)
            clock.advance(4)
            later = sources.read_counters('disk', config, START_WALL + 14)
        self.assertFalse(any(
            point.metric == 'disk.coverage_seconds' for point in resumed.observations))
        self.assertAlmostEqual(_by_metric(later.observations)['disk.coverage_seconds'], 4)

    def test_windows_psutil_path_uses_the_same_monotonic_stamp(self):
        clock = _Clock()
        sources = ExtendedSources(clock)
        config = self.disk_config()
        samples = [
            SimpleNamespace(read_bytes=0, write_bytes=0, read_time=0, write_time=0,
                            read_count=0, write_count=0, busy_time=0),
            SimpleNamespace(read_bytes=0, write_bytes=4096, read_time=0, write_time=2_000,
                            read_count=0, write_count=8, busy_time=0),
        ]
        index = {'n': 0}

        def counters(*_args, **_kwargs):
            item = samples[min(index['n'], 1)]
            index['n'] += 1
            return {'sda': item}

        import psutil
        with patch('watch_dog.metrics.extended.sys', SimpleNamespace(platform='win32')), \
                patch.object(psutil, 'disk_io_counters', counters):
            sources.read_counters('disk', config, START_WALL)
            clock.advance(DELAY)
            second = sources.read_counters('disk', config, STALE_WALL)
        values = _by_metric(second.observations)
        self.assertAlmostEqual(values['disk.coverage_seconds'], DELAY)
        self.assertNotIn('disk.utilization', values)
        self.assertEqual(index['n'], 2)

    def test_network_rates_still_follow_the_caller_stamp(self):
        clock = _Clock()
        sources = ExtendedSources(clock)
        config = SimpleNamespace(
            disk_include=None, network_include=('eth0',),
            network_external=(), network_docker=())
        samples = [
            {'eth0': SimpleNamespace(bytes_recv=0, bytes_sent=0, errin=0, errout=0)},
            {'eth0': SimpleNamespace(bytes_recv=50, bytes_sent=0, errin=0, errout=0)},
        ]
        index = {'n': 0}

        def counters(*_args, **_kwargs):
            item = samples[min(index['n'], 1)]
            index['n'] += 1
            return item

        import psutil
        with patch.object(psutil, 'net_io_counters', counters), \
                patch('watch_dog.metrics.extended._linux_links', lambda: {}):
            sources.read_counters('network', config, 0)
            clock.advance(DELAY)
            second = sources.read_counters('network', config, 5)
        values = {point.metric: point.value for point in second.observations
                  if point.target_id == 'nic:eth0'}
        self.assertEqual(values['net.rx_bytes_per_second'], 10)
        self.assertIsNone(second.sampled_mono)

    def _run_delayed(self, combine_fast):
        config = self.config()
        store = MetricsStore(config)
        self.addCleanup(store.close)
        clock = _Clock(stop_after=12)
        delayed = _DelayStore(store, clock, DELAY)
        with self.linux_diskstats():
            run_metrics(
                config, threading.Event(), host=_Host(), volumes=self._unused_volumes,
                clock=clock, store=delayed, extended=ExtendedSources(),
                combine_fast=combine_fast, log=_Log(), rollup_pause=lambda: None)
        rows = _coverage(store)
        self.assertGreaterEqual(len(rows), 1)
        delayed_row = max(rows, key=lambda row: row['value_max'])
        self.assertGreater(delayed_row['value_max'], DELAY)
        self.assertGreater(delayed_row['bucket_start'], START_WALL + 5)
        stale = [row for row in rows if abs(row['value_max'] - 5) < 0.2]
        self.assertEqual(stale, [])
        latest = {
            (row['metric'], row['target_id']): row
            for row in read_latest(store.config.storage.path)
        }
        self.assertIsNotNone(latest['disk.coverage_seconds', 'disk:sda']['observed_at'])
        self.assertTrue(delayed.delayed)

    def test_combined_path_records_host_commit_delay_in_coverage(self):
        self._run_delayed(True)

    def test_regular_path_records_host_commit_delay_in_coverage(self):
        self._run_delayed(False)

    def test_stale_cycle_wall_does_not_choose_the_disk_slot(self):
        config = self.config()
        store = MetricsStore(config)
        self.addCleanup(store.close)
        clock = _Clock()
        sources = ExtendedSources(clock)
        log = _Log()
        with self.linux_diskstats():
            _poll_extended(
                store, config.group('disk'), sources, config, START_WALL, log, clock=clock)
            clock.advance(DELAY)
            _poll_extended(
                store, config.group('disk'), sources, config, STALE_WALL, log, clock=clock)
            _poll_extended(
                store, config.group('disk'), sources, config, STALE_WALL, log, clock=clock)
        rows = _coverage(store)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]['value_max'], DELAY)
        self.assertEqual(rows[0]['bucket_start'], 1_000_020)
        self.assertEqual(store.cursor('disk'), 1_000_020)

    def test_hung_diskstats_read_binds_the_slot_after_the_boundary(self):
        config = self.config()
        store = MetricsStore(config)
        self.addCleanup(store.close)
        clock = _Clock()
        sources = ExtendedSources(clock)
        log = _Log()
        hang = {'armed': False}

        def read_stats():
            if hang['armed']:
                hang['armed'] = False
                clock.advance(DELAY)
            return self.read_stats()

        with patch('watch_dog.metrics.extended.sys', SimpleNamespace(platform='linux')), \
                patch('watch_dog.metrics.extended._read_proc_diskstats', read_stats), \
                patch('watch_dog.metrics.extended.read_disk_identity', lambda _root, _name: None), \
                patch('watch_dog.metrics.extended._is_loop_disk', lambda _name: False):
            _poll_extended(
                store, config.group('disk'), sources, config, START_WALL, log, clock=clock)
            clock.advance(5)
            hang['armed'] = True
            started = clock.wall()
            _poll_extended(
                store, config.group('disk'), sources, config, started, log, clock=clock)
            _poll_extended(
                store, config.group('disk'), sources, config, clock.wall(), log, clock=clock)
        rows = _coverage(store)
        self.assertEqual(started, START_WALL + 5)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]['value_max'], 5 + DELAY)
        self.assertEqual(rows[0]['bucket_start'], 1_000_025)
        self.assertEqual(store.cursor('disk'), 1_000_025)
        latest = {
            (row['metric'], row['target_id']): row
            for row in read_latest(store.config.storage.path)
        }
        self.assertIsNotNone(latest['disk.coverage_seconds', 'disk:sda']['observed_at'])

    def test_wall_rollback_keeps_the_published_rate_baseline(self):
        config = self.config()
        store = MetricsStore(config)
        self.addCleanup(store.close)
        clock = _Clock()
        sources = ExtendedSources(clock)
        log = _Log()
        with self.linux_diskstats():
            _poll_extended(
                store, config.group('disk'), sources, config, START_WALL, log, clock=clock)
            clock.advance(5)
            _poll_extended(
                store, config.group('disk'), sources, config, clock.wall(), log, clock=clock)
            clock.advance(2)
            clock.now = START_WALL + 2
            _poll_extended(
                store, config.group('disk'), sources, config, clock.wall(), log, clock=clock)
            clock.mono = 10
            clock.now = START_WALL + 10
            _poll_extended(
                store, config.group('disk'), sources, config, clock.wall(), log, clock=clock)
        rows = _coverage(store)
        self.assertEqual([row['bucket_start'] for row in rows], [1_000_005, 1_000_010])
        self.assertAlmostEqual(rows[0]['value_max'], 5)
        self.assertAlmostEqual(rows[1]['value_max'], 5)
        self.assertEqual(store.cursor('disk'), 1_000_010)

    def test_monotonic_regression_does_not_invent_disk_rates(self):
        clock = _Clock()
        sources = ExtendedSources(clock)
        config = self.disk_config()
        self.texts.append(
            _diskstats('sda', writes=12, write_sectors=24, write_ms=21_570, io_ms=21_570))
        with self.linux_diskstats():
            sources.read_counters('disk', config, START_WALL)
            clock.advance(5)
            second = sources.read_counters('disk', config, START_WALL + 5)
            clock.mono = 3.0
            clock.now = START_WALL + 10
            rolled = sources.read_counters('disk', config, START_WALL + 10)
            clock.mono = 8.0
            clock.now = START_WALL + 15
            later = sources.read_counters('disk', config, START_WALL + 15)
        self.assertAlmostEqual(_by_metric(second.observations)['disk.coverage_seconds'], 5)
        self.assertFalse(any(
            point.metric in (
                'disk.coverage_seconds',
                'disk.write_bytes_per_second',
                'disk.write_operations_per_second',
            )
            for point in rolled.observations))
        values = _by_metric(later.observations)
        self.assertAlmostEqual(values['disk.coverage_seconds'], 5)
        self.assertAlmostEqual(values['disk.write_operations_per_second'], 0.4)

    def test_poll_fast_groups_accepts_clock_without_changing_the_old_signature(self):
        config = self.config()
        store = MetricsStore(config)
        self.addCleanup(store.close)
        clock = _Clock()
        sources = ExtendedSources()
        groups = (config.group('disk'),)
        with self.linux_diskstats():
            poll_fast_groups(store, groups, sources, config, START_WALL, _Log())
            clock.advance(5)
            poll_fast_groups(
                store, groups, sources, config, START_WALL + 5, _Log(), clock=clock)
        rows = _coverage(store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['value_max'], 5)

    @staticmethod
    def _unused_volumes(_include):
        raise AssertionError('volumes are disabled')


if __name__ == '__main__':
    unittest.main()
