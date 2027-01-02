"""Metrics collector diagnostics on synthetic clocks and temporary stores."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sqlite3
import sys
import tempfile
import threading
import unittest

from watch_dog import __version__
from watch_dog.diagnostics import Diagnostics, read_diagnostics, snapshot_path
from watch_dog.metrics.config import SERIES_BY_GROUP, load_metrics_config
from watch_dog.metrics.runner import run_metrics
from watch_dog.metrics.sources import HostReading, Observation, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore
import watch_dog
import watch_dog.diagnostics as diag


START = 1_700_000_000
OFF = (
    'cpu', 'memory', 'swap', 'volumes', 'disk', 'swap_activity',
    'network', 'cores', 'temperature', 'smart', 'pressure',
)
UTC = timezone.utc
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
WRITE_NAMES = ('commit_poll', 'commit_polls', 'rollup')
IMPORTED = (
    'watch_dog',
    'watch_dog.diagnostics',
    'watch_dog.metrics',
    'watch_dog.metrics.runner',
    'watch_dog.metrics.storage',
)


class _Log:
    def __init__(self):
        self.lines = []

    def line(self, text):
        self.lines.append(text)


class _Clock:
    def __init__(self, stop_after, start_wall=START, jump_at=None, jump_by=0.0):
        self.mono = 0.0
        self.now = float(start_wall)
        self.stop_after = stop_after
        self.jump_at = jump_at
        self.jump_by = jump_by
        self.slept = 0.0
        self._jumped = False
        self.on_sleep = None

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        step = seconds
        if (not self._jumped and self.jump_at is not None
                and self.mono + 1e-12 >= self.jump_at):
            step = self.jump_by
            self._jumped = True
        self.mono += step
        self.now += step
        self.slept += step
        if self.on_sleep is not None:
            self.on_sleep(step)
        if self.mono + 1e-12 >= self.stop_after:
            stop.set()


class _Host:
    def __init__(self, clock=None, cost=0.0, error=None, on_read=None):
        self.clock = clock
        self.cost = cost
        self.error = error
        self.on_read = on_read
        self.reads = 0

    def read(self):
        self.reads += 1
        if self.clock is not None and self.cost:
            self.clock.mono += self.cost
            self.clock.now += self.cost
        if self.on_read is not None:
            self.on_read()
        if self.error is not None:
            raise self.error
        return HostReading(
            cpu_percent=12.5, cpu_ready=True, memory_total=100, memory_available=40,
            swap_total=10, swap_used=1)


class _IdleExtended:
    def bind_clock(self, _clock):
        return None

    def read(self, group, _config, _at):
        if group == 'pressure':
            return tuple(Observation(metric, 1.0, None) for metric in SERIES_BY_GROUP['pressure'])
        if group == 'smart':
            return (Observation('smart.passed', 1.0, None, 'host', 'smartctl'),)
        return ()

    def read_smart(self):
        poll = SimpleNamespace()
        poll.observations = (Observation('smart.passed', 1.0, None, 'host', 'smartctl'),)
        poll.targets = frozenset({'host'})
        return poll


class _DummyStore:
    def __init__(self, path=None):
        self.path = path
        self.config = SimpleNamespace(storage=SimpleNamespace(path=path))
        self.commits = []

    def cursor(self, _group):
        return None

    def commit_poll(self, group, slot, interval, observed_at, observations, **_options):
        self.commits.append(group)

    def commit_polls(self, polls):
        for poll in polls:
            self.commits.append(poll[0])

    def rollup(self, _now):
        return None


class _OpenStoreWrapper:
    def __init__(self, store):
        self._inner = store
        self.config = store.config

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _toml(path, enabled):
    lines = ['[storage]', f'path = "{path}"']
    for name in OFF:
        spec = enabled.get(name)
        lines.append(f'[{name}]')
        if spec is None:
            lines.append('enabled = false')
        else:
            lines.append('enabled = true')
            lines.append(f'interval_seconds = {spec}')
    return '\n'.join(lines) + '\n'


def _unused_volumes(_include):
    raise AssertionError('volumes are disabled')


def _census(_include):
    return VolumeCensus(True, None, (VolumeInfo('vol-a', 'vol-a', ('/mnt/a',), 4096, None, True),))


def _instance_writes(store):
    return {name: name in store.__dict__ for name in WRITE_NAMES}


class MetricsDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, name, enabled):
        path = self.root / f'{name}.toml'
        db = self.root / f'{name}.sqlite3'
        path.write_text(_toml(db.as_posix(), enabled), encoding='utf-8')
        return load_metrics_config(path)

    def open_store(self, name, enabled):
        store = MetricsStore(self.config(name, enabled))
        self.addCleanup(store.close)
        return store

    def run_with_config(self, config, store, clock, **kwargs):
        stop = kwargs.get('stop') or threading.Event()
        original_sleep = clock.sleep

        def sleep(seconds, event):
            original_sleep(seconds, event)
            after = kwargs.get('after_sleep')
            if after is not None:
                after()
            if event.is_set():
                stop.set()

        clock.sleep = sleep
        run_metrics(
            config, stop, host=kwargs.get('host') or _Host(),
            volumes=kwargs.get('volumes') or _unused_volumes,
            clock=clock, store=store, log=kwargs.get('log') or _Log(),
            extended=kwargs.get('extended') or _IdleExtended(),
            combine_fast=kwargs.get('combine_fast', True),
            rollup_pause=kwargs.get('rollup_pause') or (lambda: None))

    def cpu_windows(self, store):
        return [row for row in store.windows() if row['metric'] == 'cpu.utilization']

    def test_real_writer_publishes_sidecar_and_counts_useful_cycles(self):
        store = self.open_store('cycles', {'cpu': 5})
        clock = _Clock(stop_after=11)
        host = _Host()
        self.run_with_config(store.config, store, clock, host=host)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertTrue(snapshot_path(store.config.storage.path).is_file())
        self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
        self.assertEqual(payload['collector'], 'metrics')
        self.assertEqual(payload['state'], 'stopped')
        self.assertEqual(payload['cycles'], 3)
        self.assertEqual(payload['skipped_intervals'], 0)
        self.assertEqual(payload['write_errors'], 0)
        self.assertGreaterEqual(host.reads, 3)
        self.assertIsNotNone(payload['writer'])
        self.assertEqual(payload['writer']['version'], __version__)
        self.assertGreaterEqual(store.cursor('cpu'), START)
        self.assertTrue(self.cpu_windows(store))

    def test_idle_wakeups_are_not_cycles_and_duration_excludes_sleep(self):
        store = self.open_store('idle', {'cpu': 5})
        clock = _Clock(stop_after=6)
        host = _Host(clock=clock, cost=0.04)
        self.run_with_config(store.config, store, clock, host=host)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['cycles'], 2)
        self.assertGreater(clock.slept, 1.0)
        self.assertGreaterEqual(host.reads, 2)
        self.assertGreaterEqual(payload['duration_ms']['last'], 40.0)
        self.assertLess(payload['duration_ms']['max'], 200.0)
        self.assertLess(payload['duration_ms']['mean'], 200.0)

    def test_dummy_store_is_not_wrapped_and_creates_no_sidecar(self):
        db = self.root / 'dummy.sqlite3'
        dummy = _DummyStore(db)
        seen = []

        def on_read():
            seen.append(_instance_writes(dummy))

        config = self.config('dummy-cfg', {'cpu': 5})
        clock = _Clock(stop_after=1)
        self.run_with_config(config, dummy, clock, host=_Host(on_read=on_read))
        self.assertTrue(dummy.commits)
        self.assertTrue(seen)
        for flags in seen:
            self.assertEqual(flags, {'commit_poll': False, 'commit_polls': False, 'rollup': False})
        self.assertEqual(_instance_writes(dummy), {
            'commit_poll': False, 'commit_polls': False, 'rollup': False})
        dummy.commit_poll('cpu', START, 5, START, ())
        self.assertEqual(dummy.commits[-1], 'cpu')
        self.assertFalse(db.exists())
        self.assertFalse(snapshot_path(db).exists())

    def test_closed_store_and_missing_lock_create_no_sidecar(self):
        store = self.open_store('closed', {'cpu': 5})
        path = store.config.storage.path
        store.close()
        dummy = _DummyStore(path)
        dummy.conn = None
        dummy.config = store.config
        clock = _Clock(stop_after=0.3)
        self.run_with_config(store.config, dummy, clock, host=_Host())
        self.assertTrue(dummy.commits)
        self.assertFalse(snapshot_path(path).exists())

    def test_live_store_methods_stay_unpatched_during_and_after_run(self):
        store = self.open_store('plain', {'cpu': 5})
        seen = []

        def on_read():
            seen.append(_instance_writes(store))

        clock = _Clock(stop_after=1)
        self.run_with_config(store.config, store, clock, host=_Host(on_read=on_read))
        self.assertTrue(seen)
        for flags in seen:
            self.assertEqual(flags, {'commit_poll': False, 'commit_polls': False, 'rollup': False})
        self.assertEqual(_instance_writes(store), {
            'commit_poll': False, 'commit_polls': False, 'rollup': False})
        store.commit_poll(
            'cpu', START + 50, 5, START + 50, (Observation('cpu.utilization', 3.0, None),))
        self.assertEqual(store.cursor('cpu'), START + 50)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(payload['cycles'], 1)
        self.assertEqual(payload['write_errors'], 0)

    def test_version_load_before_epoch_is_not_counted_as_skip(self):
        store = self.open_store('epoch', {'cpu': 5})
        clock = _Clock(stop_after=1)
        original = Diagnostics.__enter__

        def enter(diag_obj):
            clock.mono += 20.0
            clock.now += 20.0
            return original(diag_obj)

        with patch.object(Diagnostics, '__enter__', enter):
            self.run_with_config(store.config, store, clock, host=_Host())
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['skipped_intervals'], 0)
        self.assertGreaterEqual(payload['cycles'], 1)

    def test_skipped_intervals_count_full_overdue_periods(self):
        store = self.open_store('skip', {'cpu': 5, 'memory': 10})
        clock = _Clock(stop_after=22, jump_at=0.2, jump_by=21.0)
        self.run_with_config(store.config, store, clock, host=_Host())
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(payload['cycles'], 2)
        # After the first pass, cpu is due at 5 and memory at 10. A 21 s jump
        # lands near 21.2: cpu missed three full periods, memory one.
        self.assertEqual(payload['skipped_intervals'], 4)

    def test_source_failure_and_occupied_slot_are_not_write_errors(self):
        store = self.open_store('source', {'cpu': 5})
        store.commit_poll(
            'cpu', START, 5, START, (Observation('cpu.utilization', 1.0, None),))
        clock = _Clock(stop_after=6)
        host = _Host(error=RuntimeError('sensor down'))
        self.run_with_config(store.config, store, clock, host=host)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['write_errors'], 0)
        self.assertGreaterEqual(payload['cycles'], 1)
        self.assertTrue(self.cpu_windows(store))

    def test_commit_poll_errors_are_counted_once_despite_nested_commit_polls(self):
        store = self.open_store('nested', {'cpu': 5})
        original = store.commit_polls
        calls = {'n': 0}

        def failing(polls):
            calls['n'] += 1
            raise MetricsStorageError('synthetic nested write')

        store.commit_polls = failing
        self.addCleanup(setattr, store, 'commit_polls', original)
        clock = _Clock(stop_after=1)
        self.run_with_config(store.config, store, clock, host=_Host())
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(calls['n'], 1)
        self.assertEqual(payload['write_errors'], calls['n'])
        self.assertIs(store.commit_polls, failing)

    def test_combined_commit_and_fallback_errors_are_both_counted(self):
        store = self.open_store('fallback', {'disk': 5, 'pressure': 5})
        original_many = store.commit_polls
        original_one = store.commit_poll
        many_fail = {'n': 0}
        one_fail = {'n': 0}

        def fail_many(polls):
            if len(polls) > 1:
                many_fail['n'] += 1
                raise MetricsStorageError('combined')
            return original_many(polls)

        def fail_one(group, slot, interval, observed_at, observations, **options):
            one_fail['n'] += 1
            raise MetricsStorageError('fallback')

        store.commit_polls = fail_many
        store.commit_poll = fail_one
        self.addCleanup(setattr, store, 'commit_polls', original_many)
        self.addCleanup(setattr, store, 'commit_poll', original_one)
        clock = _Clock(stop_after=1)
        self.run_with_config(
            store.config, store, clock, host=_Host(), combine_fast=True)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(many_fail['n'], 1)
        self.assertGreaterEqual(one_fail['n'], 1)
        self.assertEqual(payload['write_errors'], many_fail['n'] + one_fail['n'])
        self.assertIs(store.commit_polls, fail_many)
        self.assertIs(store.commit_poll, fail_one)

    def test_separate_fast_commits_still_count_write_errors(self):
        store = self.open_store('split', {'disk': 5, 'pressure': 5})
        original = store.commit_poll
        fails = {'n': 0}

        def fail_one(group, slot, interval, observed_at, observations, **options):
            fails['n'] += 1
            raise MetricsStorageError('separate write')

        store.commit_poll = fail_one
        self.addCleanup(setattr, store, 'commit_poll', original)
        clock = _Clock(stop_after=1)
        self.run_with_config(
            store.config, store, clock, host=_Host(), combine_fast=False)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(fails['n'], 1)
        self.assertEqual(payload['write_errors'], fails['n'])

    def test_rollup_and_background_slow_poll_write_errors(self):
        store = self.open_store('slow', {'cpu': 5, 'volumes': 5, 'smart': 5})
        original_commit = store.commit_poll
        original_rollup = store.rollup
        errors = {'slow': 0, 'rollup': 0}

        def commit(group, slot, interval, observed_at, observations, **options):
            if group in ('volumes', 'smart'):
                errors['slow'] += 1
                raise MetricsStorageError('slow write')
            return original_commit(
                group, slot, interval, observed_at, observations, **options)

        def rollup(now, **kwargs):
            errors['rollup'] += 1
            raise MetricsStorageError('rollup write')

        store.commit_poll = commit
        store.rollup = rollup
        self.addCleanup(setattr, store, 'commit_poll', original_commit)
        self.addCleanup(setattr, store, 'rollup', original_rollup)
        clock = _Clock(stop_after=1)
        self.run_with_config(
            store.config, store, clock, host=_Host(), volumes=_census)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(errors['slow'], 1)
        self.assertGreaterEqual(errors['rollup'], 1)
        self.assertEqual(payload['write_errors'], errors['slow'] + errors['rollup'])

    def test_sqlite_errors_on_slow_poll_and_rollup_are_counted(self):
        store = self.open_store('sqlite', {'cpu': 5, 'smart': 5})
        original_commit = store.commit_poll
        original_rollup = store.rollup
        errors = {'slow': 0, 'rollup': 0}

        def commit(group, slot, interval, observed_at, observations, **options):
            if group == 'smart':
                errors['slow'] += 1
                raise sqlite3.OperationalError('disk I/O error')
            return original_commit(
                group, slot, interval, observed_at, observations, **options)

        def rollup(now, **kwargs):
            errors['rollup'] += 1
            raise sqlite3.OperationalError('database is locked')

        store.commit_poll = commit
        store.rollup = rollup
        self.addCleanup(setattr, store, 'commit_poll', original_commit)
        self.addCleanup(setattr, store, 'rollup', original_rollup)
        clock = _Clock(stop_after=1)
        self.run_with_config(store.config, store, clock, host=_Host())
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertGreaterEqual(errors['slow'], 1)
        self.assertGreaterEqual(errors['rollup'], 1)
        self.assertEqual(payload['write_errors'], errors['slow'] + errors['rollup'])
        self.assertTrue(self.cpu_windows(store))

    def test_repeated_synthetic_samples_keep_observation_rhythm(self):
        store = self.open_store('repeat', {'cpu': 5})
        clock = _Clock(stop_after=11)
        host = _Host()
        self.run_with_config(store.config, store, clock, host=host)
        rows = self.cpu_windows(store)
        self.assertEqual([row['bucket_start'] for row in rows], [START, START + 5, START + 10])
        self.assertEqual([row['value_max'] for row in rows], [12.5, 12.5, 12.5])
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['cycles'], 3)

    def test_heartbeat_keeps_rare_polls_fresh(self):
        store = self.open_store('rare', {'smart': 3600})
        clock = _Clock(stop_after=200)
        diag_clock = SimpleNamespace(now=NOW, mono=1000.0)

        def utc():
            return diag_clock.now

        def mono():
            return diag_clock.mono

        def on_sleep(step):
            diag_clock.now = diag_clock.now + timedelta(seconds=step)
            diag_clock.mono += step

        clock.on_sleep = on_sleep
        seen = {}

        def after_sleep():
            if clock.mono >= 190 and 'mid' not in seen:
                seen['mid'] = read_diagnostics(store.config.storage.path, 'metrics')

        fake_time = SimpleNamespace(monotonic=mono)
        with patch.object(diag, 'utc_now', utc), patch.object(diag, 'time', fake_time):
            self.run_with_config(
                store.config, store, clock, host=_Host(), after_sleep=after_sleep)
        self.assertIn('mid', seen)
        self.assertEqual(seen['mid']['state'], 'fresh')
        self.assertEqual(seen['mid']['cycles'], 1)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['state'], 'stopped')
        self.assertEqual(payload['cycles'], 1)

    def test_wrapper_of_open_writer_still_publishes(self):
        inner = self.open_store('wrap', {'cpu': 5})
        clock = _Clock(stop_after=1)
        self.run_with_config(inner.config, _OpenStoreWrapper(inner), clock, host=_Host())
        payload = read_diagnostics(inner.config.storage.path, 'metrics')
        self.assertEqual(payload['collector'], 'metrics')
        self.assertGreaterEqual(payload['cycles'], 1)
        self.assertEqual(payload['writer']['version'], __version__)

    def test_sidecar_directory_does_not_stop_collection(self):
        store = self.open_store('osdir', {'cpu': 5})
        path = snapshot_path(store.config.storage.path)
        path.mkdir()
        clock = _Clock(stop_after=6)
        self.run_with_config(store.config, store, clock, host=_Host())
        self.assertTrue(path.is_dir())
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['state'], 'invalid')
        self.assertGreaterEqual(store.cursor('cpu'), START)
        self.assertTrue(self.cpu_windows(store))

    def test_sidecar_replace_oserror_does_not_stop_collection(self):
        store = self.open_store('osreplace', {'cpu': 5})
        clock = _Clock(stop_after=6)

        def boom(*_args, **_kwargs):
            raise OSError('synthetic replace failure')

        with patch('watch_dog.diagnostics.os.replace', boom):
            self.run_with_config(store.config, store, clock, host=_Host())
        self.assertGreaterEqual(store.cursor('cpu'), START)
        self.assertTrue(self.cpu_windows(store))
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertIn(payload['state'], ('missing', 'invalid', 'fresh', 'stale', 'stopped'))

    def test_collector_exception_publishes_error_state(self):
        store = self.open_store('crash', {'cpu': 5})
        clock = _Clock(stop_after=6)
        original_sleep = clock.sleep

        def sleep(seconds, stop):
            original_sleep(seconds, stop)
            raise RuntimeError('clock failed')

        clock.sleep = sleep
        with self.assertRaises(RuntimeError):
            run_metrics(
                store.config, threading.Event(), host=_Host(), volumes=_unused_volumes,
                clock=clock, store=store, log=_Log(), extended=_IdleExtended(),
                rollup_pause=lambda: None)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['state'], 'error')
        self.assertGreaterEqual(payload['cycles'], 1)

    def test_concurrent_sidecar_reads_see_consistent_payload(self):
        store = self.open_store('race', {'cpu': 5})
        started = threading.Event()
        release = threading.Event()
        seen = []
        errors = []

        def on_read():
            started.set()
            if not release.wait(2):
                raise AssertionError('reader did not finish')

        def reader():
            try:
                if not started.wait(2):
                    raise AssertionError('collector did not start')
                for _ in range(8):
                    seen.append(read_diagnostics(store.config.storage.path, 'metrics'))
            except Exception as exc:
                errors.append(exc)
            finally:
                release.set()

        worker = threading.Thread(target=reader)
        worker.start()
        self.addCleanup(worker.join, 2)
        clock = _Clock(stop_after=6)
        self.run_with_config(store.config, store, clock, host=_Host(on_read=on_read))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(seen)
        for payload in seen:
            self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
            self.assertEqual(payload['collector'], 'metrics')
            self.assertIn(payload['state'], ('missing', 'fresh', 'stale', 'stopped', 'invalid'))
        final = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(final['state'], 'stopped')
        self.assertGreaterEqual(final['cycles'], 1)

    def test_busy_volume_and_smart_jobs_count_skipped_periods_once(self):
        store = self.open_store('busy', {'volumes': 5, 'smart': 5})
        volume_hold = threading.Event()
        smart_hold = threading.Event()
        volume_entered = threading.Event()
        smart_entered = threading.Event()
        seen = {}

        def census(_include):
            volume_entered.set()
            volume_hold.wait(2)
            return _census(_include)

        class HeldSmart(_IdleExtended):
            def read_smart(self):
                smart_entered.set()
                smart_hold.wait(2)
                return super().read_smart()

        clock = _Clock(stop_after=6)

        def on_sleep(_step):
            if not (volume_entered.wait(1) and smart_entered.wait(1)):
                return
            if clock.mono + 1e-9 >= 5.2 and 'cursors' not in seen:
                seen['cursors'] = (store.cursor('volumes'), store.cursor('smart'))
                volume_hold.set()
                smart_hold.set()

        clock.on_sleep = on_sleep
        self.run_with_config(
            store.config, store, clock, volumes=census, extended=HeldSmart())
        self.assertEqual(seen.get('cursors'), (START + 5, START + 5))
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['skipped_intervals'], 2)
        self.assertEqual(payload['cycles'], 2)
        self.assertEqual(payload['write_errors'], 0)
        self.assertGreaterEqual(store.cursor('volumes'), START + 5)
        self.assertGreaterEqual(store.cursor('smart'), START + 5)

    def test_collection_keeps_imported_modules_and_package_version(self):
        before = {name: sys.modules[name] for name in IMPORTED}
        version = watch_dog.__version__
        store = self.open_store('mods', {'cpu': 5})
        clock = _Clock(stop_after=1)
        self.run_with_config(store.config, store, clock, host=_Host())
        for name, module in before.items():
            self.assertIs(sys.modules.get(name), module)
        self.assertEqual(watch_dog.__version__, version)
        payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['writer']['version'], version)

    def test_fixture_sidecar_may_use_invented_version(self):
        store = self.open_store('fixture', {'cpu': 5})
        path = snapshot_path(store.config.storage.path)
        path.write_text(
            '{"schema":"watch_dog.diagnostics.v1","collector":"metrics","status":"stopped",'
            '"writer":{"version":"9.9.9-fixture","git_commit":null,"source":"package",'
            '"dirty":null,"pid":1,"started_at":"2026-12-31T12:00:00.000000Z"},'
            '"updated_at":"2026-12-31T12:00:00.000000Z","uptime_seconds":1,'
            '"cycles":1,"skipped_intervals":0,"write_errors":0,'
            '"duration_ms":{"last":1.0,"mean":1.0,"max":1.0,"p95":1.0}}',
            encoding='utf-8')
        with patch.object(diag, 'utc_now', lambda: NOW):
            payload = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(payload['state'], 'stopped')
        self.assertEqual(payload['writer']['version'], '9.9.9-fixture')
        clock = _Clock(stop_after=1)
        self.run_with_config(store.config, store, clock, host=_Host())
        live = read_diagnostics(store.config.storage.path, 'metrics')
        self.assertEqual(live['writer']['version'], __version__)
        self.assertGreaterEqual(live['cycles'], 1)
