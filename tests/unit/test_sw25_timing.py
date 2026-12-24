"""Host-commit delay before diskstats belongs to the interval that ends at the read.

The collector samples the cycle clock, then commits CPU/memory, then reads
disk counters. A pause in that host commit is part of the gap until the delayed
diskstats snapshot. Coverage, byte rates and IOPS divide by that actual gap.
Average await stays write-time per completed write and is not clipped by the
nominal 5 s period. The following poll must not inherit the pause.
"""
import tempfile
import threading
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import CounterPoll
from watch_dog.metrics.rates import RateBook, disk_observations
from watch_dog.metrics.reader import read_history, read_latest
from watch_dog.metrics.runner import run_metrics
from watch_dog.metrics.sources import HostReading
from watch_dog.metrics.storage import MetricsStore


START = 1_800_000_000
POLL_SECONDS = 5
HOST_COMMIT_PAUSE = 38.37
WRITE_BYTES = 4096
WRITE_COUNT = 1
WRITE_AWAIT = 12.125
IO_TIME_SECONDS = 21.17
FOLLOW_WRITE_BYTES = 8192
FOLLOW_WRITE_COUNT = 2
FOLLOW_WRITE_MS = 20
FOLLOW_IO_MS = 10

CONFIG = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 120
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 5
[cpu]
interval_seconds = 5
[memory]
interval_seconds = 5
[swap]
enabled = false
[volumes]
enabled = false
[disk]
interval_seconds = 5
include = ["sda"]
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
[pressure]
enabled = false
'''


class _Log:
    def line(self, text):
        return None


class _Clock:
    """Fake clock. Sleep advances time; nothing waits on the wall."""

    def __init__(self, stop_after, start_wall=START):
        self.mono = 0.0
        self.now = float(start_wall)
        self.stop_after = stop_after

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        self.advance(seconds)
        if self.mono > self.stop_after:
            stop.set()

    def advance(self, seconds):
        self.mono += seconds
        self.now += seconds


class _Host:
    def read(self):
        return HostReading(
            cpu_percent=11.0, cpu_ready=True,
            memory_total=8_000_000_000, memory_available=4_000_000_000,
            swap_total=1_000_000_000, swap_used=0)


class _DiskSource:
    """Linux-like disk poll: pair counters with the timestamp the runner supplies."""

    def __init__(self, clock):
        self.clock = clock
        self.book = RateBook()
        self.read_at = []
        self.reads = 0

    def read_counters(self, group, config, at):
        if group != 'disk':
            raise AssertionError(group)
        self.reads += 1
        self.read_at.append(self.clock.wall())
        counters = self._counters()
        points = disk_observations(self.book, [('sda', counters, 'naa.sda')], at)
        return CounterPoll(points, {'sda': True}, (('sda', 'naa.sda', '0:0:0:0', None),))

    def read(self, group, config, at):
        raise AssertionError(group)

    def _counters(self):
        writes = 0
        write_bytes = 0
        write_ms = 0
        io_ms = 0
        if self.reads >= 2:
            writes = WRITE_COUNT
            write_bytes = WRITE_BYTES
            write_ms = int(round(WRITE_AWAIT * 1000))
            io_ms = int(round(IO_TIME_SECONDS * 1000))
        if self.reads >= 4:
            writes += FOLLOW_WRITE_COUNT
            write_bytes += FOLLOW_WRITE_BYTES
            write_ms += FOLLOW_WRITE_MS
            io_ms += FOLLOW_IO_MS
        return {
            'read_bytes': 0,
            'write_bytes': write_bytes,
            'read_time': 0,
            'write_time': write_ms,
            'read_count': 0,
            'write_count': writes,
            'in_flight': 0,
            'io_time': io_ms,
            'weighted_time': io_ms,
        }


def _history(path, metric):
    return [
        row for row in read_history(path, metric, 'disk:sda')
        if row['bucket_seconds'] == POLL_SECONDS
    ]


def _values(path, metric):
    return [row['average'] for row in _history(path, metric)]


class Sw25TimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open_store(self, name):
        path = self.root / name
        path.write_text(CONFIG, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store

    def run_collector(self, store, clock, source, *, pause_host_commit):
        host_commits = {'n': 0}
        original_one = store.commit_poll
        original_many = store.commit_polls

        def maybe_pause(groups):
            if not pause_host_commit:
                return
            if not any(name in ('cpu', 'memory', 'swap') for name in groups):
                return
            host_commits['n'] += 1
            if host_commits['n'] == 2:
                clock.advance(HOST_COMMIT_PAUSE)

        def commit_poll(group, *args, **kwargs):
            maybe_pause((group,))
            return original_one(group, *args, **kwargs)

        def commit_polls(polls):
            maybe_pause(tuple(poll[0] for poll in polls))
            return original_many(polls)

        store.commit_poll = commit_poll
        store.commit_polls = commit_polls
        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=lambda include: None,
            clock=clock, store=store, log=_Log(), extended=source, combine_fast=True,
            rollup_pause=lambda: None)

    def test_undelayed_cycle_keeps_nominal_coverage_speed_and_await(self):
        store = self.open_store('steady.toml')
        clock = _Clock(stop_after=12)
        source = _DiskSource(clock)
        self.run_collector(store, clock, source, pause_host_commit=False)
        path = store.config.storage.path
        gaps = [later - earlier for earlier, later in zip(source.read_at, source.read_at[1:])]
        coverage = _values(path, 'disk.coverage_seconds')
        self.assertGreaterEqual(len(source.read_at), 3)
        self.assertEqual(len(coverage), len(gaps))
        for elapsed, stored in zip(gaps, coverage):
            self.assertAlmostEqual(stored, elapsed, places=6)
            self.assertAlmostEqual(stored, POLL_SECONDS, delta=0.25)
        speeds = _values(path, 'disk.write_bytes_per_second')
        self.assertAlmostEqual(speeds[0], WRITE_BYTES / gaps[0], places=6)
        self.assertNotAlmostEqual(speeds[0], WRITE_BYTES / HOST_COMMIT_PAUSE, places=3)
        awaits = _values(path, 'disk.write_latency_seconds')
        self.assertAlmostEqual(awaits[0], WRITE_AWAIT, places=6)
        self.assertGreater(awaits[0], POLL_SECONDS)

    def test_host_commit_pause_before_diskstats_lands_in_that_interval(self):
        store = self.open_store('delayed.toml')
        clock = _Clock(stop_after=58)
        source = _DiskSource(clock)
        self.run_collector(store, clock, source, pause_host_commit=True)
        path = store.config.storage.path
        self.assertGreaterEqual(len(source.read_at), 4)
        gaps = [later - earlier for earlier, later in zip(source.read_at, source.read_at[1:])]
        delayed_gap = gaps[0]
        following_gap = gaps[1]
        self.assertGreater(delayed_gap, POLL_SECONDS + HOST_COMMIT_PAUSE - 0.5)
        self.assertAlmostEqual(delayed_gap, source.read_at[1] - source.read_at[0], places=6)
        self.assertGreater(delayed_gap, following_gap)
        self.assertLess(following_gap, delayed_gap - HOST_COMMIT_PAUSE + POLL_SECONDS)

        coverage = _values(path, 'disk.coverage_seconds')
        io_coverage = _values(path, 'disk.io_coverage_seconds')
        queue_coverage = _values(path, 'disk.queue_coverage_seconds')
        self.assertEqual(len(coverage), len(gaps))
        for elapsed, stored, io_stored, queue_stored in zip(
                gaps, coverage, io_coverage, queue_coverage):
            self.assertAlmostEqual(stored, elapsed, places=6)
            self.assertAlmostEqual(io_stored, elapsed, places=6)
            self.assertAlmostEqual(queue_stored, elapsed, places=6)
        self.assertAlmostEqual(coverage[0], delayed_gap, places=6)
        self.assertAlmostEqual(coverage[1], following_gap, places=6)
        self.assertNotAlmostEqual(coverage[0], POLL_SECONDS, places=1)
        self.assertNotAlmostEqual(coverage[1], delayed_gap, places=1)
        self.assertLess(coverage[1], coverage[0])

        write_speed = _values(path, 'disk.write_bytes_per_second')
        write_iops = _values(path, 'disk.write_operations_per_second')
        self.assertAlmostEqual(write_speed[0], WRITE_BYTES / delayed_gap, places=6)
        self.assertAlmostEqual(write_iops[0], WRITE_COUNT / delayed_gap, places=6)
        self.assertNotAlmostEqual(write_speed[0], WRITE_BYTES / POLL_SECONDS, places=3)
        self.assertNotAlmostEqual(write_iops[0], WRITE_COUNT / POLL_SECONDS, places=3)
        self.assertEqual(write_speed[1], 0)
        self.assertEqual(write_iops[1], 0)

        awaits = _history(path, 'disk.write_latency_seconds')
        self.assertAlmostEqual(awaits[0]['average'], WRITE_AWAIT, places=6)
        self.assertAlmostEqual(awaits[0]['max'], WRITE_AWAIT, places=6)
        self.assertGreater(awaits[0]['average'], POLL_SECONDS)
        self.assertNotAlmostEqual(awaits[0]['average'], WRITE_AWAIT / delayed_gap, places=3)
        delayed_slots = {row['bucket_start'] for row in awaits}
        following_coverage = _history(path, 'disk.coverage_seconds')[1]
        self.assertNotIn(following_coverage['bucket_start'], delayed_slots)

        utilization = _values(path, 'disk.utilization')
        self.assertAlmostEqual(utilization[0], IO_TIME_SECONDS / delayed_gap, places=6)
        self.assertNotAlmostEqual(utilization[0], IO_TIME_SECONDS / POLL_SECONDS, places=2)
        self.assertLess(utilization[0], 1)
        self.assertGreater(IO_TIME_SECONDS / POLL_SECONDS, 1)

        later = gaps[2]
        self.assertAlmostEqual(write_speed[2], FOLLOW_WRITE_BYTES / later, places=6)
        self.assertAlmostEqual(
            _values(path, 'disk.write_latency_seconds')[1],
            FOLLOW_WRITE_MS / 1000.0 / FOLLOW_WRITE_COUNT,
            places=6)

        latest = {
            (row['metric'], row['target_id']): row
            for row in read_latest(path)
        }
        self.assertAlmostEqual(
            latest['disk.coverage_seconds', 'disk:sda']['value'], coverage[-1], places=6)
        self.assertEqual(latest['disk.write_bytes_per_second', 'disk:sda']['state'], 'ok')


if __name__ == '__main__':
    unittest.main()
