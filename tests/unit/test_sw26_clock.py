"""Adversarial disk-clock checks for rollback, skipped slots and RateBook.

The SI-Server window with coverage near 5 s and io_time 21.17 s is the
failure these tests refuse: coverage, slot and RateBook must follow the
diskstats sample, not a stale cycle stamp. A skipped or rolled-back slot
must leave the last published baseline in place. Duplicate names and a
second poll of the same slot must not invent a second pair.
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
from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.runner import _poll_extended, poll_fast_groups, run_metrics, slot_to_sample
from watch_dog.metrics.sources import HostReading
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore


START_WALL = 1_000_000.0
POLL = 5
INCIDENT_COVERAGE = 5.0053
INCIDENT_IO_TIME = 21.17
HOST_PAUSE = 38.37
NEXT_COVERAGE = 43.37
WRITE_AWAIT = 12.168
WRITE_BYTES = 4096
WRITE_COUNT = 8


def _diskstats(name, writes=0, write_sectors=0, write_ms=0, io_ms=0, weighted_ms=0):
    fields = [
        8, 0, name, 0, 0, 0, 0, writes, 0, write_sectors, write_ms,
        0, io_ms, weighted_ms,
    ]
    return ' '.join(str(item) for item in fields)


def _coverage_rows(store, target='disk:sda'):
    return [
        row for row in store.windows()
        if row['metric'] == 'disk.coverage_seconds' and row['target_id'] == target
    ]


def _metric_rows(store, metric, target='disk:sda'):
    return [
        row for row in store.windows()
        if row['metric'] == metric and row['target_id'] == target
    ]


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _latest(store):
    return {
        (row['metric'], row['target_id']): row
        for row in read_latest(store.config.storage.path)
    }


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


class _Clock:
    def __init__(self, stop_after=40.0, start_wall=START_WALL):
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

    def advance(self, seconds, *, wall=True):
        self.mono += seconds
        if wall:
            self.now += seconds


class _Host:
    def read(self):
        return HostReading(
            cpu_percent=10, cpu_ready=True, memory_total=1, memory_available=1,
            swap_total=0, swap_used=0)


class Sw26ClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.reads = {'n': 0}
        self.texts = [
            _diskstats('sda'),
            _diskstats(
                'sda', writes=WRITE_COUNT, write_sectors=8,
                write_ms=int(round(WRITE_AWAIT * 1000)),
                io_ms=int(round(INCIDENT_IO_TIME * 1000)),
                weighted_ms=int(round(INCIDENT_IO_TIME * 1000))),
            _diskstats(
                'sda', writes=WRITE_COUNT, write_sectors=8,
                write_ms=int(round(WRITE_AWAIT * 1000)),
                io_ms=int(round(INCIDENT_IO_TIME * 1000)),
                weighted_ms=int(round(INCIDENT_IO_TIME * 1000))),
            _diskstats(
                'sda', writes=WRITE_COUNT + 2, write_sectors=12,
                write_ms=int(round(WRITE_AWAIT * 1000)) + 20,
                io_ms=int(round(INCIDENT_IO_TIME * 1000)) + 10,
                weighted_ms=int(round(INCIDENT_IO_TIME * 1000)) + 10),
        ]

    def config(self):
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text(
            '[storage]\npath = "metrics.sqlite3"\n'
            '[cpu]\nenabled = false\n'
            '[memory]\nenabled = false\n'
            '[swap]\nenabled = false\n'
            '[volumes]\nenabled = false\n'
            '[disk]\ninterval_seconds = 5\ninclude = ["sda"]\n'
            '[swap_activity]\nenabled = false\n'
            '[network]\nenabled = false\n'
            '[cores]\nenabled = false\n'
            '[temperature]\nenabled = false\n'
            '[smart]\nenabled = false\n'
            '[pressure]\nenabled = false\n',
            encoding='utf-8')
        return load_metrics_config(path)

    def host_disk_config(self):
        path = self.root / 'host-disk.toml'
        path.write_text(
            '[storage]\npath = "host-metrics.sqlite3"\n'
            '[cpu]\ninterval_seconds = 5\n'
            '[memory]\nenabled = false\n'
            '[swap]\nenabled = false\n'
            '[volumes]\nenabled = false\n'
            '[disk]\ninterval_seconds = 5\ninclude = ["sda"]\n'
            '[swap_activity]\nenabled = false\n'
            '[network]\nenabled = false\n'
            '[cores]\nenabled = false\n'
            '[temperature]\nenabled = false\n'
            '[smart]\nenabled = false\n'
            '[pressure]\nenabled = false\n',
            encoding='utf-8')
        return load_metrics_config(path)

    def open_store(self, config=None):
        store = MetricsStore(config or self.config())
        self.addCleanup(store.close)
        return store

    def disk_config(self):
        return SimpleNamespace(
            disk_include=('sda',), network_include=None,
            network_external=(), network_docker=())

    def read_stats(self):
        index = min(self.reads['n'], len(self.texts) - 1)
        self.reads['n'] += 1
        return self.texts[index]

    def linux_diskstats(self, reader=None):
        stack = ExitStack()
        stack.enter_context(patch(
            'watch_dog.metrics.extended.sys', SimpleNamespace(platform='linux')))
        stack.enter_context(patch(
            'watch_dog.metrics.extended._read_proc_diskstats', reader or self.read_stats))
        stack.enter_context(patch(
            'watch_dog.metrics.extended.read_disk_identity', lambda _root, _name: None))
        stack.enter_context(patch(
            'watch_dog.metrics.extended._is_loop_disk', lambda _name: False))
        return stack

    def poll(self, store, sources, clock, wall=None, log=None):
        _poll_extended(
            store, store.config.group('disk'), sources, store.config,
            clock.wall() if wall is None else wall, log or _Log(), clock=clock)

    def publish_pair(self, store, sources, clock):
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
        rows = _coverage_rows(store)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]['value_max'], POLL)
        return rows[0]

    def test_incident_host_pause_puts_21s_io_time_inside_43s_coverage(self):
        self.assertAlmostEqual(POLL + HOST_PAUSE, NEXT_COVERAGE)
        self.assertGreater(INCIDENT_IO_TIME / INCIDENT_COVERAGE, 4)
        self.assertLess(INCIDENT_IO_TIME / NEXT_COVERAGE, 1)
        config = self.host_disk_config()
        store = self.open_store(config)
        clock = _Clock(stop_after=58, start_wall=START_WALL + 0.1)
        self.texts[2] = _diskstats('sda', writes=34, write_sectors=8, write_ms=413703, io_ms=21170)
        self.texts[1] = self.texts[3] = self.texts[2]
        delayed = {'armed': True, 'done': False}
        original = store.commit_poll
        original_many = store.commit_polls

        def maybe_pause(groups):
            if 'cpu' not in groups or not delayed['armed'] or store.cursor('cpu') is None:
                return
            delayed['armed'] = False
            delayed['done'] = True
            clock.advance(HOST_PAUSE)

        def commit_poll(group, *args, **kwargs):
            maybe_pause((group,))
            return original(group, *args, **kwargs)

        def commit_polls(polls):
            maybe_pause(tuple(poll[0] for poll in polls))
            return original_many(polls)

        store.commit_poll = commit_poll
        store.commit_polls = commit_polls
        with self.linux_diskstats():
            run_metrics(
                config, threading.Event(), host=_Host(), volumes=self._unused_volumes,
                clock=clock, store=store, extended=ExtendedSources(),
                combine_fast=True, log=_Log(), rollup_pause=lambda: None)
        self.assertTrue(delayed['done'])
        coverage = _coverage_rows(store)
        io_time = _metric_rows(store, 'disk.io_time_seconds')
        utilization = _metric_rows(store, 'disk.utilization')
        await_rows = _metric_rows(store, 'disk.write_latency_seconds')
        self.assertGreaterEqual(len(coverage), 2)
        delayed_row = max(coverage, key=lambda row: row['value_max'])
        self.assertAlmostEqual(delayed_row['value_max'], NEXT_COVERAGE, delta=0.3)
        self.assertNotAlmostEqual(delayed_row['value_max'], INCIDENT_COVERAGE, places=2)
        self.assertGreater(delayed_row['bucket_start'], START_WALL + POLL)
        io_for_slot = [
            row for row in io_time if row['bucket_start'] == delayed_row['bucket_start']]
        util_for_slot = [
            row for row in utilization if row['bucket_start'] == delayed_row['bucket_start']]
        self.assertEqual(len(io_for_slot), 1)
        self.assertAlmostEqual(io_for_slot[0]['value_max'], INCIDENT_IO_TIME, places=2)
        self.assertAlmostEqual(
            util_for_slot[0]['value_max'],
            INCIDENT_IO_TIME / delayed_row['value_max'],
            places=3)
        self.assertLess(util_for_slot[0]['value_max'], 1)
        self.assertGreater(INCIDENT_IO_TIME / INCIDENT_COVERAGE, util_for_slot[0]['value_max'])
        delayed_await = [
            row for row in await_rows if row['bucket_start'] == delayed_row['bucket_start']]
        self.assertEqual(len(delayed_await), 1)
        self.assertAlmostEqual(delayed_await[0]['value_max'], 413.703 / 34, places=3)
        following = [row for row in coverage if row['bucket_start'] > delayed_row['bucket_start']]
        self.assertTrue(following)
        self.assertLess(following[0]['value_max'], delayed_row['value_max'] - HOST_PAUSE + POLL)
        # Later polls are a real 5 s gap. 5.0 sits within 0.05 of the incident
        # 5.0053 s figure, so the stale window is the short coverage that still
        # carries the 21.17 s io_time, not every ordinary follow-up interval.
        stale = []
        for row in coverage:
            if abs(row['value_max'] - INCIDENT_COVERAGE) >= 0.05:
                continue
            io_match = [
                item for item in io_time if item['bucket_start'] == row['bucket_start']]
            if io_match and abs(io_match[0]['value_max'] - INCIDENT_IO_TIME) < 0.05:
                stale.append(row)
        self.assertEqual(stale, [])

    def test_wall_rollback_keeps_published_baseline_and_counts_the_hidden_work(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        self.texts = [
            _diskstats('sda'),
            _diskstats('sda', writes=4, write_sectors=8, write_ms=40, io_ms=40),
            _diskstats('sda', writes=10, write_sectors=20, write_ms=90, io_ms=90),
            _diskstats('sda', writes=12, write_sectors=24, write_ms=110, io_ms=110),
        ]
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            published = _latest(store)['disk.coverage_seconds', 'disk:sda']
            clock.advance(2)
            clock.now = START_WALL + 2
            self.poll(store, sources, clock, wall=START_WALL + 7)
            self.assertEqual(store.cursor('disk'), 1_000_005)
            self.assertEqual(
                _latest(store)['disk.coverage_seconds', 'disk:sda']['observed_at'],
                published['observed_at'])
            clock.mono = 10
            clock.now = START_WALL + 10
            self.poll(store, sources, clock)
        rows = _coverage_rows(store)
        writes = _metric_rows(store, 'disk.write_completions')
        self.assertEqual([row['bucket_start'] for row in rows], [1_000_005, 1_000_010])
        self.assertAlmostEqual(rows[0]['value_max'], POLL)
        self.assertAlmostEqual(rows[1]['value_max'], POLL)
        self.assertEqual(writes[1]['value_max'], 8)
        self.assertEqual(store.cursor('disk'), 1_000_010)

    def test_duplicate_slot_does_not_consume_counter_growth(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        self.texts = [
            _diskstats('sda'),
            _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20),
            _diskstats('sda', writes=9, write_sectors=18, write_ms=50, io_ms=50),
            _diskstats('sda', writes=10, write_sectors=20, write_ms=60, io_ms=60),
        ]
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            clock.advance(1)
            self.poll(store, sources, clock)
            self.assertEqual(self.reads['n'], 3)
            clock.now = START_WALL + 10
            clock.mono = 10
            self.poll(store, sources, clock)
        coverage = _coverage_rows(store)
        writes = _metric_rows(store, 'disk.write_completions')
        self.assertEqual([row['bucket_start'] for row in coverage], [1_000_005, 1_000_010])
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0]['value_max'], 4)
        self.assertEqual(writes[1]['value_max'], 6)
        self.assertAlmostEqual(coverage[1]['value_max'], POLL)
        self.assertEqual(self.reads['n'], 4)

    def test_hung_diskstats_skips_slots_and_stretches_the_next_coverage(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        hang = {'armed': False}

        def read_stats():
            if hang['armed']:
                hang['armed'] = False
                clock.advance(INCIDENT_IO_TIME)
            return self.read_stats()

        with self.linux_diskstats(read_stats):
            self.poll(store, sources, clock)
            clock.advance(POLL)
            hang['armed'] = True
            started = clock.wall()
            self.poll(store, sources, clock, wall=started)
            clock.advance(POLL)
            self.poll(store, sources, clock)
        coverage = _coverage_rows(store)
        slots = [row['bucket_start'] for row in coverage]
        self.assertEqual(started, START_WALL + POLL)
        self.assertEqual(slots[0], 1_000_025)
        self.assertNotIn(1_000_005, slots)
        self.assertNotIn(1_000_010, slots)
        self.assertNotIn(1_000_015, slots)
        self.assertNotIn(1_000_020, slots)
        self.assertAlmostEqual(coverage[0]['value_max'], POLL + INCIDENT_IO_TIME)
        self.assertNotAlmostEqual(coverage[0]['value_max'], INCIDENT_COVERAGE, places=2)
        self.assertAlmostEqual(coverage[1]['value_max'], POLL)
        self.assertEqual(store.cursor('disk'), 1_000_030)
        self.assertIsNone(slot_to_sample(START_WALL + 12, POLL, 1_000_025))

    def test_wall_step_does_not_add_wall_delta_to_monotonic_coverage(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            clock.now += 40
            self.poll(store, sources, clock, wall=START_WALL + POLL)
        rows = _coverage_rows(store)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]['value_max'], POLL)
        self.assertNotAlmostEqual(rows[0]['value_max'], POLL + 40)
        self.assertNotAlmostEqual(rows[0]['value_max'], POLL + POLL + 40)
        self.assertEqual(rows[0]['bucket_start'], 1_000_045)
        self.assertEqual(store.cursor('disk'), 1_000_045)
        util = _metric_rows(store, 'disk.utilization')
        self.assertAlmostEqual(util[0]['value_max'], INCIDENT_IO_TIME / POLL, places=3)

    def test_monotonic_regression_through_the_runner_omits_rates_then_resumes(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        self.texts = [
            _diskstats('sda'),
            _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20),
            _diskstats('sda', writes=8, write_sectors=16, write_ms=40, io_ms=40),
            _diskstats('sda', writes=10, write_sectors=20, write_ms=50, io_ms=50),
        ]
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            clock.mono = 3.0
            clock.now = START_WALL + 10
            self.poll(store, sources, clock)
            clock.mono = 8.0
            clock.now = START_WALL + 15
            self.poll(store, sources, clock)
        coverage = _coverage_rows(store)
        writes = _metric_rows(store, 'disk.write_completions')
        self.assertEqual([row['bucket_start'] for row in coverage], [1_000_005, 1_000_015])
        self.assertAlmostEqual(coverage[1]['value_max'], POLL)
        self.assertEqual(writes[1]['value_max'], 2)
        self.assertNotIn(1_000_010, [row['bucket_start'] for row in coverage])

    def test_failed_read_on_a_new_slot_marks_source_error_and_resets_the_pair(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        calls = {'n': 0}

        def read_stats():
            calls['n'] += 1
            if calls['n'] == 3:
                raise OSError('diskstats unavailable')
            if calls['n'] == 1:
                return _diskstats('sda')
            if calls['n'] == 2:
                return _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20)
            if calls['n'] == 4:
                return _diskstats('sda', writes=10, write_sectors=20, write_ms=50, io_ms=50)
            return _diskstats('sda', writes=12, write_sectors=24, write_ms=60, io_ms=60)

        log = _Log()
        with self.linux_diskstats(read_stats):
            self.poll(store, sources, clock, log=log)
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
            latest = _latest(store)
            self.assertEqual(latest['disk.coverage_seconds', 'disk:sda']['reason'], 'source_error')
            self.assertIsNone(latest['disk.coverage_seconds', 'disk:sda']['value'])
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
        coverage = _coverage_rows(store)
        self.assertEqual([row['bucket_start'] for row in coverage], [1_000_005, 1_000_020])
        self.assertAlmostEqual(coverage[1]['value_max'], POLL)
        self.assertTrue(any('disk sample failed' in line for line in log.lines))

    def test_failed_read_during_wall_rollback_keeps_the_published_baseline(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        calls = {'n': 0}

        def read_stats():
            calls['n'] += 1
            if calls['n'] == 3:
                raise OSError('diskstats unavailable')
            if calls['n'] == 1:
                return _diskstats('sda')
            if calls['n'] == 2:
                return _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20)
            return _diskstats('sda', writes=12, write_sectors=24, write_ms=60, io_ms=60)

        with self.linux_diskstats(read_stats):
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            published = list(_coverage_rows(store))
            clock.advance(2)
            clock.now = START_WALL + 2
            self.poll(store, sources, clock)
            self.assertEqual(_coverage_rows(store), published)
            self.assertEqual(store.cursor('disk'), 1_000_005)
            latest = _latest(store)['disk.coverage_seconds', 'disk:sda']
            self.assertEqual(latest['state'], 'ok')
            clock.mono = 10
            clock.now = START_WALL + 10
            self.poll(store, sources, clock)
        rows = _coverage_rows(store)
        writes = _metric_rows(store, 'disk.write_completions')
        self.assertEqual([row['bucket_start'] for row in rows], [1_000_005, 1_000_010])
        self.assertAlmostEqual(rows[1]['value_max'], POLL)
        self.assertEqual(writes[1]['value_max'], 8)

    def test_failed_read_during_duplicate_slot_keeps_the_published_baseline(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        calls = {'n': 0}

        def read_stats():
            calls['n'] += 1
            if calls['n'] == 3:
                raise OSError('diskstats unavailable')
            if calls['n'] == 1:
                return _diskstats('sda')
            if calls['n'] == 2:
                return _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20)
            return _diskstats('sda', writes=10, write_sectors=20, write_ms=50, io_ms=50)

        with self.linux_diskstats(read_stats):
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            clock.advance(1)
            self.poll(store, sources, clock)
            self.assertEqual(store.cursor('disk'), 1_000_005)
            latest = _latest(store)['disk.coverage_seconds', 'disk:sda']
            self.assertEqual(latest['state'], 'ok')
            clock.mono = 10
            clock.now = START_WALL + 10
            self.poll(store, sources, clock)
        rows = _coverage_rows(store)
        writes = _metric_rows(store, 'disk.write_completions')
        self.assertEqual([row['bucket_start'] for row in rows], [1_000_005, 1_000_010])
        self.assertAlmostEqual(rows[1]['value_max'], POLL)
        self.assertEqual(writes[1]['value_max'], 6)

    def test_failed_commit_retry_keeps_the_last_published_rate_baseline(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        self.texts = [
            _diskstats('sda'),
            _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20),
            _diskstats('sda', writes=10, write_sectors=20, write_ms=80, io_ms=80),
            _diskstats('sda', writes=12, write_sectors=24, write_ms=90, io_ms=90),
        ]
        fail = {'once': True}
        original = store.commit_poll

        def commit_poll(group, *args, **kwargs):
            if group == 'disk' and fail['once'] and store.cursor('disk') == 1_000_005:
                fail['once'] = False
                raise MetricsStorageError('disk sample was not stored')
            return original(group, *args, **kwargs)

        store.commit_poll = commit_poll
        log = _Log()
        with self.linux_diskstats():
            self.poll(store, sources, clock, log=log)
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
            self.assertFalse(fail['once'])
            self.assertEqual(store.cursor('disk'), 1_000_005)
            self.assertEqual(
                [row['bucket_start'] for row in _coverage_rows(store)], [1_000_005])
            clock.advance(POLL)
            self.poll(store, sources, clock, log=log)
        rows = _coverage_rows(store)
        writes = _metric_rows(store, 'disk.write_completions')
        self.assertEqual([row['bucket_start'] for row in rows], [1_000_005, 1_000_015])
        self.assertAlmostEqual(rows[1]['value_max'], 10)
        self.assertEqual(writes[1]['value_max'], 8)
        self.assertTrue(any('disk sample was not stored' in line for line in log.lines))

    def test_clock_nan_on_a_new_slot_does_not_invent_coverage(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            clock.advance(POLL)
            clock.mono = float('nan')
            self.poll(store, sources, clock)
            latest = _latest(store)['disk.coverage_seconds', 'disk:sda']
            self.assertEqual(latest['reason'], 'source_error')
            clock.mono = 15.0
            clock.now = START_WALL + 15
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
        rows = _coverage_rows(store)
        self.assertEqual([row['bucket_start'] for row in rows], [1_000_005, 1_000_020])
        self.assertAlmostEqual(rows[1]['value_max'], POLL)

    def test_linux_reads_diskstats_once_per_poll_including_a_duplicate_slot(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        with self.linux_diskstats():
            self.poll(store, sources, clock)
            clock.advance(POLL)
            self.poll(store, sources, clock)
            clock.advance(1)
            self.poll(store, sources, clock)
            clock.now = START_WALL + 2
            self.poll(store, sources, clock)
        self.assertEqual(self.reads['n'], 4)
        self.assertEqual(len(_coverage_rows(store)), 1)

    def test_duplicate_diskstats_name_keeps_the_first_row_only(self):
        text = '\n'.join((
            _diskstats('sda', writes=4, write_sectors=8, write_ms=20, io_ms=20),
            _diskstats('sda', writes=40, write_sectors=80, write_ms=200, io_ms=200),
            _diskstats('sdb', writes=2, write_sectors=4, write_ms=10, io_ms=10),
        ))
        parsed = parse_diskstats(text)
        self.assertEqual([name for name, _counters in parsed], ['sda', 'sdb'])
        self.assertEqual(parsed[0][1]['write_count'], 4)
        book = RateBook()
        disk_observations(book, parsed, 0)
        later = '\n'.join((
            _diskstats('sda', writes=6, write_sectors=12, write_ms=30, io_ms=30),
            _diskstats('sda', writes=90, write_sectors=180, write_ms=400, io_ms=400),
            _diskstats('sdb', writes=2, write_sectors=4, write_ms=10, io_ms=10),
        ))
        values = _by_metric(disk_observations(book, parse_diskstats(later), 5))
        self.assertEqual(values['disk.write_completions'], 2)
        self.assertEqual(values['disk.coverage_seconds'], 5)
        self.assertNotEqual(values['disk.write_completions'], 50)

    def test_ratebook_rollback_without_the_runner_starts_the_pair_over(self):
        book = RateBook()
        first = parse_diskstats(_diskstats('sda', writes=4, write_sectors=8, write_ms=10))
        disk_observations(book, first, 100)
        rolled = disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=8, write_sectors=16, write_ms=20)), 90)
        self.assertFalse(any(point.metric == 'disk.coverage_seconds' for point in rolled))
        resumed = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=10, write_sectors=20, write_ms=30)), 95))
        self.assertEqual(resumed['disk.write_completions'], 2)
        self.assertEqual(resumed['disk.coverage_seconds'], 5)

    def test_optional_io_time_reset_does_not_drop_byte_coverage(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=4, write_sectors=8, write_ms=20, io_ms=80, weighted_ms=80)), 0)
        broken = _by_metric(disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=8, write_sectors=16, write_ms=40, io_ms=10, weighted_ms=10)), 5))
        self.assertEqual(broken['disk.write_completions'], 4)
        self.assertEqual(broken['disk.coverage_seconds'], 5)
        self.assertNotIn('disk.utilization', broken)
        self.assertNotIn('disk.io_time_seconds', broken)
        restored = _by_metric(disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=8, write_sectors=16, write_ms=40, io_ms=10_010, weighted_ms=10_010)), 10))
        self.assertEqual(restored['disk.coverage_seconds'], 5)
        self.assertAlmostEqual(restored['disk.utilization'], 2.0)
        self.assertEqual(restored['disk.io_coverage_seconds'], 5)

    def test_bound_clock_ignores_stale_caller_wall_on_poll_fast_groups(self):
        store = self.open_store()
        clock = _Clock()
        sources = ExtendedSources(clock)
        groups = (store.config.group('disk'),)
        with self.linux_diskstats():
            poll_fast_groups(
                store, groups, sources, store.config, START_WALL, _Log(), clock=clock)
            clock.advance(NEXT_COVERAGE)
            poll_fast_groups(
                store, groups, sources, store.config, START_WALL + POLL, _Log(), clock=clock)
        rows = _coverage_rows(store)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]['value_max'], NEXT_COVERAGE)
        self.assertNotAlmostEqual(rows[0]['value_max'], POLL)
        self.assertEqual(rows[0]['bucket_start'], 1_000_040)
        speed = _metric_rows(store, 'disk.write_bytes_per_second')
        self.assertAlmostEqual(speed[0]['value_max'], WRITE_BYTES / NEXT_COVERAGE, places=3)
        self.assertNotAlmostEqual(speed[0]['value_max'], WRITE_BYTES / POLL, places=2)

    def test_unbound_explicit_stamp_still_pairs_on_the_supplied_mark(self):
        sources = ExtendedSources()
        config = self.disk_config()
        with self.linux_diskstats():
            sources.read_counters('disk', config, 1_000)
            poll = sources.read_counters('disk', config, 1_000 + INCIDENT_COVERAGE)
        values = _by_metric(poll.observations)
        self.assertAlmostEqual(values['disk.coverage_seconds'], INCIDENT_COVERAGE)
        self.assertIsNone(poll.sampled_mono)
        self.assertGreater(values['disk.utilization'], 4)

    @staticmethod
    def _unused_volumes(_include):
        raise AssertionError('volumes are disabled')


if __name__ == '__main__':
    unittest.main()
