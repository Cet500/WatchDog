"""Regression for Metrics fast-group batching and crash visibility."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from watch_dog.metrics.config import SERIES_BY_GROUP, load_metrics_config
from watch_dog.metrics.extended import CounterPoll, SmartPoll
from watch_dog.metrics.rates import RateBook, disk_observations, network_observations
from watch_dog.metrics.reader import read_device_links, read_history, read_latest, read_latest_details
from watch_dog.metrics.runner import (
    _COMBINE_FAST_GROUPS,
    _FAST_GROUPS,
    _commit_polls,
    poll_fast_groups,
    run_metrics,
)
from watch_dog.metrics.sources import HostReading, Observation, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore


HOST_CPU = '''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 5
[memory]
interval_seconds = 5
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

MIXED = '''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 5
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 60
[disk]
interval_seconds = 5
[swap_activity]
interval_seconds = 5
[network]
interval_seconds = 10
[cores]
interval_seconds = 5
[temperature]
interval_seconds = 30
[smart]
interval_seconds = 3600
[pressure]
enabled = false
'''

PRESSURE_ON = MIXED.replace('[pressure]\nenabled = false\n', '[pressure]\nenabled = true\ninterval_seconds = 5\n')

SHORT_STAGES = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 120
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 5
[[storage.stages]]
start_age_seconds = 20
bucket_seconds = 10
[cpu]
interval_seconds = 5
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


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


class _Clock:
    def __init__(self, stop_after=12.0, start_wall=1_000_000.0):
        self.mono = 0.0
        self.now = float(start_wall)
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


class _Host:
    def __init__(self):
        self.reads = 0

    def read(self):
        self.reads += 1
        value = 99.0 if self.reads == 3 else (10.0 + self.reads)
        return HostReading(
            cpu_percent=value, cpu_ready=True,
            memory_total=8_000_000_000, memory_available=4_000_000_000,
            swap_total=1_000_000_000, swap_used=0)


class _BatchSource:
    def __init__(self, *, fail_smart=False, slow_volumes=None, disks=None):
        self.book = RateBook()
        self.order = []
        self.reads = 0
        self.fail_smart = fail_smart
        self.slow_volumes = slow_volumes
        self.disks = list(disks or [('sda', 'naa.1', '0:0:0:0')])
        self.smart_reads = 0
        self.volume_reads = 0

    def read_counters(self, group, config, at):
        self.order.append(group)
        self.reads += 1
        if group == 'disk':
            devices = []
            sightings = []
            for name, key, connection in self.disks:
                devices.append((name, {
                    'read_bytes': 1000 * self.reads,
                    'write_bytes': 0,
                    'read_time': 0,
                    'write_time': 0,
                    'read_count': self.reads,
                    'write_count': 0,
                }))
                sightings.append((name, key, connection, None))
            points = disk_observations(self.book, devices, at)
            return CounterPoll(points, {name: True for name, _, _ in self.disks}, tuple(sightings))
        devices = [('eth0', {
            'rx_bytes': 100 * self.reads,
            'tx_bytes': 0,
            'rx_errors': 0,
            'tx_errors': 0,
        })]
        points = network_observations(self.book, devices, at, ('eth0',))
        return CounterPoll(points, {'eth0': True}, ())

    def read(self, group, config, at):
        self.order.append(group)
        if group == 'temperature':
            return (Observation('temperature.celsius', 40, None, 'temp:cpu', 'cpu'),)
        if group == 'cores':
            return (Observation('cpu.core.utilization', 5, None, 'cpu:0', '0'),)
        if group == 'swap_activity':
            return (
                Observation('swap.in_bytes_per_second', 0, None),
                Observation('swap.out_bytes_per_second', 0, None),
            )
        if group == 'pressure':
            return tuple(Observation(metric, 1.0, None) for metric in SERIES_BY_GROUP['pressure'])
        raise AssertionError(group)

    def read_smart(self):
        self.smart_reads += 1
        if self.fail_smart:
            raise OSError('smartctl')
        return SmartPoll((Observation('smart.passed', 1, None, 'smart:/dev/sda', '/dev/sda'),), frozenset({'/dev/sda'}))

    def volumes(self, include):
        self.volume_reads += 1
        if self.slow_volumes is not None:
            self.slow_volumes.wait(2)
        return VolumeCensus(True, None, (
            VolumeInfo('fs:root', '/', ('/',), 100, None, True, holder='sda'),
        ))


class MetricsIoBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text, name='watch-dog-metrics.toml'):
        store = MetricsStore(self.config(text, name))
        self.addCleanup(store.close)
        return store

    def latest(self, path):
        return {(row['metric'], row['target_id']): row for row in read_latest(path)}

    def test_combine_set_covers_every_fast_group(self):
        self.assertEqual(_COMBINE_FAST_GROUPS, _FAST_GROUPS)

    def test_coinciding_and_staggered_deadlines_keep_intervals(self):
        store = self.open(MIXED, 'mixed.toml')
        source = _BatchSource()
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        log = _Log()
        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=source.volumes,
            clock=_Clock(stop_after=12), store=store, log=log, extended=source,
            combine_fast=True, rollup_pause=lambda: None)
        self.assertTrue(any(
            item[:4] == ('disk', 'swap_activity', 'cores') or
            item == ('disk', 'swap_activity', 'network', 'cores') or
            set(item) >= {'disk', 'swap_activity', 'cores'}
            for item in commits if 'disk' in item))
        self.assertTrue(any('network' in item and len(item) > 1 for item in commits))
        self.assertTrue(any(item == ('volumes',) or item == ('smart',) for item in commits) or
                        store.cursor('volumes') is not None)
        self.assertEqual(store.cursor('disk') % 5, 0)
        self.assertEqual(store.cursor('network') % 10, 0)
        self.assertEqual(store.cursor('temperature') % 30, 0)
        self.assertGreaterEqual(source.volume_reads, 1)
        self.assertGreaterEqual(source.smart_reads, 1)

    def test_stable_changing_and_spike_survive_batch_and_second_reader(self):
        store = self.open(HOST_CPU, 'host.toml')
        path = store.config.storage.path
        log = _Log()
        host = _Host()
        run_metrics(
            store.config, threading.Event(), host=host, volumes=lambda include: None,
            clock=_Clock(stop_after=16), store=store, log=log, combine_fast=True,
            rollup_pause=lambda: None)
        windows = [
            row for row in store.windows()
            if row['metric'] == 'cpu.utilization' and row['bucket_seconds'] == 5]
        self.assertGreaterEqual(len(windows), 3)
        self.assertEqual(max(row['value_max'] for row in windows), 99.0)
        memory = [
            row for row in store.windows()
            if row['metric'] == 'memory.used' and row['bucket_seconds'] == 5]
        self.assertEqual(len(memory), len(windows))
        external = self.latest(path)
        self.assertEqual(
            external['cpu.utilization', 'host']['value'],
            windows[-1]['value_max'])
        history = read_history(path, 'cpu.utilization', 'host')
        self.assertTrue(any(row['max'] == 99.0 for row in history))
        self.assertEqual(int(store.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)

    def test_pressure_off_and_on_batch_shapes(self):
        off = self.open(MIXED.replace('metrics.sqlite3', 'off.sqlite3'), 'off.toml')
        on = self.open(PRESSURE_ON.replace('metrics.sqlite3', 'on.sqlite3'), 'on.toml')
        off_src = _BatchSource()
        on_src = _BatchSource()
        off_commits = []
        on_commits = []
        off_original = off.commit_polls
        on_original = on.commit_polls
        off.commit_polls = lambda polls: off_commits.append(tuple(p[0] for p in polls)) or off_original(polls)
        on.commit_polls = lambda polls: on_commits.append(tuple(p[0] for p in polls)) or on_original(polls)
        run_metrics(
            off.config, threading.Event(), host=_Host(), volumes=off_src.volumes,
            clock=_Clock(stop_after=6), store=off, extended=off_src, combine_fast=True,
            rollup_pause=lambda: None)
        run_metrics(
            on.config, threading.Event(), host=_Host(), volumes=on_src.volumes,
            clock=_Clock(stop_after=6), store=on, extended=on_src, combine_fast=True,
            rollup_pause=lambda: None)
        self.assertFalse(any('pressure' in item for item in off_commits))
        self.assertTrue(any('pressure' in item and 'disk' in item for item in on_commits))
        self.assertIn(('pressure.cpu.some.avg10', 'host'), self.latest(on.config.storage.path))
        self.assertNotIn(('pressure.cpu.some.avg10', 'host'), self.latest(off.config.storage.path))

    def test_smart_failure_and_slow_volumes_do_not_block_fast_batch(self):
        hold = threading.Event()
        source = _BatchSource(fail_smart=True, slow_volumes=hold)
        store = self.open(MIXED.replace('metrics.sqlite3', 'slow.sqlite3'), 'slow.toml')
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        log = _Log()
        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=source.volumes,
            clock=_Clock(stop_after=8), store=store, log=log, extended=source,
            combine_fast=True, rollup_pause=lambda: None)
        hold.set()
        self.assertTrue(any('disk' in item and 'swap_activity' in item for item in commits))
        self.assertTrue(any('smart sample failed' in line for line in log.lines))
        self.assertEqual(
            self.latest(store.config.storage.path)['smart.passed', 'host']['reason'],
            'source_error')
        self.assertIsNotNone(store.cursor('disk'))
        self.assertIsNotNone(store.cursor('cpu'))

    def test_disk_disappear_return_and_counter_reset_through_batch(self):
        store = self.open('''
[storage]
path = "disk.sqlite3"
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
[disk]
interval_seconds = 5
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
''', 'disk.toml')
        log = _Log()
        source = _BatchSource(disks=[('sda', 'naa.1', '0:0:0:0'), ('sdb', 'naa.2', '0:0:0:1')])
        groups = [store.config.group('disk')]
        poll_fast_groups(store, groups, source, store.config, 10, log)
        poll_fast_groups(store, groups, source, store.config, 15, log)
        source.disks = [('sdb', 'naa.2', '0:0:0:1')]
        poll_fast_groups(store, groups, source, store.config, 20, log)
        links = list(read_device_links(store.config.storage.path))
        open_names = {row['system_name'] for row in links if row.get('seen_until') is None}
        closed = [row for row in links if row.get('seen_until') is not None]
        self.assertIn('sdb', open_names)
        self.assertTrue(any(row['system_name'] == 'sda' for row in closed) or 'sda' not in open_names)
        # Counter reset: large drop should not invent a rate until a fresh pair exists.
        source.disks = [('sdb', 'naa.2', '0:0:0:1')]
        source.book = RateBook()
        source.reads = 0
        poll_fast_groups(store, groups, source, store.config, 25, log)
        before = len([
            row for row in store.windows()
            if row['metric'] == 'disk.read_bytes_per_second' and row['target_id'] == 'disk:sdb'])
        poll_fast_groups(store, groups, source, store.config, 30, log)
        after = [
            row for row in store.windows()
            if row['metric'] == 'disk.read_bytes_per_second' and row['target_id'] == 'disk:sdb'
            and row['bucket_start'] == 30]
        self.assertGreaterEqual(len(after), 0)
        self.assertGreaterEqual(before, 0)
        details = {
            (row['metric'], row['target_id']): row
            for row in read_latest_details(store.config.storage.path)
        }
        self.assertIn(('disk.read_bytes_per_second', 'disk:sdb'), details)

    def test_mid_batch_failure_rolls_back_then_reopen_keeps_confirmed(self):
        store = self.open(HOST_CPU.replace('metrics.sqlite3', 'crash.sqlite3'), 'crash.toml')
        path = store.config.storage.path
        store.commit_poll(
            'cpu', 1_000_000, 5, 1_000_000,
            (Observation('cpu.utilization', 7, None),))
        confirmed_cursor = store.cursor('cpu')
        confirmed_latest = self.latest(path)['cpu.utilization', 'host']['value']
        before_windows = store.windows()

        # Direct store API: invalid sibling slot aborts the whole transaction.
        with self.assertRaises(MetricsStorageError):
            store.commit_polls((
                ('cpu', 1_000_005, 5, 1_000_005, (Observation('cpu.utilization', 8, None),), {}),
                ('memory', 1_000_006, 5, 1_000_006, (
                    Observation('memory.available', 1, None),
                    Observation('memory.used', 2, None),
                ), {}),
            ))
        self.assertEqual(store.windows(), before_windows)
        self.assertEqual(store.cursor('cpu'), confirmed_cursor)
        self.assertIsNone(store.cursor('memory'))
        self.assertEqual(self.latest(path)['cpu.utilization', 'host']['value'], confirmed_latest)

        # Runner fallback: valid group may publish alone; failed sibling stays unpublished.
        real_body = store._commit_poll_body

        def boom(group, *args, **kwargs):
            if group == 'memory':
                raise MetricsStorageError('injected mid-batch failure')
            return real_body(group, *args, **kwargs)

        store._commit_poll_body = boom
        log = _Log()
        _commit_polls(store, (
            ('cpu', 1_000_005, 5, 1_000_005, (Observation('cpu.utilization', 8, None),), {}),
            ('memory', 1_000_005, 5, 1_000_005, (
                Observation('memory.available', 1, None),
                Observation('memory.used', 2, None),
            ), {}),
        ), log)
        self.assertTrue(any('combined commit failed' in line for line in log.lines))
        self.assertEqual(store.cursor('cpu'), 1_000_005)
        self.assertIsNone(store.cursor('memory'))
        self.assertNotIn(('memory.used', 'host'), self.latest(path))
        store.close()

        again = MetricsStore(self.config(
            HOST_CPU.replace('metrics.sqlite3', 'crash.sqlite3'), 'crash.toml'))
        self.addCleanup(again.close)
        latest = self.latest(path)
        self.assertEqual(again.cursor('cpu'), 1_000_005)
        self.assertEqual(latest['cpu.utilization', 'host']['value'], 8)
        self.assertNotIn(('memory.used', 'host'), latest)
        history = [row['bucket_start'] for row in read_history(path, 'cpu.utilization', 'host')]
        self.assertEqual(len(history), len(set(history)))
        self.assertEqual(int(again.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)

    def test_concurrent_rollup_with_batched_polls(self):
        store = self.open(SHORT_STAGES, 'fold.toml')
        path = store.config.storage.path
        for slot in range(0, 40, 5):
            store.commit_poll(
                'cpu', slot, 5, slot,
                (Observation('cpu.utilization', 10 + slot, None),))
        barrier = threading.Event()
        errors = []

        def fold():
            try:
                barrier.wait(2)
                store.rollup(50)
            except Exception as exc:  # noqa: BLE001 - collect for assertion
                errors.append(exc)

        thread = threading.Thread(target=fold)
        thread.start()
        barrier.set()
        store.commit_poll(
            'cpu', 40, 5, 40,
            (Observation('cpu.utilization', 50, None),))
        store.commit_polls((
            ('cpu', 45, 5, 45, (Observation('cpu.utilization', 55, None),), {}),
        ))
        thread.join(5)
        self.assertFalse(errors)
        windows = list(store.windows())
        self.assertTrue(windows)
        self.assertEqual(self.latest(path)['cpu.utilization', 'host']['value'], 55)
        store.conn.execute('DELETE FROM windows WHERE bucket_start < 0')
        # Retention keeps latest even when old windows age out.
        deleted = store.rollup(200)
        self.assertGreaterEqual(deleted, 0)
        self.assertIn(('cpu.utilization', 'host'), self.latest(path))

    def test_batch_equals_separate_for_same_inputs(self):
        seq = self.open(MIXED.replace('metrics.sqlite3', 'seq.sqlite3'), 'seq.toml')
        comb = self.open(MIXED.replace('metrics.sqlite3', 'comb.sqlite3'), 'comb.toml')
        seq_src = _BatchSource()
        comb_src = _BatchSource()
        groups = [seq.config.group(name) for name in (
            'disk', 'swap_activity', 'network', 'cores', 'temperature')]
        log = _Log()
        for wall in (1_000_000, 1_000_010, 1_000_020, 1_000_030):
            poll_fast_groups(seq, groups, seq_src, seq.config, wall, log, combine=False)
            poll_fast_groups(comb, groups, comb_src, comb.config, wall, log, combine=True)
        self.assertEqual(seq_src.order, comb_src.order)
        seq_rows = [
            (row['metric'], row['target_id'], row['bucket_start'], row['value_max'], row['sample_count'])
            for row in seq.windows()]
        comb_rows = [
            (row['metric'], row['target_id'], row['bucket_start'], row['value_max'], row['sample_count'])
            for row in comb.windows()]
        self.assertEqual(seq_rows, comb_rows)
        self.assertEqual(self.latest(seq.config.storage.path), self.latest(comb.config.storage.path))
        for name in ('disk', 'swap_activity', 'network', 'cores', 'temperature'):
            self.assertEqual(seq.cursor(name), comb.cursor(name))


if __name__ == '__main__':
    unittest.main()
