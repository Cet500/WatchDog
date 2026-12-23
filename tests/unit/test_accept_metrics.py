"""Acceptance checks for metrics runner fallback, fast-tick combine and leftover branches."""
import builtins
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import CounterPoll, SmartPoll
from watch_dog.metrics.rates import RateBook, disk_observations, network_observations
from watch_dog.metrics.reader import read_history, read_latest, read_latest_details
from watch_dog.metrics.runner import (
    _Job, _commit_polls, _extended_errors, _poll_extended, _poll_host, _safe_rollup,
    _start_smart, _start_volumes, poll_fast_groups, run_metrics, slot_to_sample,
)
from watch_dog.metrics.sources import HostReading, Observation, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore
import watch_dog.metrics.config as config_mod
import watch_dog.metrics.runner as runner_mod


_RUNNER_IMPORTS = (
    '_Job', '_commit_polls', '_extended_errors', '_poll_extended', '_poll_host',
    '_safe_rollup', '_start_smart', '_start_volumes', 'poll_fast_groups',
    'run_metrics', 'slot_to_sample',
)
_ISOLATED_RUNNER_NAME = 'watch_dog.metrics._isolated_runner_import_check'


def _runner_source_path():
    path = Path(runner_mod.__file__)
    if path.suffix == '.pyc':
        path = path.with_suffix('.py')
    return path


def _exec_runner_source(groups, source, source_path):
    """Execute runner.py in a private namespace with a substituted config import."""
    fake_config = ModuleType('watch_dog.metrics._isolated_config_import_check')
    fake_config.GROUPS = groups
    fake_config.SERIES_BY_GROUP = config_mod.SERIES_BY_GROUP
    fake_config.effective_stages = config_mod.effective_stages
    real_import = builtins.__import__

    def isolated_import(name, globals=None, locals=None, fromlist=(), level=0):
        if (level == 1 and name == 'config') or name == 'watch_dog.metrics.config':
            return fake_config
        return real_import(name, globals, locals, fromlist, level)

    isolated_builtins = dict(vars(builtins))
    isolated_builtins['__import__'] = isolated_import
    namespace = {
        '__name__': _ISOLATED_RUNNER_NAME,
        '__package__': 'watch_dog.metrics',
        '__file__': str(source_path),
        '__builtins__': isolated_builtins,
    }
    exec(compile(source, str(source_path), 'exec'), namespace)
    return namespace


CPU_ONLY = '''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''

CPU_MEMORY = '''
[storage]
path = "metrics.sqlite3"
[cpu]
interval_seconds = 10
[memory]
interval_seconds = 10
[swap]
enabled = false
[volumes]
enabled = false
'''

FAST = '''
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
interval_seconds = 5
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

FAST_NO_SWAP = FAST.replace('[swap_activity]\ninterval_seconds = 5\n', '[swap_activity]\nenabled = false\n')

DISK_NET = '''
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
enabled = false
[network]
interval_seconds = 5
[cores]
enabled = false
[temperature]
enabled = false
[smart]
enabled = false
'''

SMART = '''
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
interval_seconds = 3600
'''

VOLUMES = '''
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

PRESSURE = '''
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
    def __init__(self, stop_after=6):
        self.mono = 0.0
        self.now = 1_000_000.0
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


class AcceptMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        runner_mod._combined_fallback_noted = False
        self.addCleanup(lambda: setattr(runner_mod, '_combined_fallback_noted', False))
        self._original_groups = config_mod.GROUPS
        self._original_runner = runner_mod
        self._original_runner_groups = runner_mod.GROUPS
        self._original_sys_runner = sys.modules['watch_dog.metrics.runner']
        self._original_sys_config = sys.modules['watch_dog.metrics.config']
        self._original_import = builtins.__import__
        self._original_runner_objects = {
            name: getattr(runner_mod, name) for name in _RUNNER_IMPORTS
        }
        self._original_test_objects = {name: globals()[name] for name in _RUNNER_IMPORTS}

    def tearDown(self):
        self.assertIs(config_mod.GROUPS, self._original_groups)
        self.assertIs(runner_mod, self._original_runner)
        self.assertIs(sys.modules['watch_dog.metrics.runner'], self._original_sys_runner)
        self.assertIs(sys.modules['watch_dog.metrics.config'], self._original_sys_config)
        self.assertIs(runner_mod.GROUPS, self._original_runner_groups)
        self.assertIs(runner_mod.GROUPS, self._original_groups)
        self.assertIs(builtins.__import__, self._original_import)
        self.assertNotIn(_ISOLATED_RUNNER_NAME, sys.modules)
        self.assertNotIn('watch_dog.metrics._isolated_config_import_check', sys.modules)
        self.assertNotIn('mystery', config_mod.GROUPS)
        for name in _RUNNER_IMPORTS:
            self.assertIs(getattr(runner_mod, name), self._original_runner_objects[name])
            self.assertIs(globals()[name], self._original_test_objects[name])

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text=CPU_ONLY, name='watch-dog-metrics.toml'):
        store = MetricsStore(self.config(text, name))
        self.addCleanup(store.close)
        return store

    def latest_map(self, store):
        return {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}

    def test_combined_fallback_logs_once_without_private_details(self):
        log = _Log()
        secret = str(self.root / 'secret-metrics.sqlite3')
        stored = []

        class Store:
            def commit_polls(self, polls):
                raise MetricsStorageError(f'cannot write {secret}')

            def commit_poll(self, group, slot, interval, observed_at, observations, **options):
                stored.append(group)
                if group == 'memory':
                    raise MetricsStorageError(f'memory failed at {secret}')

        polls = (
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),), {}),
            ('memory', 1000, 10, 1000, (Observation('memory.used', 6, None),), {}),
        )
        _commit_polls(Store(), polls, log)
        _commit_polls(Store(), polls, log)
        self.assertEqual(stored, ['cpu', 'memory', 'cpu', 'memory'])
        fallback = [line for line in log.lines if 'combined commit failed' in line]
        self.assertEqual(len(fallback), 1)
        self.assertIn('cpu,memory', fallback[0])
        self.assertIn('storing groups separately', fallback[0])
        joined = '\n'.join(log.lines)
        self.assertNotIn(secret, joined)
        self.assertNotIn('cannot write', joined)
        self.assertNotIn('memory failed', joined)
        self.assertEqual(sum('cpu sample was not stored' in line for line in log.lines), 0)
        self.assertEqual(sum('memory sample was not stored' in line for line in log.lines), 2)

    def test_combined_success_resets_fallback_notice_and_skips_single_polls(self):
        log = _Log()
        calls = {'many': 0, 'one': 0}

        class Store:
            def __init__(self):
                self.fail = True

            def commit_polls(self, polls):
                calls['many'] += 1
                if self.fail:
                    raise MetricsStorageError('busy')

            def commit_poll(self, *args, **kwargs):
                calls['one'] += 1

        store = Store()
        polls = (
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 1, None),), {}),
            ('memory', 1000, 10, 1000, (Observation('memory.used', 2, None),), {}),
        )
        _commit_polls(store, polls, log)
        store.fail = False
        _commit_polls(store, polls, log)
        store.fail = True
        _commit_polls(store, polls, log)
        self.assertEqual(calls['many'], 3)
        self.assertEqual(calls['one'], 4)
        self.assertEqual(sum('combined commit failed' in line for line in log.lines), 2)
        _commit_polls(store, (), log)
        _commit_polls(store, polls[:1], log)
        self.assertEqual(calls['one'], 5)

    def test_store_without_commit_polls_keeps_independent_attempts(self):
        log = _Log()
        stored = []

        class Store:
            def commit_poll(self, group, *args, **kwargs):
                stored.append(group)
                if group == 'cpu':
                    raise MetricsStorageError('cpu')

        polls = (
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 1, None),), {}),
            ('memory', 1000, 10, 1000, (Observation('memory.used', 2, None),), {}),
        )
        _commit_polls(Store(), polls, log)
        self.assertEqual(stored, ['cpu', 'memory'])
        self.assertEqual(log.lines, ['watch-dog-metrics: cpu sample was not stored'])

    def test_real_fallback_keeps_valid_group_and_audit_wording(self):
        store = self.open(CPU_MEMORY)
        log = _Log()
        polls = (
            ('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 11, None),), {}),
            ('memory', 1001, 10, 1001, (
                Observation('memory.available', 4, None),
                Observation('memory.used', 6, None),
            ), {}),
        )
        _commit_polls(store, polls, log)
        latest = self.latest_map(store)
        self.assertEqual(latest['cpu.utilization', 'host']['value'], 11)
        self.assertNotIn(('memory.available', 'host'), latest)
        self.assertEqual(store.cursor('cpu'), 1000)
        self.assertIsNone(store.cursor('memory'))
        self.assertTrue(any('memory sample was not stored' in line for line in log.lines))
        self.assertTrue(any('combined commit failed for cpu,memory' in line for line in log.lines))

    def test_poll_host_stores_due_groups(self):
        store = self.open()
        log = _Log()
        host = SimpleNamespace(read=lambda: HostReading(cpu_percent=9, cpu_ready=True))
        _poll_host(store, (store.config.group('cpu'),), host, 1000, log)
        self.assertEqual(self.latest_map(store)['cpu.utilization', 'host']['value'], 9)
        _poll_host(store, (store.config.group('cpu'),), host, 1000, log)
        self.assertEqual(store.cursor('cpu'), 1000)

    def test_network_and_temperature_errors_use_safe_placeholders(self):
        store = self.open(FAST_NO_SWAP)
        log = _Log()

        class Extended:
            def read(self, group, config, at):
                raise OSError('sensor')

        _poll_extended(store, store.config.group('network'), Extended(), store.config, 1_000_000, log)
        _poll_extended(store, store.config.group('temperature'), Extended(), store.config, 1_000_020, log)
        latest = self.latest_map(store)
        self.assertEqual(latest['net.group.rx_bytes_per_second', 'net-group:external']['reason'], 'source_error')
        self.assertEqual(latest['temperature.max_celsius', 'host']['reason'], 'source_error')
        self.assertEqual(_extended_errors('temperature'), ())
        self.assertTrue(_extended_errors('network'))
        self.assertIn('watch-dog-metrics: network sample failed', log.lines)
        self.assertIn('watch-dog-metrics: temperature sample failed', log.lines)

    def test_disk_counter_options_survive_a_failed_census(self):
        store = self.open(DISK_NET)
        log = _Log()

        class Extended:
            def read_counters(self, group, config, at):
                if group == 'disk':
                    raise OSError('disk')
                return CounterPoll(
                    (Observation('net.rx_bytes_per_second', 3, None, 'nic:eth0', 'eth0'),),
                    {'eth0': True}, ())

        _poll_extended(store, store.config.group('disk'), Extended(), store.config, 15, log)
        latest = self.latest_map(store)
        self.assertEqual(latest['disk.read_bytes_per_second', 'host']['reason'], 'source_error')
        _poll_extended(store, store.config.group('network'), Extended(), store.config, 15, log)
        self.assertEqual(self.latest_map(store)['net.rx_bytes_per_second', 'nic:eth0']['value'], 3)

    def test_smart_failure_permission_and_store_error_are_logged(self):
        store = self.open(SMART)
        log = _Log()

        class Failing:
            def read_smart(self):
                raise OSError('smartctl')

        job = _Job()
        self.assertTrue(_start_smart(job, store, store.config, 0, 0, Failing(), log))
        job.join(2)
        self.assertIn('watch-dog-metrics: smart sample failed', log.lines)
        self.assertEqual(self.latest_map(store)['smart.passed', 'host']['reason'], 'source_error')

        class Denied:
            def read(self, group, config, at):
                return (Observation('smart.passed', None, 'permission_denied', 'smart:/dev/sda', '/dev/sda'),)

        log.lines.clear()
        job = _Job()
        self.assertTrue(_start_smart(job, store, store.config, 3600, 3600, Denied(), log))
        job.join(2)
        self.assertIn('watch-dog-metrics: smart permission_denied on 1 device(s)', log.lines)

        class BrokenStore:
            def commit_poll(self, *args, **kwargs):
                raise MetricsStorageError('locked')

        class Ok:
            def read_smart(self):
                return SmartPoll((Observation('smart.passed', 1, None, 'host', 'smartctl'),), None)

        log.lines.clear()
        job = _Job()
        self.assertTrue(_start_smart(job, BrokenStore(), store.config, 7200, 7200, Ok(), log))
        job.join(2)
        self.assertIn('watch-dog-metrics: smart sample was not stored', log.lines)

    def test_volume_success_failure_and_store_error(self):
        store = self.open(VOLUMES)
        log = _Log()

        def census(_include):
            return VolumeCensus(True, None, (
                VolumeInfo('fs:disk', '/', ('/',), 10, None, True, holder='sda'),
            ))

        job = _Job()
        self.assertTrue(_start_volumes(job, store, store.config, 0, 0, census, log))
        job.join(2)
        latest = self.latest_map(store)
        self.assertEqual(latest['volume.free', 'fs:disk']['value'], 10)
        self.assertEqual(store.cursor('volumes'), 0)

        def boom(_include):
            raise OSError('mounts')

        log.lines.clear()
        job = _Job()
        self.assertTrue(_start_volumes(job, store, store.config, 60, 60, boom, log))
        job.join(2)
        self.assertIn('watch-dog-metrics: volume enumeration failed', log.lines)
        self.assertEqual(self.latest_map(store)['volume.free', 'fs:disk']['reason'], 'enumeration_failed')

        class Broken:
            def volume_memory(self):
                return ()

            def mount_memory(self):
                return ()

            def commit_poll(self, *args, **kwargs):
                raise MetricsStorageError('full')

        log.lines.clear()
        job = _Job()
        self.assertTrue(_start_volumes(job, Broken(), store.config, 120, 120, census, log))
        job.join(2)
        self.assertIn('watch-dog-metrics: volume sample was not stored', log.lines)

        class NoMounts:
            def volume_memory(self):
                return store.volume_memory()

            def commit_poll(self, *args, **kwargs):
                raise MetricsStorageError('full')

        log.lines.clear()
        job = _Job()
        self.assertTrue(_start_volumes(job, NoMounts(), store.config, 180, 180, census, log))
        job.join(2)
        self.assertIn('watch-dog-metrics: volume sample was not stored', log.lines)

    def test_rollup_failure_and_busy_job(self):
        log = _Log()

        class Store:
            def rollup(self, now):
                raise RuntimeError('rollup')

        class Clock:
            def wall(self):
                return 10

        _safe_rollup(Store(), Clock(), log, None)
        self.assertEqual(log.lines, ['watch-dog-metrics: rollup failed'])
        log.lines.clear()
        _safe_rollup(Store(), Clock(), log, lambda: None)
        self.assertEqual(log.lines, ['watch-dog-metrics: rollup failed'])
        hold = threading.Event()
        job = _Job()
        self.assertTrue(job.start(hold.wait))
        self.assertTrue(job.busy())
        self.assertFalse(job.start(lambda: None))
        hold.set()
        job.join(2)
        self.assertFalse(job.busy())
        job.join(0)

    def test_zz_unknown_group_is_rejected_at_import(self):
        original = config_mod.GROUPS
        source_path = _runner_source_path()
        source = source_path.read_text(encoding='utf-8')
        fallback_before = runner_mod._combined_fallback_noted
        mystery_groups = tuple(original) + ('mystery',)

        accepted = _exec_runner_source(original, source, source_path)
        self.assertEqual(set(accepted['GROUPS']), set(original))
        self.assertIs(accepted['GROUPS'], original)

        with self.assertRaises(RuntimeError) as raised:
            _exec_runner_source(mystery_groups, source, source_path)
        self.assertIs(type(raised.exception), RuntimeError)
        self.assertEqual(str(raised.exception), 'a metrics group has no poll path')

        self.assertIs(config_mod.GROUPS, original)
        self.assertIs(runner_mod.GROUPS, original)
        self.assertEqual(set(runner_mod.GROUPS), set(original))
        self.assertIs(runner_mod, self._original_runner)
        self.assertIs(sys.modules['watch_dog.metrics.runner'], self._original_runner)
        self.assertIs(sys.modules['watch_dog.metrics.config'], config_mod)
        self.assertIs(builtins.__import__, self._original_import)
        self.assertNotIn(_ISOLATED_RUNNER_NAME, sys.modules)
        self.assertNotIn('watch_dog.metrics._isolated_config_import_check', sys.modules)
        self.assertNotIn('mystery', config_mod.GROUPS)
        self.assertEqual(runner_mod._combined_fallback_noted, fallback_before)
        for name in _RUNNER_IMPORTS:
            self.assertIs(getattr(runner_mod, name), self._original_runner_objects[name])
            self.assertIs(globals()[name], self._original_test_objects[name])

    def test_fast_combine_keeps_counter_order_and_can_be_reverted(self):
        sequential = self.open(DISK_NET, 'seq.toml')
        combined = self.open(DISK_NET.replace('metrics.sqlite3', 'combined.sqlite3'), 'comb.toml')
        seq_src = _RateSource()
        comb_src = _RateSource()
        log = _Log()
        groups_seq = [sequential.config.group(name) for name in ('disk', 'network')]
        groups_comb = [combined.config.group(name) for name in ('disk', 'network')]
        reads = []

        class Guard:
            def __init__(self, inner, source):
                self.inner = inner
                self.source = source
                self.during_read = False

            def cursor(self, group):
                return self.inner.cursor(group)

            def commit_poll(self, *args, **kwargs):
                if self.source.reading:
                    self.during_read = True
                return self.inner.commit_poll(*args, **kwargs)

            def commit_polls(self, polls):
                if self.source.reading:
                    self.during_read = True
                reads.append(tuple(poll[0] for poll in polls))
                return self.inner.commit_polls(polls)

        guarded = Guard(combined, comb_src)
        for wall in (10, 15):
            poll_fast_groups(sequential, groups_seq, seq_src, sequential.config, wall, log, combine=False)
            poll_fast_groups(guarded, groups_comb, comb_src, combined.config, wall, log, combine=True)
        self.assertFalse(guarded.during_read)
        self.assertEqual(reads, [('disk', 'network'), ('disk', 'network')])
        self.assertEqual(seq_src.order, comb_src.order)
        self.assertEqual(
            [(row['metric'], row['target_id'], row['bucket_start'], row['value_max'])
             for row in sequential.windows()],
            [(row['metric'], row['target_id'], row['bucket_start'], row['value_max'])
             for row in combined.windows()])
        self.assertEqual(sequential.cursor('disk'), combined.cursor('disk'))
        self.assertEqual(sequential.cursor('network'), combined.cursor('network'))
        latest_seq = self.latest_map(sequential)
        latest_comb = self.latest_map(combined)
        self.assertEqual(
            latest_seq['disk.read_bytes_per_second', 'disk:sda']['observed_at'],
            latest_comb['disk.read_bytes_per_second', 'disk:sda']['observed_at'])
        self.assertEqual(
            [row['max'] for row in read_history(
                sequential.config.storage.path, 'disk.read_bytes_per_second', 'disk:sda')],
            [row['max'] for row in read_history(
                combined.config.storage.path, 'disk.read_bytes_per_second', 'disk:sda')])

    def test_fast_combine_skips_same_slot_and_batches_swap_with_peers(self):
        store = self.open(FAST)
        log = _Log()
        source = _FastSource()
        groups = [store.config.group(name) for name in (
            'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')]
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        poll_fast_groups(store, groups, source, store.config, 1_000_000, log)
        self.assertEqual(source.order, [
            'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure'])
        self.assertEqual(commits, [(
            'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')])
        first_cursors = {name: store.cursor(name) for name in (
            'disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')}
        poll_fast_groups(store, groups, source, store.config, 1_000_000, log)
        self.assertEqual(source.order.count('disk'), 1)
        self.assertEqual(
            {name: store.cursor(name) for name in first_cursors}, first_cursors)
        self.assertEqual(store.cursor('temperature'), 999_990)
        poll_fast_groups(
            store, [store.config.group('volumes')], source, store.config, 1_000_005, log)
        self.assertNotIn('volumes', source.order)

    def test_combine_fast_loop_does_not_start_slow_sources_or_change_restart_cursor(self):
        config = self.config(PRESSURE.replace('[volumes]\nenabled = false\n', '[volumes]\ninterval_seconds = 60\n'))
        store = MetricsStore(config)
        self.addCleanup(store.close)
        calls = []
        volume_calls = []

        class Extended:
            def read(self, group, config, at):
                calls.append(group)
                from watch_dog.metrics.config import SERIES_BY_GROUP
                return tuple(Observation(metric, 1.0, None) for metric in SERIES_BY_GROUP['pressure'])

        def volumes(_include):
            volume_calls.append(True)
            return VolumeCensus(True, None, ())

        run_metrics(
            config, threading.Event(), host=HostReading, volumes=volumes,
            clock=_Clock(), store=store, extended=Extended(), combine_fast=True)
        self.assertGreaterEqual(calls.count('pressure'), 1)
        self.assertTrue(volume_calls)
        cursor = store.cursor('pressure')
        store.close()
        again = MetricsStore(config)
        self.addCleanup(again.close)
        self.assertEqual(again.cursor('pressure'), cursor)
        self.assertIsNone(slot_to_sample(cursor, 5, again.cursor('pressure')))

    def test_default_loop_batches_due_fast_groups(self):
        config = self.config(DISK_NET)
        store = MetricsStore(config)
        self.addCleanup(store.close)
        source = _RateSource()
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        run_metrics(
            config, threading.Event(), host=HostReading, volumes=lambda include: None,
            clock=_Clock(), store=store, extended=source)
        self.assertTrue(commits)
        self.assertTrue(any(item == ('disk', 'network') for item in commits))

    def test_opt_out_loop_still_polls_fast_groups_separately(self):
        config = self.config(DISK_NET.replace('metrics.sqlite3', 'separate.sqlite3'), 'separate.toml')
        store = MetricsStore(config)
        self.addCleanup(store.close)
        source = _RateSource()
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        run_metrics(
            config, threading.Event(), host=HostReading, volumes=lambda include: None,
            clock=_Clock(), store=store, extended=source, combine_fast=False)
        self.assertTrue(commits)
        self.assertTrue(all(len(item) == 1 for item in commits))

    def test_combine_fast_loop_batches_due_disk_and_network(self):
        config = self.config(DISK_NET.replace('metrics.sqlite3', 'loop.sqlite3'), 'loop.toml')
        store = MetricsStore(config)
        self.addCleanup(store.close)
        source = _RateSource()
        commits = []
        original = store.commit_polls

        def wrapped(polls):
            commits.append(tuple(poll[0] for poll in polls))
            return original(polls)

        store.commit_polls = wrapped
        run_metrics(
            config, threading.Event(), host=HostReading, volumes=lambda include: None,
            clock=_Clock(), store=store, extended=source, combine_fast=True)
        self.assertTrue(any(item == ('disk', 'network') for item in commits))
        self.assertEqual(source.order[:2], ['disk', 'network'])

    def test_entry_point_enables_combine_fast(self):
        import inspect
        from watch_dog.metrics import __main__ as metrics_main
        source = inspect.getsource(metrics_main.main)
        self.assertIn('combine_fast=True', source)
        self.assertEqual(
            inspect.signature(run_metrics).parameters['combine_fast'].default, True)


class _RateSource:
    def __init__(self):
        self.book = RateBook()
        self.order = []
        self.reads = 0
        self.reading = False

    def read_counters(self, group, config, at):
        self.reading = True
        try:
            self.order.append(group)
            self.reads += 1
            if group == 'disk':
                devices = [('sda', {
                    'read_bytes': 1000 * self.reads,
                    'write_bytes': 0,
                    'read_time': 0,
                    'write_time': 0,
                    'read_count': self.reads,
                    'write_count': 0,
                })]
                points = disk_observations(self.book, devices, at)
                return CounterPoll(points, {'sda': True}, (('sda', None, None, None),))
            devices = [('eth0', {
                'rx_bytes': 100 * self.reads,
                'tx_bytes': 0,
                'rx_errors': 0,
                'tx_errors': 0,
            })]
            points = network_observations(self.book, devices, at, ('eth0',))
            return CounterPoll(points, {'eth0': True}, ())
        finally:
            self.reading = False

    def read(self, group, config, at):
        raise AssertionError(group)


class _SqliteConnProxy:
    """Stand-in for sqlite3.Connection: commit/execute are read-only on the real object."""

    def __init__(self, conn):
        object.__setattr__(self, '_conn', conn)
        object.__setattr__(self, '_overrides', {})

    def __getattr__(self, name):
        overrides = object.__getattribute__(self, '_overrides')
        if name in overrides:
            return overrides[name]
        return getattr(object.__getattribute__(self, '_conn'), name)

    def __setattr__(self, name, value):
        if name in ('_conn', '_overrides'):
            object.__setattr__(self, name, value)
            return
        if name in ('commit', 'execute'):
            object.__getattribute__(self, '_overrides')[name] = value
            return
        setattr(object.__getattribute__(self, '_conn'), name, value)


class _FastSource:
    def __init__(self):
        self.order = []

    def read_counters(self, group, config, at):
        self.order.append(group)
        if group == 'disk':
            return CounterPoll(
                (Observation('disk.read_bytes_per_second', 1, None, 'disk:sda', 'sda'),),
                {'sda': True}, ())
        return CounterPoll(
            (Observation('net.rx_bytes_per_second', 1, None, 'nic:eth0', 'eth0'),),
            {'eth0': True}, ())

    def read(self, group, config, at):
        from watch_dog.metrics.config import SERIES_BY_GROUP
        self.order.append(group)
        if group == 'temperature':
            return (Observation('temperature.celsius', 30, None, 'temp:cpu', 'cpu'),)
        if group == 'cores':
            return (Observation('cpu.core.utilization', 4, None, 'cpu:0', '0'),)
        if group == 'swap_activity':
            return (Observation('swap.in_bytes_per_second', 0, None),)
        return tuple(Observation(metric, 1.0, None) for metric in SERIES_BY_GROUP[group])


class StorageBranchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, text=CPU_ONLY):
        store = MetricsStore(self.config(text))
        self.addCleanup(store.close)
        return store

    def test_unreadable_paths_and_foreign_files_are_rejected(self):
        blocker = self.root / 'not-dir'
        blocker.write_text('x', encoding='utf-8')
        nested = CPU_ONLY.replace('metrics.sqlite3', str(blocker / 'metrics.sqlite3').replace('\\', '/'))
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(nested, 'nested.toml'))
        directory = self.root / 'as-dir'
        directory.mkdir()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(CPU_ONLY.replace('metrics.sqlite3', 'as-dir'), 'dir.toml'))
        garbage = self.root / 'garbage.sqlite3'
        garbage.write_bytes(b'not sqlite')
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(CPU_ONLY.replace('metrics.sqlite3', 'garbage.sqlite3'), 'g.toml'))
        foreign = self.root / 'foreign.sqlite3'
        conn = sqlite3.connect(foreign)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', 'other')")
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(CPU_ONLY.replace('metrics.sqlite3', 'foreign.sqlite3'), 'f.toml'))
        service = self.root / 'service.sqlite3'
        conn = sqlite3.connect(service)
        conn.execute('CREATE TABLE intervals(id INTEGER)')
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(CPU_ONLY.replace('metrics.sqlite3', 'service.sqlite3'), 's.toml'))
        unsupported = self.root / 'unsupported.sqlite3'
        conn = sqlite3.connect(unsupported)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', 'watch-dog-metrics')")
        conn.execute("INSERT INTO metadata VALUES ('schema_version', '0')")
        conn.commit()
        conn.close()
        with self.assertRaises(MetricsStorageError):
            MetricsStore(self.config(CPU_ONLY.replace('metrics.sqlite3', 'unsupported.sqlite3'), 'u.toml'))

    def test_mount_memory_reads_volume_id_and_survives_bad_details(self):
        store = self.open(VOLUMES)
        store.commit_poll(
            'volumes', 0, 60, 0,
            (Observation('volume.mount_rw', 1, None, 'mount:/', '/', ('/',), {'volume_id': 'fs:disk'}),))
        remembered = store.mount_memory()
        self.assertEqual(remembered[0].volume_id, 'fs:disk')
        store.conn.execute("UPDATE latest SET details='{' WHERE metric='volume.mount_rw'")
        store.conn.commit()
        self.assertIsNone(store.mount_memory()[0].volume_id)
        store.conn.execute("UPDATE latest SET details='[]' WHERE metric='volume.mount_rw'")
        store.conn.commit()
        self.assertIsNone(store.mount_memory()[0].volume_id)

    def test_series_interval_can_change_before_windows_exist(self):
        store = self.open()
        store.close()
        changed = self.config(CPU_ONLY.replace('interval_seconds = 10', 'interval_seconds = 5'), 'changed.toml')
        again = MetricsStore(changed)
        self.addCleanup(again.close)
        again.commit_poll('cpu', 5, 5, 5, (Observation('cpu.utilization', 3, None),))
        self.assertEqual(again.windows()[0]['bucket_seconds'], 5)

    def test_missing_and_unavailable_counter_targets_are_reconciled(self):
        store = self.open(DISK_NET)
        metric = 'disk.read_bytes_per_second'
        store.commit_poll(
            'disk', 10, 5, 10, (Observation(metric, 4, None, 'disk:sda', 'sda'),),
            counter_targets={'sda': True})
        store.commit_poll('disk', 15, 5, 15, (), census_ok=False, counter_targets={'sda': True})
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest[metric, 'disk:sda']['reason'], 'source_error')
        store.commit_poll('disk', 20, 5, 20, (), counter_targets={'sda': True})
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest[metric, 'disk:sda']['reason'], 'unavailable')
        store.commit_poll('disk', 25, 5, 25, (), counter_targets={})
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest[metric, 'disk:sda']['reason'], 'missing')

    def test_smart_baselines_cover_repeat_decrease_and_missing_link(self):
        store = self.open(SMART)
        target = 'smart:/dev/sda'
        first = (
            Observation('smart.passed', 1, None, target, '/dev/sda'),
            Observation('smart.reallocated', 5, None, target, '/dev/sda'),
        )
        store.commit_poll('smart', 0, 3600, 0, first, smart_targets=frozenset({target}))
        store.commit_poll(
            'smart', 3600, 3600, 3600,
            (
                Observation('smart.passed', 1, None, target, '/dev/sda'),
                Observation('smart.reallocated', 6, None, target, '/dev/sda'),
            ),
            smart_targets=frozenset({target}))
        store.commit_poll(
            'smart', 7200, 3600, 7200,
            (
                Observation('smart.passed', 1, None, target, '/dev/sda'),
                Observation('smart.reallocated', 1, None, target, '/dev/sda'),
            ),
            smart_targets=frozenset({target}))
        details = {
            (row['metric'], row['target_id']): row
            for row in read_latest_details(store.config.storage.path)
        }
        self.assertEqual(details['smart.reallocated', target]['metadata']['baseline_reason'], 'decrease')
        orphan = 'smart:/dev/sdb'
        store.commit_poll(
            'smart', 10800, 3600, 10800,
            (Observation('smart.reallocated', 2, None, orphan, '/dev/sdb'),),
            smart_targets=frozenset({target}))
        store.commit_poll(
            'smart', 14400, 3600, 14400, (), census_ok=False, smart_targets=frozenset())
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest['smart.passed', target]['reason'], 'source_error')
        store.commit_poll(
            'smart', 18000, 3600, 18000,
            (Observation('smart.passed', 1, None, target, '/dev/sda'),),
            smart_targets=frozenset({target}))
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest['smart.reallocated', target]['reason'], 'unavailable')
        store.commit_poll(
            'smart', 21600, 3600, 21600,
            (Observation('smart.passed', None, 'source_error', 'host', 'smartctl'),),
            census_ok=False, smart_targets=frozenset())
        store.commit_poll(
            'smart', 25200, 3600, 25200,
            (Observation('smart.passed', 1, None, target, '/dev/sda'),),
            smart_targets=frozenset({target}))
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest['smart.passed', 'host']['reason'], 'excluded')

    def test_interval_mismatch_identical_latest_and_closed_profile(self):
        store = self.open()
        store.commit_poll('cpu', 1000, 10, 1000, (Observation('cpu.utilization', 3, None),))
        store.commit_poll('cpu', 1010, 10, 1010, (Observation('cpu.utilization', 3, None),))
        store.commit_poll('cpu', 1010, 10, 1010, (Observation('cpu.utilization', 3, None),))
        with self.assertRaises(MetricsStorageError):
            store.commit_poll('cpu', 1020, 5, 1020, (Observation('cpu.utilization', 4, None),))
        store.conn.execute("DELETE FROM series WHERE metric='cpu.utilization'")
        store.conn.commit()
        self.assertFalse(store._range_closed('cpu.utilization', 'host', 0, 10))

    def test_rollup_stops_on_cutoff_empty_group_and_existing_parent(self):
        text = '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 10
[[storage.stages]]
start_age_seconds = 100
bucket_seconds = 20
[cpu]
interval_seconds = 10
[memory]
enabled = false
[swap]
enabled = false
[volumes]
enabled = false
'''
        store = self.open(text)
        store.insert_window('cpu.utilization', 'host', 0, 10, 1, 1, 1, 1)
        store.insert_window('cpu.utilization', 'host', 10, 10, 2, 2, 2, 1)
        self.assertEqual(store.rollup(20), 0)
        store.insert_window('cpu.utilization', 'host', 0, 20, 1, 2, 3, 2)
        published = store.rollup(120)
        self.assertGreaterEqual(published, 1)
        self.assertFalse(any(
            row['bucket_seconds'] == 10 and row['bucket_start'] in (0, 10) for row in store.windows()))

    def test_finished_volume_rows_are_retired_after_windows_leave(self):
        store = self.open(VOLUMES)
        store.commit_poll(
            'volumes', 0, 60, 0,
            (
                Observation('volume.free', 10, None, 'fs:old', '/old', ('/old',)),
                Observation('volume.available', 1, None, 'fs:old', '/old', ('/old',)),
                Observation('volume.inodes_free', 3, None, 'fs:old', '/old', ('/old',)),
            ),
            volume_placements=(('fs:old', ('/old',), None),))
        store.commit_poll(
            'volumes', 60, 60, 60,
            (
                Observation('volume.free', 0, 'missing', 'fs:old', '/old', ('/old',)),
                Observation('volume.available', 0, 'missing', 'fs:old', '/old', ('/old',)),
            ))
        store.conn.execute("DELETE FROM windows WHERE target_id='fs:old'")
        store.conn.commit()
        store.commit_poll('volumes', 120, 60, 120, ())
        latest = {(row['metric'], row['target_id']): row for row in read_latest(store.config.storage.path)}
        self.assertNotIn(('volume.free', 'fs:old'), latest)

    def test_identity_sync_repairs_duplicates_and_bad_blocked_keys(self):
        store = self.open(DISK_NET.replace('[network]\nenabled = false\n', '[volumes]\ninterval_seconds = 5\n[network]\nenabled = false\n'))
        store.commit_poll(
            'disk', 10, 5, 10, (),
            device_sightings=(('sda', 'naa.1', '0:0:0:0', None),))
        store.conn.execute(
            '''INSERT INTO device_bindings(
                   device_key, source, system_name, connection, seen_from, confirmed_at,
                   seen_until, reliable, boundary, span_id)
               SELECT device_key, source, system_name, connection, seen_from, confirmed_at,
                      seen_until, reliable, boundary, span_id FROM device_bindings''')
        store.conn.commit()
        store.commit_poll(
            'disk', 15, 5, 15, (),
            device_sightings=(('sda', 'naa.1', '0:0:0:0', None),))
        store.conn.execute(
            '''INSERT INTO metadata(key, value) VALUES('identity_blocked', '{')
               ON CONFLICT(key) DO UPDATE SET value=excluded.value''')
        store.conn.commit()
        self.assertEqual(store._blocked_keys(), frozenset())
        store.conn.execute("UPDATE metadata SET value='{}' WHERE key='identity_blocked'")
        store.conn.commit()
        self.assertEqual(store._blocked_keys(), frozenset())
        store.conn.execute(
            '''INSERT INTO device_smart(
                   series_target, device_key, source, system_name, connection,
                   seen_from, confirmed_at, seen_until, reliable, boundary, span_id)
               VALUES('smart:/dev/sda', 'naa.1', 'wwid', 'sda', '0:0:0:0', 10, 10, NULL, 1, 0, 'span')''')
        store.conn.execute(
            '''INSERT INTO device_smart(
                   series_target, device_key, source, system_name, connection,
                   seen_from, confirmed_at, seen_until, reliable, boundary, span_id)
               VALUES('smart:/dev/sda', 'naa.1', 'wwid', 'sda', '0:0:0:0', 10, 10, NULL, 1, 0, 'span')''')
        store.conn.commit()
        store.commit_poll(
            'disk', 20, 5, 20, (),
            device_sightings=(('sda', 'naa.1', '0:0:0:0', None),))
        store.conn.execute("DELETE FROM metadata WHERE key='product_id'")
        store.conn.commit()
        with self.assertRaises(MetricsStorageError):
            store._meta('product_id')

    def test_transaction_error_paths_and_identical_volume_identity(self):
        store = self.open(VOLUMES)
        store.commit_poll(
            'volumes', 0, 60, 0,
            (Observation('volume.free', 10, None, 'fs:disk', '/', ('/',)),),
            volume_placements=(('fs:disk', ('/',), None),))
        store.commit_poll(
            'volumes', 60, 60, 60,
            (Observation('volume.free', 10, None, 'fs:disk', '/', ('/',)),),
            volume_placements=(('fs:disk', ('/',), None),))

        def boom():
            raise sqlite3.Error('nope')

        real_conn = store.conn
        store.conn = _SqliteConnProxy(real_conn)
        try:
            original_commit = store.conn.commit
            store.conn.commit = boom
            try:
                store._tx(lambda: None)
            finally:
                store.conn.commit = original_commit
            original_execute = store.conn.execute

            def execute(sql, *args):
                if sql == 'ROLLBACK':
                    raise sqlite3.Error('rollback')
                return original_execute(sql, *args)

            store.conn.execute = execute
            try:
                with self.assertRaises(RuntimeError):
                    store._tx(lambda: (_ for _ in ()).throw(RuntimeError('work')))
            finally:
                store.conn.execute = original_execute
        finally:
            store.conn = real_conn
        store.close()


if __name__ == '__main__':
    unittest.main()
