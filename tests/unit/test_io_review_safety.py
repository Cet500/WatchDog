"""Independent safety checks for default fast-group combining.

These tests cover integrity, rollback, retry, restart, skipped slots, cursors
and hangs after combine_fast=True became the default and swap_activity joined
the same fast batch. A hung later fast read must still publish disk that was
already collected. A red result is an intentional defect signal.
"""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from watch_dog.metrics.config import SERIES_BY_GROUP, load_metrics_config
from watch_dog.metrics.extended import CounterPoll
from watch_dog.metrics.reader import read_device_links, read_history, read_latest
from watch_dog.metrics.runner import _FastBatch, poll_fast_groups, run_metrics, slot_to_sample
from watch_dog.metrics.sources import HostReading, Observation
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore
import watch_dog.metrics.runner as runner_mod


DISK_SWAP = '''
[storage]
path = "metrics.sqlite3"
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
interval_seconds = 5
[network]
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''

HOST_DISK_SWAP = DISK_SWAP.replace('[cpu]\nenabled = false\n', '[cpu]\ninterval_seconds = 5\n')

DISK_SWAP_NET = DISK_SWAP.replace('[network]\nenabled = false\n', '[network]\ninterval_seconds = 5\n')

DISK_SWAP_TEMP = DISK_SWAP.replace(
    '[temperature]\nenabled = false\n', '[temperature]\ninterval_seconds = 30\n')

DISK_SWAP_PRESSURE = DISK_SWAP + '''
[pressure]
enabled = true
interval_seconds = 5
'''

ALL_FAST = DISK_SWAP_NET.replace(
    '[temperature]\nenabled = false\n', '[temperature]\ninterval_seconds = 30\n',
).replace(
    '[cores]\nenabled = false\n', '[cores]\ninterval_seconds = 5\n',
) + '''
[pressure]
enabled = true
interval_seconds = 5
'''


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


class _Clock:
    """Model time in integer nanoseconds so 0.2 s loop sleeps land on slot edges."""

    def __init__(self, stop_after=6.0, start_wall=1_000_000.0):
        self._mono_ns = 0
        self._wall_ns = int(round(float(start_wall) * 1_000_000_000))
        self.stop_after = float(stop_after)

    def _seconds(self, nanoseconds):
        seconds, frac = divmod(nanoseconds, 1_000_000_000)
        if frac == 0:
            return float(seconds)
        return seconds + frac / 1_000_000_000

    def monotonic(self):
        return self._seconds(self._mono_ns)

    def wall(self):
        return self._seconds(self._wall_ns)

    def sleep(self, seconds, stop):
        delta = int(round(float(seconds) * 1_000_000_000))
        self._mono_ns += delta
        self._wall_ns += delta
        if self.monotonic() > self.stop_after:
            stop.set()


class _Host:
    def read(self):
        return HostReading(
            cpu_percent=11, cpu_ready=True,
            memory_total=8_000_000_000, memory_available=4_000_000_000,
            swap_total=1_000_000_000, swap_used=0)


class _FastSource:
    def __init__(self, *, block_group=None, fail_group=None, block_groups=None):
        self.order = []
        self.block_group = block_group
        self.fail_group = fail_group
        self.block_groups = tuple(block_groups or ())
        self.entered = threading.Event()
        self.release = threading.Event()
        self.entered_group = {}
        self.release_group = {}
        for name in ((block_group,) if block_group else ()) + self.block_groups:
            self.entered_group[name] = threading.Event()
            self.release_group[name] = threading.Event()
        self.disk_reads = 0
        self.swap_reads = 0

    def _maybe_block(self, group):
        if group == self.block_group:
            self.entered.set()
            self.entered_group[group].set()
            self.release.wait(5)
            return
        if group in self.release_group:
            self.entered_group[group].set()
            self.release_group[group].wait(5)

    def read_counters(self, group, config, at):
        self.order.append(group)
        self._maybe_block(group)
        if group == self.fail_group:
            raise OSError(group)
        if group == 'disk':
            self.disk_reads += 1
            point = Observation(
                'disk.read_bytes_per_second', 8, None, 'disk:sda', 'sda')
            return CounterPoll(
                (point,), {'sda': True}, (('sda', 'naa.1', '0:0:0:0', None),))
        point = Observation('net.rx_bytes_per_second', 3, None, 'nic:eth0', 'eth0')
        return CounterPoll((point,), {'eth0': True}, ())

    def read(self, group, config, at):
        self.order.append(group)
        self._maybe_block(group)
        if group == self.fail_group:
            raise OSError(group)
        if group == 'swap_activity':
            self.swap_reads += 1
            return (
                Observation('swap.in_bytes_per_second', 1, None),
                Observation('swap.out_bytes_per_second', 0, None),
            )
        if group == 'temperature':
            return (Observation('temperature.celsius', 41, None, 'temp:cpu', 'cpu'),)
        if group == 'cores':
            return (Observation('cpu.core.utilization', 6, None, 'cpu:0', '0'),)
        if group == 'pressure':
            return tuple(Observation(metric, 1.25, None) for metric in SERIES_BY_GROUP['pressure'])
        raise AssertionError(group)


class IoReviewSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        runner_mod._combined_fallback_noted = False
        self.addCleanup(lambda: setattr(runner_mod, '_combined_fallback_noted', False))

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text=DISK_SWAP, name='watch-dog-metrics.toml'):
        store = MetricsStore(self.config(text, name))
        self.addCleanup(store.close)
        return store

    def latest(self, store):
        return {
            (row['metric'], row['target_id']): row
            for row in read_latest(store.config.storage.path)
        }

    def disk_links(self, store):
        return [
            row for row in read_device_links(store.config.storage.path)
            if row['kind'] == 'disk'
        ]

    def history_starts(self, store, metric, target):
        return [
            row['bucket_start']
            for row in read_history(store.config.storage.path, metric, target)
        ]

    def poll(self, store, source, wall, groups=('disk', 'swap_activity'), combine=True):
        log = _Log()
        poll_fast_groups(
            store, [store.config.group(name) for name in groups],
            source, store.config, wall, log, combine=combine)
        return log

    def wait_cursor(self, store, group, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            slot = store.cursor(group)
            if slot is not None:
                return slot
            time.sleep(0.01)
        return store.cursor(group)

    def test_blocked_later_fast_read_publishes_already_collected_disk(self):
        """P1: a hung later fast source must not hide disk that was already collected."""
        combined = self.open(DISK_SWAP.replace('metrics.sqlite3', 'hang-on.sqlite3'), 'hang-on.toml')
        sequential = self.open(
            DISK_SWAP.replace('metrics.sqlite3', 'hang-off.sqlite3'), 'hang-off.toml')
        blocked = _FastSource(block_group='swap_activity')
        sequential_src = _FastSource(block_group='swap_activity')
        errors = []

        def run(store, source, combine):
            try:
                self.poll(store, source, 1_000_000, combine=combine)
            except Exception as exc:  # noqa: BLE001 - collect for the main thread
                errors.append(exc)

        combined_thread = threading.Thread(
            target=run, args=(combined, blocked, True), daemon=True)
        sequential_thread = threading.Thread(
            target=run, args=(sequential, sequential_src, False), daemon=True)
        combined_thread.start()
        sequential_thread.start()
        self.addCleanup(blocked.release.set)
        self.addCleanup(sequential_src.release.set)
        self.assertTrue(blocked.entered.wait(2), 'combined swap_activity read did not start')
        self.assertTrue(
            sequential_src.entered.wait(2), 'sequential swap_activity read did not start')
        self.assertEqual(blocked.disk_reads, 1)
        self.assertEqual(sequential.cursor('disk'), 1_000_000)
        self.assertEqual(
            self.latest(sequential)['disk.read_bytes_per_second', 'disk:sda']['value'], 8)
        self.assertEqual(
            self.wait_cursor(combined, 'disk'), 1_000_000,
            'combine_fast must publish disk before a later fast read returns')
        self.assertEqual(
            self.latest(combined)['disk.read_bytes_per_second', 'disk:sda']['value'], 8)
        self.assertIsNone(combined.cursor('swap_activity'))
        blocked.release.set()
        sequential_src.release.set()
        combined_thread.join(3)
        sequential_thread.join(3)
        self.assertFalse(combined_thread.is_alive())
        self.assertFalse(sequential_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(combined.cursor('disk'), 1_000_000)
        self.assertEqual(combined.cursor('swap_activity'), 1_000_000)
        self.assertEqual(
            self.history_starts(combined, 'disk.read_bytes_per_second', 'disk:sda'),
            [1_000_000])

    def test_stop_is_ignored_while_later_fast_read_blocks_the_loop(self):
        store = self.open(HOST_DISK_SWAP.replace('metrics.sqlite3', 'stop.sqlite3'), 'stop.toml')
        source = _FastSource(block_group='swap_activity')
        stop = threading.Event()
        thread = threading.Thread(
            target=run_metrics,
            kwargs={
                'config': store.config, 'stop': stop, 'host': _Host(),
                'volumes': lambda include: None, 'clock': runner_mod.SystemClock(),
                'store': store, 'extended': source, 'combine_fast': True,
                'log': _Log(), 'rollup_pause': lambda: None,
            },
            daemon=True)
        thread.start()
        self.addCleanup(source.release.set)
        self.addCleanup(stop.set)
        self.assertTrue(source.entered.wait(3), 'swap_activity read did not start')
        self.assertIsNotNone(store.cursor('cpu'))
        stop.set()
        thread.join(0.4)
        source.release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(store.cursor('disk'))
        self.assertIsNotNone(store.cursor('swap_activity'))

    def test_host_sample_is_stored_before_fast_reads_finish(self):
        store = self.open(
            HOST_DISK_SWAP.replace('metrics.sqlite3', 'host.sqlite3'), 'host.toml')
        source = _FastSource(block_group='disk')
        stop = threading.Event()
        thread = threading.Thread(
            target=run_metrics,
            kwargs={
                'config': store.config, 'stop': stop, 'host': _Host(),
                'volumes': lambda include: None, 'clock': runner_mod.SystemClock(),
                'store': store, 'extended': source, 'combine_fast': True,
                'log': _Log(), 'rollup_pause': lambda: None,
            },
            daemon=True)
        thread.start()
        self.addCleanup(source.release.set)
        self.addCleanup(stop.set)
        self.assertTrue(source.entered.wait(3), 'disk read did not start')
        self.assertIsNotNone(store.cursor('cpu'))
        self.assertEqual(self.latest(store)['cpu.utilization', 'host']['value'], 11)
        self.assertIsNone(store.cursor('disk'))
        source.release.set()
        stop.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_mid_batch_failure_rolls_back_disk_identity_and_swap_cursors(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'rollback.sqlite3'), 'rb.toml')
        path = store.config.storage.path
        self.poll(store, _FastSource(), 1_000_000)
        confirmed = {
            'disk': store.cursor('disk'),
            'swap': store.cursor('swap_activity'),
            'latest': self.latest(store)['disk.read_bytes_per_second', 'disk:sda']['value'],
            'links': self.disk_links(store),
            'windows': store.windows(),
        }
        with self.assertRaises(MetricsStorageError):
            store.commit_polls((
                ('disk', 1_000_005, 5, 1_000_005, (
                    Observation('disk.read_bytes_per_second', 9, None, 'disk:sda', 'sda'),
                ), {
                    'census_ok': True,
                    'counter_targets': {'sda': True},
                    'device_sightings': (('sda', 'naa.1', '0:0:0:0', None),),
                }),
                ('swap_activity', 1_000_006, 5, 1_000_006, (
                    Observation('swap.in_bytes_per_second', 2, None),
                    Observation('swap.out_bytes_per_second', 0, None),
                ), {}),
            ))
        self.assertEqual(store.windows(), confirmed['windows'])
        self.assertEqual(store.cursor('disk'), confirmed['disk'])
        self.assertEqual(store.cursor('swap_activity'), confirmed['swap'])
        self.assertEqual(
            self.latest(store)['disk.read_bytes_per_second', 'disk:sda']['value'],
            confirmed['latest'])
        self.assertEqual(self.disk_links(store), confirmed['links'])
        store.close()

        again = MetricsStore(self.config(
            DISK_SWAP.replace('metrics.sqlite3', 'rollback.sqlite3'), 'rb.toml'))
        self.addCleanup(again.close)
        self.assertEqual(again.cursor('disk'), 1_000_000)
        self.assertEqual(again.cursor('swap_activity'), 1_000_000)
        starts = self.history_starts(again, 'disk.read_bytes_per_second', 'disk:sda')
        self.assertEqual(starts, [1_000_000])
        self.assertEqual(len(starts), len(set(starts)))
        self.assertEqual(self.disk_links(again), confirmed['links'])
        self.assertEqual(path, again.config.storage.path)

    def test_sqlite_error_in_combined_commit_rolls_back_and_does_not_fallback(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'sqlite.sqlite3'), 'sql.toml')
        real = store._commit_poll_body

        def boom(group, *args, **kwargs):
            if group == 'swap_activity':
                raise sqlite3.OperationalError('database is locked')
            return real(group, *args, **kwargs)

        store._commit_poll_body = boom
        log = _Log()
        with self.assertRaises(sqlite3.OperationalError):
            poll_fast_groups(
                store, [store.config.group('disk'), store.config.group('swap_activity')],
                _FastSource(), store.config, 1_000_000, log, combine=True)
        self.assertIsNone(store.cursor('disk'))
        self.assertIsNone(store.cursor('swap_activity'))
        self.assertEqual(store.windows(), [])
        self.assertEqual(self.disk_links(store), [])
        self.assertFalse(any('combined commit failed' in line for line in log.lines))
        self.assertFalse(any('sample was not stored' in line for line in log.lines))

    def test_failed_store_keeps_cursors_and_same_slot_retry_publishes_the_batch(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'retry.sqlite3'), 'retry.toml')
        original_many = store.commit_polls
        original_one = store.commit_poll
        state = {'fail': True}

        def fail_many(polls):
            if state['fail']:
                raise MetricsStorageError('injected batch store failure')
            return original_many(polls)

        def fail_one(*args, **kwargs):
            if state['fail']:
                raise MetricsStorageError('injected group store failure')
            return original_one(*args, **kwargs)

        store.commit_polls = fail_many
        store.commit_poll = fail_one
        log = self.poll(store, _FastSource(), 1_000_000)
        self.assertTrue(any('combined commit failed' in line for line in log.lines))
        self.assertIsNone(store.cursor('disk'))
        self.assertIsNone(store.cursor('swap_activity'))
        self.assertEqual(store.windows(), [])
        state['fail'] = False
        store.commit_polls = original_many
        store.commit_poll = original_one
        self.poll(store, _FastSource(), 1_000_000)
        self.assertEqual(store.cursor('disk'), 1_000_000)
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        self.assertEqual(
            self.latest(store)['swap.in_bytes_per_second', 'host']['value'], 1)

    def test_runner_fallback_keeps_disk_identity_when_swap_store_fails(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'partial.sqlite3'), 'partial.toml')
        path = store.config.storage.path
        real = store._commit_poll_body

        def boom(group, *args, **kwargs):
            if group == 'swap_activity':
                raise MetricsStorageError('injected swap store failure')
            return real(group, *args, **kwargs)

        store._commit_poll_body = boom
        log = self.poll(store, _FastSource(), 1_000_000)
        self.assertTrue(any('combined commit failed' in line for line in log.lines))
        self.assertTrue(any('swap_activity sample was not stored' in line for line in log.lines))
        self.assertEqual(store.cursor('disk'), 1_000_000)
        self.assertIsNone(store.cursor('swap_activity'))
        self.assertEqual(
            self.latest(store)['disk.read_bytes_per_second', 'disk:sda']['value'], 8)
        self.assertNotIn(('swap.in_bytes_per_second', 'host'), self.latest(store))
        links = self.disk_links(store)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]['system_name'], 'sda')
        self.assertIsNone(links[0]['seen_until'])
        store.close()

        again = MetricsStore(self.config(
            DISK_SWAP.replace('metrics.sqlite3', 'partial.sqlite3'), 'partial.toml'))
        self.addCleanup(again.close)
        self.assertEqual(again.cursor('disk'), 1_000_000)
        self.assertIsNone(again.cursor('swap_activity'))
        self.assertEqual(self.disk_links(again), links)
        store = again
        self.poll(store, _FastSource(), 1_000_000)
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        self.assertEqual(
            self.history_starts(store, 'disk.read_bytes_per_second', 'disk:sda'),
            [1_000_000])
        self.assertEqual(path, store.config.storage.path)

    def test_restart_same_slot_does_not_reread_or_duplicate_fast_windows(self):
        text = DISK_SWAP.replace('metrics.sqlite3', 'restart.sqlite3')
        store = self.open(text, 'restart.toml')
        source = _FastSource()
        self.poll(store, source, 1_000_000)
        first_reads = list(source.order)
        first_windows = store.windows()
        store.close()

        again = MetricsStore(self.config(text, 'restart.toml'))
        self.addCleanup(again.close)
        self.assertIsNone(slot_to_sample(1_000_000, 5, again.cursor('disk')))
        self.assertIsNone(slot_to_sample(1_000_004, 5, again.cursor('swap_activity')))
        self.poll(again, source, 1_000_004)
        self.assertEqual(source.order, first_reads)
        self.assertEqual(again.windows(), first_windows)
        self.assertEqual(again.cursor('disk'), 1_000_000)
        self.assertEqual(again.cursor('swap_activity'), 1_000_000)
        starts = self.history_starts(again, 'swap.in_bytes_per_second', 'host')
        self.assertEqual(starts, [1_000_000])

    def test_restart_after_downtime_leaves_skipped_fast_slots_empty(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'gap.sqlite3'), 'gap.toml')
        source = _FastSource()
        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=lambda include: None,
            clock=_Clock(stop_after=0.1, start_wall=1_000_000.0), store=store,
            extended=source, combine_fast=True, log=_Log(), rollup_pause=lambda: None)
        self.assertEqual(store.cursor('disk'), 1_000_000)
        store.close()

        again = MetricsStore(self.config(
            DISK_SWAP.replace('metrics.sqlite3', 'gap.sqlite3'), 'gap.toml'))
        self.addCleanup(again.close)
        run_metrics(
            again.config, threading.Event(), host=_Host(), volumes=lambda include: None,
            clock=_Clock(stop_after=0.1, start_wall=1_000_020.0), store=again,
            extended=_FastSource(), combine_fast=True, log=_Log(), rollup_pause=lambda: None)
        disk_starts = self.history_starts(again, 'disk.read_bytes_per_second', 'disk:sda')
        swap_starts = self.history_starts(again, 'swap.in_bytes_per_second', 'host')
        self.assertEqual(disk_starts, [1_000_000, 1_000_020])
        self.assertEqual(swap_starts, [1_000_000, 1_000_020])
        self.assertEqual(again.cursor('disk'), 1_000_020)
        self.assertEqual(again.cursor('swap_activity'), 1_000_020)
        self.assertNotIn(1_000_005, disk_starts)
        self.assertNotIn(1_000_015, swap_starts)

    def test_clock_rollback_does_not_rewrite_or_advance_fast_cursors(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'clock.sqlite3'), 'clock.toml')
        source = _FastSource()
        self.poll(store, source, 1_000_000)
        first_reads = list(source.order)
        self.poll(store, source, 999_990)
        self.assertEqual(source.order, first_reads)
        self.assertEqual(store.cursor('disk'), 1_000_000)
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        self.poll(store, source, 1_000_005)
        self.assertEqual(store.cursor('disk'), 1_000_005)
        self.assertEqual(store.cursor('swap_activity'), 1_000_005)
        disk_starts = self.history_starts(store, 'disk.read_bytes_per_second', 'disk:sda')
        self.assertEqual(disk_starts, [1_000_000, 1_000_005])
        self.assertEqual(len(disk_starts), len(set(disk_starts)))
        self.assertEqual(
            self.history_starts(store, 'swap.in_bytes_per_second', 'host'),
            [1_000_000, 1_000_005])
        self.assertEqual(source.disk_reads, 2)

    def test_swap_source_error_still_stores_disk_peers_in_the_same_batch(self):
        store = self.open(
            DISK_SWAP_NET.replace('metrics.sqlite3', 'srcerr.sqlite3'), 'srcerr.toml')
        source = _FastSource(fail_group='swap_activity')
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        log = self.poll(
            store, source, 1_000_000, groups=('disk', 'swap_activity', 'network'))
        self.assertEqual(commits, [('disk', 'swap_activity', 'network')])
        latest = self.latest(store)
        self.assertEqual(latest['disk.read_bytes_per_second', 'disk:sda']['value'], 8)
        self.assertEqual(latest['net.rx_bytes_per_second', 'nic:eth0']['value'], 3)
        self.assertEqual(latest['swap.in_bytes_per_second', 'host']['reason'], 'source_error')
        self.assertEqual(store.cursor('disk'), 1_000_000)
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        self.assertEqual(store.cursor('network'), 1_000_000)
        self.assertIn('watch-dog-metrics: swap_activity sample failed', log.lines)
        self.assertEqual(len(self.disk_links(store)), 1)

    def test_default_loop_restart_keeps_swap_with_disk_and_unique_history(self):
        text = DISK_SWAP.replace('metrics.sqlite3', 'loop.sqlite3')
        store = self.open(text, 'loop.toml')
        interval = 5
        self.assertEqual(store.config.group('disk').interval_seconds, interval)
        self.assertEqual(store.config.group('swap_activity').interval_seconds, interval)
        before = [1_000_000, 1_000_005]
        after = before + [1_000_010, 1_000_015]
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        log = _Log()
        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=lambda include: None,
            clock=_Clock(stop_after=6, start_wall=1_000_000.0), store=store, log=log,
            extended=_FastSource(), rollup_pause=lambda: None)
        self.assertGreaterEqual(commits.count(('disk', 'swap_activity')), 2)
        self.assertEqual(
            self.history_starts(store, 'disk.read_bytes_per_second', 'disk:sda'), before)
        self.assertEqual(
            self.history_starts(store, 'swap.in_bytes_per_second', 'host'), before)
        disk_cursor = store.cursor('disk')
        swap_cursor = store.cursor('swap_activity')
        self.assertEqual(disk_cursor, before[-1])
        self.assertEqual(swap_cursor, before[-1])
        store.close()

        again = MetricsStore(self.config(text, 'loop.toml'))
        self.addCleanup(again.close)
        self.assertEqual(again.cursor('disk'), disk_cursor)
        self.assertEqual(again.cursor('swap_activity'), swap_cursor)
        self.assertEqual(
            self.history_starts(again, 'disk.read_bytes_per_second', 'disk:sda'), before)
        restart_commits = []
        restart_original = again.commit_polls

        def restart_wrapped(polls):
            restart_commits.append(tuple(poll[0] for poll in polls))
            return restart_original(polls)

        again.commit_polls = restart_wrapped
        run_metrics(
            again.config, threading.Event(), host=_Host(), volumes=lambda include: None,
            clock=_Clock(stop_after=6, start_wall=1_000_010.0), store=again, log=_Log(),
            extended=_FastSource(), rollup_pause=lambda: None)
        self.assertGreaterEqual(restart_commits.count(('disk', 'swap_activity')), 2)
        starts = self.history_starts(again, 'disk.read_bytes_per_second', 'disk:sda')
        swap_starts = self.history_starts(again, 'swap.in_bytes_per_second', 'host')
        self.assertEqual(starts, after)
        self.assertEqual(swap_starts, after)
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(len(starts), len(set(starts)))
        self.assertEqual(again.cursor('disk'), after[-1])
        self.assertEqual(again.cursor('swap_activity'), after[-1])

    def test_hung_temperature_and_pressure_publish_disk_before_event_release(self):
        for group, text, name in (
            ('temperature', DISK_SWAP_TEMP, 'temp-hang'),
            ('pressure', DISK_SWAP_PRESSURE, 'psi-hang'),
        ):
            store = self.open(text.replace('metrics.sqlite3', f'{name}.sqlite3'), f'{name}.toml')
            source = _FastSource(block_group=group)
            errors = []
            groups = ('disk', 'swap_activity', group)

            def run(store=store, source=source, groups=groups):
                try:
                    self.poll(store, source, 1_000_000, groups=groups)
                except Exception as exc:  # noqa: BLE001 - collect for the main thread
                    errors.append(exc)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.addCleanup(source.release.set)
            self.assertTrue(source.entered.wait(2), f'{group} read did not start')
            self.assertEqual(
                self.wait_cursor(store, 'disk'), 1_000_000,
                f'combine_fast must publish disk before {group} returns')
            self.assertEqual(store.cursor('swap_activity'), 1_000_000)
            self.assertIsNone(store.cursor(group))
            source.release.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(store.cursor(group), 999_990 if group == 'temperature' else 1_000_000)

    def test_later_hang_after_partial_publish_still_stores_ready_groups(self):
        store = self.open(ALL_FAST.replace('metrics.sqlite3', 'cascade.sqlite3'), 'cascade.toml')
        source = _FastSource(block_groups=('swap_activity', 'pressure'))
        errors = []
        groups = ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')

        def run():
            try:
                self.poll(store, source, 1_000_000, groups=groups)
            except Exception as exc:  # noqa: BLE001 - collect for the main thread
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(lambda: [event.set() for event in source.release_group.values()])
        self.assertTrue(source.entered_group['swap_activity'].wait(2), 'swap_activity did not block')
        self.assertEqual(self.wait_cursor(store, 'disk'), 1_000_000)
        self.assertIsNone(store.cursor('swap_activity'))
        source.release_group['swap_activity'].set()
        self.assertTrue(source.entered_group['pressure'].wait(2), 'pressure did not block')
        self.assertEqual(self.wait_cursor(store, 'swap_activity'), 1_000_000)
        self.assertEqual(store.cursor('network'), 1_000_000)
        self.assertEqual(store.cursor('temperature'), 999_990)
        self.assertIsNone(store.cursor('pressure'))
        source.release_group['pressure'].set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(store.cursor('pressure'), 1_000_000)
        self.assertEqual(
            self.history_starts(store, 'disk.read_bytes_per_second', 'disk:sda'),
            [1_000_000])

    def test_partial_publish_sqlite_error_is_raised_after_later_read_unblocks(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'partial-sql.sqlite3'), 'psql.toml')
        source = _FastSource(block_group='swap_activity')
        original = store.commit_poll
        attempted = threading.Event()

        def boom(*args, **kwargs):
            attempted.set()
            raise sqlite3.OperationalError('database is locked')

        store.commit_poll = boom
        errors = []

        def run():
            try:
                self.poll(store, source, 1_000_000)
            except Exception as exc:  # noqa: BLE001 - collect for the main thread
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(source.release.set)
        self.addCleanup(lambda: setattr(store, 'commit_poll', original))
        self.assertTrue(source.entered.wait(2), 'swap_activity read did not start')
        self.assertTrue(attempted.wait(2), 'partial disk publish did not start')
        self.assertIsNone(store.cursor('disk'))
        source.release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], sqlite3.OperationalError)
        self.assertIsNone(store.cursor('disk'))
        self.assertIsNone(store.cursor('swap_activity'))

    def test_partial_publish_store_error_keeps_retry_and_does_not_double_commit(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'partial-err.sqlite3'), 'perr.toml')
        source = _FastSource(block_group='swap_activity')
        original = store.commit_poll
        state = {'fail': True}

        def fail_disk(group, *args, **kwargs):
            if state['fail'] and group == 'disk':
                raise MetricsStorageError('injected disk store failure')
            return original(group, *args, **kwargs)

        store.commit_poll = fail_disk
        log = _Log()
        errors = []

        def run():
            try:
                poll_fast_groups(
                    store, [store.config.group('disk'), store.config.group('swap_activity')],
                    source, store.config, 1_000_000, log, combine=True)
            except Exception as exc:  # noqa: BLE001 - collect for the main thread
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(source.release.set)
        self.assertTrue(source.entered.wait(2), 'swap_activity read did not start')
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
                'disk sample was not stored' in line for line in log.lines):
            time.sleep(0.01)
        self.assertTrue(any('disk sample was not stored' in line for line in log.lines))
        self.assertIsNone(store.cursor('disk'))
        source.release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        state['fail'] = False
        store.commit_poll = original
        self.poll(store, _FastSource(), 1_000_000)
        self.assertEqual(store.cursor('disk'), 1_000_000)
        self.assertEqual(
            self.history_starts(store, 'disk.read_bytes_per_second', 'disk:sda'),
            [1_000_000])

    def test_healthy_fast_reads_still_commit_the_whole_batch_once(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'once.sqlite3'), 'once.toml')
        commits = []
        singles = []
        original_many = store.commit_polls
        original_one = store.commit_poll

        def wrapped_many(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original_many(polls)

        def wrapped_one(group, *args, **kwargs):
            singles.append(group)
            return original_one(group, *args, **kwargs)

        store.commit_polls = wrapped_many
        store.commit_poll = wrapped_one
        self.poll(store, _FastSource(), 1_000_000)
        self.assertEqual(commits, [('disk', 'swap_activity')])
        self.assertEqual(singles, [])
        time.sleep(0.3)
        self.assertEqual(commits, [('disk', 'swap_activity')])
        self.assertEqual(singles, [])
        self.assertEqual(
            self.history_starts(store, 'disk.read_bytes_per_second', 'disk:sda'),
            [1_000_000])

    def test_partial_publish_does_not_write_after_poll_fast_groups_returns(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'join.sqlite3'), 'join.toml')
        source = _FastSource(block_group='swap_activity')
        writes = []
        original_many = store.commit_polls
        original_one = store.commit_poll

        def wrapped_many(polls):
            writes.append(('many', tuple(poll[0] for poll in polls), threading.current_thread().name))
            return original_many(polls)

        def wrapped_one(group, *args, **kwargs):
            writes.append(('one', group, threading.current_thread().name))
            return original_one(group, *args, **kwargs)

        store.commit_polls = wrapped_many
        store.commit_poll = wrapped_one
        thread = threading.Thread(
            target=self.poll, args=(store, source, 1_000_000), daemon=True)
        thread.start()
        self.addCleanup(source.release.set)
        self.assertTrue(source.entered.wait(2), 'swap_activity read did not start')
        self.assertEqual(self.wait_cursor(store, 'disk'), 1_000_000)
        source.release.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        snapshot = list(writes)
        time.sleep(0.3)
        self.assertEqual(writes, snapshot)
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        self.assertEqual(
            [item[1] for item in writes if item[0] == 'one'],
            ['disk', 'swap_activity'])

    def test_add_rearms_timer_after_callback_while_thread_still_alive(self):
        """Timer callback can finish while Thread.is_alive is still True."""
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'rearm.sqlite3'), 'rearm.toml')
        writes = []
        published = threading.Event()
        original = store.commit_poll

        def wrapped(group, *args, **kwargs):
            writes.append(group)
            result = original(group, *args, **kwargs)
            if writes.count('swap_activity'):
                published.set()
            return result

        store.commit_poll = wrapped
        after_callback = threading.Event()
        release_thread = threading.Event()
        real_timer = threading.Timer
        timers = []

        def gated_timer(interval, function, args=None, kwargs=None):
            def wrapped_callback():
                try:
                    function()
                finally:
                    after_callback.set()
                    release_thread.wait()
            timer = real_timer(interval, wrapped_callback)
            timers.append(timer)
            return timer

        runner_mod.threading.Timer = gated_timer
        self.addCleanup(lambda: setattr(runner_mod.threading, 'Timer', real_timer))
        batch = _FastBatch(store, _Log(), 0)
        self.addCleanup(batch.abort)
        self.addCleanup(release_thread.set)
        poll = (
            'disk', 1_000_000, 5, 1_000_000,
            (Observation('disk.read_bytes_per_second', 8, None, 'disk:sda', 'sda'),),
            {'census_ok': True, 'counter_targets': {'sda': True},
             'device_sightings': (('sda', 'naa.1', '0:0:0:0', None),)},
        )
        batch.add(poll)
        self.assertTrue(after_callback.wait(2), 'timer callback did not return')
        self.assertTrue(timers[0].is_alive(), 'timer thread exited before the held window')
        self.assertEqual(store.cursor('disk'), 1_000_000)
        batch.add((
            'swap_activity', 1_000_000, 5, 1_000_000,
            (Observation('swap.in_bytes_per_second', 1, None),
             Observation('swap.out_bytes_per_second', 0, None)),
            {},
        ))
        release_thread.set()
        self.assertTrue(published.wait(2), 'second add did not arm a new timer')
        batch.finish()
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)
        self.assertEqual(writes, ['disk', 'swap_activity'])

    def test_finish_raises_saved_write_error_before_flushing_tail(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'tail.sqlite3'), 'tail.toml')
        entered = threading.Event()
        release = threading.Event()
        writes = []
        original = store.commit_poll

        def boom(group, *args, **kwargs):
            writes.append(group)
            if group == 'disk':
                entered.set()
                release.wait()
                raise sqlite3.OperationalError('database is locked')
            return original(group, *args, **kwargs)

        store.commit_poll = boom
        batch = _FastBatch(store, _Log(), 0)
        self.addCleanup(batch.abort)
        self.addCleanup(release.set)
        batch.add((
            'disk', 1_000_000, 5, 1_000_000,
            (Observation('disk.read_bytes_per_second', 8, None, 'disk:sda', 'sda'),),
            {'census_ok': True, 'counter_targets': {'sda': True},
             'device_sightings': (('sda', 'naa.1', '0:0:0:0', None),)},
        ))
        self.assertTrue(entered.wait(2), 'partial disk publish did not start')
        batch.add((
            'swap_activity', 1_000_000, 5, 1_000_000,
            (Observation('swap.in_bytes_per_second', 1, None),
             Observation('swap.out_bytes_per_second', 0, None)),
            {},
        ))
        release.set()
        with self.assertRaises(sqlite3.OperationalError):
            batch.finish()
        self.assertEqual(writes, ['disk'])
        self.assertIsNone(store.cursor('disk'))
        self.assertIsNone(store.cursor('swap_activity'))

    def test_poll_fast_groups_accepts_one_shot_group_iterable(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'iter.sqlite3'), 'iter.toml')
        groups = (store.config.group(name) for name in ('disk', 'swap_activity'))
        poll_fast_groups(store, groups, _FastSource(), store.config, 1_000_000, _Log())
        self.assertEqual(store.cursor('disk'), 1_000_000)
        self.assertEqual(store.cursor('swap_activity'), 1_000_000)


if __name__ == '__main__':
    unittest.main()
