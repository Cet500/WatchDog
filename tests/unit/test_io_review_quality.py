"""Independent checks for fast-group combine: schedule, PSI, delay, reset, rollback."""
import io
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from watch_dog.metrics.config import SERIES_BY_GROUP, load_metrics_config
from watch_dog.metrics.extended import CounterPoll
from watch_dog.metrics.rates import RateBook, disk_observations, network_observations
from watch_dog.metrics.reader import read_device_links, read_latest
from watch_dog.metrics.runner import _Job, _start_volumes, poll_fast_groups, run_metrics
from watch_dog.metrics.sources import HostReading, Observation, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore


START = 1_800_000_000

FAST_SCHEDULE = '''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 5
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
interval_seconds = 10
[cores]
interval_seconds = 5
[temperature]
interval_seconds = 30
[smart]
enabled = false
[pressure]
enabled = true
interval_seconds = 5
'''

FAST_EQUAL = FAST_SCHEDULE.replace(
    '[network]\ninterval_seconds = 10\n',
    '[network]\ninterval_seconds = 5\n',
)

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

VOLUMES_DISK = '''
[storage]
path = "metrics.sqlite3"
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 60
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
'''

HOST_AND_SLOW = '''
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
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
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
    def __init__(self, stop_after, start_wall=START):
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
    def read(self):
        return HostReading(
            cpu_percent=11.0, cpu_ready=True,
            memory_total=8_000_000_000, memory_available=4_000_000_000,
            swap_total=1_000_000_000, swap_used=0)


class _Source:
    def __init__(self, *, disk_bytes=None, block_group=None):
        self.book = RateBook()
        self.order = []
        self.reads = 0
        self.disk_bytes = disk_bytes
        self.on_pressure = None
        self.on_disk = None
        self.block_group = block_group
        self.entered = threading.Event()
        self.release = threading.Event()

    def _maybe_block(self, group):
        if group != self.block_group:
            return
        self.entered.set()
        self.release.wait(5)

    def read_counters(self, group, config, at):
        self.order.append(group)
        self.reads += 1
        self._maybe_block(group)
        if group == 'disk':
            if self.on_disk is not None:
                self.on_disk()
            raw = 1000 * self.reads if self.disk_bytes is None else self.disk_bytes(self.reads)
            devices = [('sda', {
                'read_bytes': raw,
                'write_bytes': 0,
                'read_time': 0,
                'write_time': 0,
                'read_count': self.reads,
                'write_count': 0,
                'in_flight': 0,
            })]
            points = disk_observations(self.book, devices, at)
            return CounterPoll(points, {'sda': True}, (('sda', 'naa.quality', '0:0:0:0', None),))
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
        self._maybe_block(group)
        if group == 'temperature':
            return (Observation('temperature.celsius', 41, None, 'temp:cpu', 'cpu'),)
        if group == 'cores':
            return (Observation('cpu.core.utilization', 6, None, 'cpu:0', '0'),)
        if group == 'swap_activity':
            return (
                Observation('swap.in_bytes_per_second', 0, None),
                Observation('swap.out_bytes_per_second', 1, None),
            )
        if group == 'pressure':
            if self.on_pressure is not None:
                self.on_pressure()
            return tuple(Observation(metric, 1.25, None) for metric in SERIES_BY_GROUP['pressure'])
        raise AssertionError(group)


def _fast_batches(commits):
    fast = {
        'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure',
    }
    return [item for item in commits if item and set(item) <= fast]


class IoReviewQualityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self._stderr = io.StringIO()
        muted = redirect_stderr(self._stderr)
        muted.__enter__()
        self.addCleanup(muted.__exit__, None, None, None)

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

    def trace(self, store):
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        return commits

    def snapshot(self, store):
        path = store.config.storage.path
        groups = (
            'cpu', 'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure',
        )
        return {
            'windows': store.windows(),
            'latest': [
                (row['metric'], row['target_id'], row['observed_at'], row['value'], row['reason'])
                for row in read_latest(path)
            ],
            'cursors': {name: store.cursor(name) for name in groups},
            'links': list(read_device_links(path)),
        }

    def test_run_metrics_batches_follow_due_intervals_and_keep_host_apart(self):
        store = self.open(FAST_SCHEDULE, 'sched.toml')
        commits = self.trace(store)
        source = _Source()
        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=lambda include: None,
            clock=_Clock(stop_after=31), store=store, log=_Log(), extended=source,
            combine_fast=True, rollup_pause=lambda: None)
        fast = _fast_batches(commits)
        self.assertEqual(fast[0], (
            'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure'))
        self.assertIn(('disk', 'swap_activity', 'cores', 'pressure'), fast)
        self.assertTrue(any(item == ('cpu',) for item in commits))
        self.assertFalse(any('cpu' in item and 'disk' in item for item in commits))
        later = [item for item in fast[1:] if 'temperature' not in item]
        self.assertTrue(later)
        self.assertTrue(all('swap_activity' in item and 'disk' in item for item in later))
        self.assertTrue(any('network' not in item for item in later))
        self.assertEqual(store.cursor('temperature'), START + 30)
        self.assertIn(
            ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure'),
            fast)
        self.assertEqual(store.cursor('network') % 10, 0)
        self.assertEqual(store.cursor('disk') % 5, 0)
        self.assertGreaterEqual(store.cursor('disk'), START + 30)

    def test_pressure_series_history_cursors_and_links_match_separate_commits(self):
        sequential = self.open(FAST_EQUAL.replace('metrics.sqlite3', 'seq.sqlite3'), 'seq.toml')
        combined = self.open(FAST_EQUAL.replace('metrics.sqlite3', 'comb.sqlite3'), 'comb.toml')
        seq_src = _Source()
        comb_src = _Source()
        names = ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')
        log = _Log()
        for wall in (START, START + 5, START + 10, START + 30):
            poll_fast_groups(
                sequential, [sequential.config.group(name) for name in names],
                seq_src, sequential.config, wall, log, combine=False)
            poll_fast_groups(
                combined, [combined.config.group(name) for name in names],
                comb_src, combined.config, wall, log, combine=True)
        self.assertEqual(seq_src.order, comb_src.order)
        self.assertEqual(self.snapshot(sequential), self.snapshot(combined))
        latest = self.latest(combined.config.storage.path)
        for metric in SERIES_BY_GROUP['pressure']:
            self.assertEqual(latest[metric, 'host']['value'], 1.25)
        self.assertEqual(len(SERIES_BY_GROUP['pressure']), 20)
        self.assertTrue(any(row['system_name'] == 'sda' for row in read_device_links(
            combined.config.storage.path)))

    def test_combined_reads_finish_before_any_fast_group_is_published(self):
        combined = self.open(FAST_EQUAL.replace('metrics.sqlite3', 'delay.sqlite3'), 'delay.toml')
        sequential = self.open(FAST_EQUAL.replace('metrics.sqlite3', 'early.sqlite3'), 'early.toml')
        names = ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')
        log = _Log()
        seen = {'combined': None, 'separate': None}

        comb_src = _Source()
        seq_src = _Source()
        comb_src.on_pressure = lambda: seen.__setitem__('combined', combined.cursor('disk'))
        seq_src.on_pressure = lambda: seen.__setitem__('separate', sequential.cursor('disk'))
        poll_fast_groups(
            combined, [combined.config.group(name) for name in names],
            comb_src, combined.config, START, log, combine=True)
        poll_fast_groups(
            sequential, [sequential.config.group(name) for name in names],
            seq_src, sequential.config, START, log, combine=False)
        self.assertIsNone(seen['combined'])
        self.assertEqual(seen['separate'], START)
        self.assertEqual(combined.cursor('disk'), START)
        self.assertEqual(sequential.cursor('disk'), START)

    def wait_cursor(self, store, group, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            slot = store.cursor(group)
            if slot is not None:
                return slot
            time.sleep(0.01)
        return store.cursor(group)

    def test_hung_temperature_or_pressure_publishes_disk_before_event_release(self):
        names = ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')
        for group in ('temperature', 'pressure'):
            store = self.open(
                FAST_EQUAL.replace('metrics.sqlite3', f'{group}-hang.sqlite3'),
                f'{group}-hang.toml')
            source = _Source(block_group=group)
            errors = []

            def run(store=store, source=source):
                try:
                    poll_fast_groups(
                        store, [store.config.group(name) for name in names],
                        source, store.config, START, _Log(), combine=True)
                except Exception as exc:  # noqa: BLE001 - collect for the main thread
                    errors.append(exc)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            self.addCleanup(source.release.set)
            self.assertTrue(source.entered.wait(2), f'{group} read did not start')
            self.assertEqual(
                self.wait_cursor(store, 'disk'), START,
                f'combine_fast must publish disk before {group} returns')
            self.assertEqual(store.cursor('swap_activity'), START)
            self.assertIsNone(store.cursor(group))
            source.release.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(store.cursor('disk'), START)
            self.assertIsNotNone(store.cursor(group))

    def test_host_is_stored_before_fast_reads_and_slow_jobs_start_after_them(self):
        store = self.open(HOST_AND_SLOW, 'order.toml')
        source = _Source()
        marks = {'cpu_at_disk': None, 'volumes_at_pressure': None}
        volume_calls = []

        def on_disk():
            marks['cpu_at_disk'] = store.cursor('cpu')

        def on_pressure():
            marks['volumes_at_pressure'] = list(volume_calls)

        source.on_disk = on_disk
        source.on_pressure = on_pressure

        def volumes(_include):
            volume_calls.append(True)
            return VolumeCensus(True, None, (
                VolumeInfo('fs:root', '/', ('/',), 100, None, True, holder='sda'),
            ))

        run_metrics(
            store.config, threading.Event(), host=_Host(), volumes=volumes,
            clock=_Clock(stop_after=0.05), store=store, log=_Log(), extended=source,
            combine_fast=True, rollup_pause=lambda: None)
        self.assertEqual(marks['cpu_at_disk'], START)
        self.assertEqual(marks['volumes_at_pressure'], [])
        self.assertTrue(volume_calls)
        self.assertEqual(store.cursor('cpu'), START)
        self.assertEqual(store.cursor('pressure'), START)

    def test_blocked_volume_job_does_not_hold_fast_publication(self):
        store = self.open(VOLUMES_DISK, 'vol.toml')
        entered = threading.Event()
        release = threading.Event()

        def volumes(_include):
            entered.set()
            release.wait(2)
            return VolumeCensus(True, None, (
                VolumeInfo('fs:root', '/', ('/',), 50, None, True, holder='sda'),
            ))

        job = _Job()
        self.assertTrue(_start_volumes(
            job, store, store.config, START, START, volumes, _Log()))
        self.assertTrue(entered.wait(1))
        source = _Source()
        poll_fast_groups(
            store, [store.config.group('disk')], source, store.config, START, _Log())
        self.assertEqual(store.cursor('disk'), START)
        self.assertIsNone(store.cursor('volumes'))
        self.assertTrue(job.busy())
        release.set()
        job.join(2)
        self.assertFalse(job.busy())
        self.assertEqual(store.cursor('volumes'), START)

    def test_disk_counter_reset_does_not_invent_a_rate_in_the_combined_batch(self):
        store = self.open(DISK_SWAP, 'reset.toml')
        source = _Source()
        groups = [store.config.group('disk'), store.config.group('swap_activity')]
        log = _Log()
        poll_fast_groups(store, groups, source, store.config, START, log)
        poll_fast_groups(store, groups, source, store.config, START + 5, log)
        rates_before = [
            row for row in store.windows()
            if row['metric'] == 'disk.read_bytes_per_second' and row['target_id'] == 'disk:sda']
        self.assertEqual(len(rates_before), 1)
        self.assertEqual(rates_before[0]['bucket_start'], START + 5)
        source.disk_bytes = lambda reads: 10
        poll_fast_groups(store, groups, source, store.config, START + 10, log)
        reset_windows = [
            row for row in store.windows()
            if row['metric'] == 'disk.read_bytes_per_second'
            and row['target_id'] == 'disk:sda' and row['bucket_start'] == START + 10]
        self.assertEqual(reset_windows, [])
        latest = self.latest(store.config.storage.path)
        self.assertEqual(latest['disk.read_bytes_per_second', 'disk:sda']['reason'], 'unavailable')
        self.assertIsNone(latest['disk.read_bytes_per_second', 'disk:sda']['value'])
        self.assertEqual(store.cursor('swap_activity'), START + 10)
        poll_fast_groups(store, groups, source, store.config, START + 15, log)
        recovered = [
            row for row in store.windows()
            if row['metric'] == 'disk.read_bytes_per_second'
            and row['target_id'] == 'disk:sda' and row['bucket_start'] == START + 15]
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]['value_max'], 0.0)

    def test_failed_fast_batch_rolls_back_identity_and_reopen_keeps_prior_slot(self):
        store = self.open(DISK_SWAP.replace('metrics.sqlite3', 'crash.sqlite3'), 'crash.toml')
        path = store.config.storage.path
        source = _Source()
        groups = [store.config.group('disk'), store.config.group('swap_activity')]
        poll_fast_groups(store, groups, source, store.config, START, _Log())
        confirmed = self.snapshot(store)
        with self.assertRaises(MetricsStorageError):
            store.commit_polls((
                ('disk', START + 5, 5, START + 5, (
                    Observation('disk.in_flight', 1, None, 'disk:sda', 'sda'),
                ), {
                    'counter_targets': {'sda': True},
                    'device_sightings': (('sda', 'naa.quality', '0:0:0:0', None),),
                }),
                ('swap_activity', START + 6, 5, START + 6, (
                    Observation('swap.in_bytes_per_second', 0, None),
                    Observation('swap.out_bytes_per_second', 0, None),
                ), {}),
            ))
        self.assertEqual(self.snapshot(store), confirmed)
        store.close()
        again = MetricsStore(self.config(
            DISK_SWAP.replace('metrics.sqlite3', 'crash.sqlite3'), 'crash.toml'))
        self.addCleanup(again.close)
        self.assertEqual(again.cursor('disk'), START)
        self.assertEqual(again.cursor('swap_activity'), START)
        self.assertEqual(self.snapshot(again)['links'], confirmed['links'])
        second = self.latest(path)
        self.assertIn(('swap.out_bytes_per_second', 'host'), second)
        self.assertEqual(int(again.conn.execute('PRAGMA synchronous').fetchone()[0]), 2)

    def test_shared_observed_at_and_temperature_slot_alignment(self):
        store = self.open(FAST_EQUAL.replace('metrics.sqlite3', 'stamp.sqlite3'), 'stamp.toml')
        source = _Source()
        names = ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')
        wall = START + 0.9
        poll_fast_groups(
            store, [store.config.group(name) for name in names],
            source, store.config, wall, _Log(), combine=True)
        latest = self.latest(store.config.storage.path)
        observed = {
            latest['disk.in_flight', 'disk:sda']['observed_at'],
            latest['swap.out_bytes_per_second', 'host']['observed_at'],
            latest['cpu.core.utilization', 'cpu:0']['observed_at'],
            latest['temperature.celsius', 'temp:cpu']['observed_at'],
            latest['pressure.cpu.some.avg10', 'host']['observed_at'],
        }
        # metrics_latest_v1.observed_at is UTC text; the stored stamp is int(wall).
        observed_unix = int(wall)
        observed_utc = datetime.fromtimestamp(observed_unix, timezone.utc).strftime(
            '%Y-%m-%dT%H:%M:%SZ')
        self.assertEqual(observed, {observed_utc})
        stored = {
            row[0] for row in store.conn.execute(
                '''SELECT observed_at FROM latest WHERE
                   (metric, target_id) IN (
                       ('disk.in_flight', 'disk:sda'),
                       ('swap.out_bytes_per_second', 'host'),
                       ('cpu.core.utilization', 'cpu:0'),
                       ('temperature.celsius', 'temp:cpu'),
                       ('pressure.cpu.some.avg10', 'host'))''')
        }
        self.assertEqual(stored, {observed_unix})
        self.assertEqual(store.cursor('disk'), observed_unix // 5 * 5)
        self.assertEqual(store.cursor('temperature'), observed_unix // 30 * 30)
        self.assertEqual(store.cursor('pressure'), observed_unix // 5 * 5)
        self.assertEqual(store.cursor('disk'), START)
        self.assertEqual(store.cursor('temperature'), START)
        self.assertEqual(store.cursor('pressure'), START)

    def test_cli_main_passes_combine_fast_true_by_default(self):
        from watch_dog.metrics.__main__ import main

        config_path = self.root / 'cli.toml'
        config_path.write_text(FAST_EQUAL, encoding='utf-8')
        store = MagicMock()
        store.__enter__.return_value = store
        store.__exit__.return_value = False
        with patch('watch_dog.metrics.__main__.require_psutil'), \
                patch('watch_dog.metrics.__main__.MetricsStore', return_value=store), \
                patch('watch_dog.metrics.__main__.run_metrics') as run, \
                patch('watch_dog.metrics.__main__.PsutilHost'), \
                patch('watch_dog.metrics.__main__.SystemClock'), \
                patch('watch_dog.metrics.__main__.signal.signal'):
            code = main(['run', '--config', str(config_path)])
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertIs(run.call_args.kwargs['combine_fast'], True)


if __name__ == '__main__':
    unittest.main()
