"""Process collector diagnostics on temporary SQLite: cycles, skips, writes, drain."""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import watch_dog
from watch_dog.diagnostics import Diagnostics, read_diagnostics, snapshot_path
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.docker import DockerPoll
from watch_dog.processes.presence import KernelEvent
from watch_dog.processes.runner import SystemClock, run_processes
from watch_dog.processes.sources import ProcessList, ServiceReport
from watch_dog.processes.storage import ProcessesStore


PLATFORMS = ('linux', 'windows')
HOST_PLATFORM = 'windows' if sys.platform == 'win32' else 'linux'
PACKAGE_MODULES = (
    'watch_dog',
    'watch_dog.diagnostics',
    'watch_dog.processes.runner',
    'watch_dog.processes.storage',
)


class _Quiet:
    def line(self, message):
        return None


class _Idle:
    def lookup(self, units, timeout):
        return ServiceReport('ok', {}, None)

    def collect(self, timeout, max_inflight):
        raise AssertionError('docker is disabled')


class _Host:
    def __init__(self, clock=None, advance=0.0, error=None):
        self.clock = clock
        self.advance = advance
        self.error = error
        self.calls = 0

    def list_processes(self, timeout):
        self.calls += 1
        if self.clock is not None and self.advance:
            self.clock.mono += self.advance
        if self.error is not None:
            raise self.error
        return ProcessList('ok', (), True)


class _Docker:
    def __init__(self, clock=None, advance=0.0, error=None):
        self.clock = clock
        self.advance = advance
        self.error = error
        self.calls = 0

    def collect(self, timeout, max_inflight):
        self.calls += 1
        if self.clock is not None and self.advance:
            self.clock.mono += self.advance
        if self.error is not None:
            raise self.error
        return DockerPoll('ok', (), None, True)


class _Feed:
    def start(self):
        return True

    def poll(self):
        return []

    def close(self):
        return None


class _CloseFailFeed(_Feed):
    def close(self):
        raise RuntimeError('close')


class _BurstFeed:
    def __init__(self):
        self.step = 0

    def start(self):
        return True

    def poll(self):
        self.step += 1
        if self.step == 1:
            return []
        pid = 20 + self.step
        return [KernelEvent('start', pid, 10_000, pid, 'worker', at=1_000_000)]

    def close(self):
        return None


class _StepClock:
    """Advance a little on each wait and stop after a few planned polls."""

    def __init__(self, stop_after=2.0, step=0.2, wall=1_000_000.0):
        self.mono = 0.0
        self.now = wall
        self.stop_after = stop_after
        self.step = step

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        delta = max(seconds, self.step)
        self.mono += delta
        self.now += delta
        if self.mono + 1e-9 >= self.stop_after:
            stop.set()


class _JumpClock:
    """First wait skips two full 1-second slots, then the next wait stops."""

    def __init__(self):
        self.mono = 0.0
        self.now = 1_000_000.0
        self.jumped = False

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        if not self.jumped:
            self.mono += 3.0
            self.now += 3.0
            self.jumped = True
            return
        stop.set()


class _HoldClock:
    """Stay inside the first filled slot so a restart does not open a new sample."""

    def __init__(self, wall=1_000_000.4):
        self.mono = 0.0
        self.now = wall
        self.waits = 0

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        self.waits += 1
        self.mono += max(seconds, 0.05)
        if self.waits >= 2:
            stop.set()


class _MockStore:
    def __init__(self):
        self.slots = {}

    def last_slot(self, name):
        return self.slots.get(name)

    def publish_census(self, slot, observed_at, state, processes, detail=None):
        self.slots['census'] = slot
        return True

    def publish_tracked(self, *args, **kwargs):
        self.slots['tracked'] = args[0]
        return True

    def publish_docker(self, slot, observed_at, poll, interval):
        self.slots['docker'] = slot
        return True

    def expire(self, now, batch_limit=1):
        return 0


def _sidecar(config):
    return read_diagnostics(config.storage.path, 'processes')


def _wait_until(predicate, timeout=3.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class ProcessesDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.package_modules = {
            name: sys.modules[name] for name in PACKAGE_MODULES if name in sys.modules
        }

    def tearDown(self):
        for name, module in self.package_modules.items():
            self.assertIs(sys.modules.get(name), module)

    def config(self, text, platform='linux'):
        path = self.root / 'watch-dog-processes.toml'
        path.write_text(text, encoding='utf-8')
        return load_processes_config(path, platform=platform)

    def census_config(self, platform='linux', extra='', db_name=None):
        path = db_name or f'{platform}-processes.sqlite3'
        return self.config(f'''
project_id = "proctests"
host_id = "host-a"
[storage]
path = "{path}"
[tracked]
enabled = false
[census]
interval_seconds = 1
[docker]
enabled = false
{extra}
''', platform=platform)

    def subscribe_config(self, platform='linux', db_name=None):
        path = db_name or f'{platform}-subscribe.sqlite3'
        return self.config(f'''
project_id = "subscribe"
host_id = "host-a"
[storage]
path = "{path}"
[tracked]
enabled = false
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
enabled = false
''', platform=platform)

    def run_inline(self, config, clock, **kwargs):
        options = {
            'host': _Host(),
            'services': _Idle(),
            'docker': _Idle(),
            'clock': clock,
            'inline': True,
            'log': _Quiet(),
        }
        options.update(kwargs)
        store = options.pop('store', None)
        if store is not None:
            run_processes(config, threading.Event(), store=store, **options)
            return store
        with ProcessesStore(config) as opened:
            run_processes(config, threading.Event(), store=opened, **options)
            return opened

    def start_background(self, config, store, stop, **kwargs):
        options = {
            'config': config,
            'stop': stop,
            'host': _Host(),
            'services': _Idle(),
            'docker': _Idle(),
            'clock': SystemClock(),
            'store': store,
            'inline': False,
            'log': _Quiet(),
        }
        options.update(kwargs)
        thread = threading.Thread(target=run_processes, kwargs=options, daemon=True)
        thread.start()

        def stop_thread():
            stop = options['stop']
            stop.set()
            thread.join(5)

        self.addCleanup(stop_thread)
        return thread

    def test_planned_census_cycles_record_duration_on_linux_and_windows(self):
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                config = self.census_config(platform, db_name=f'{platform}.sqlite3')
                clock = _StepClock(stop_after=1.5)
                host = _Host(clock=clock, advance=0.25)
                self.run_inline(config, clock, host=host)
                snap = _sidecar(config)
                self.assertEqual(snap['schema'], 'watch_dog.diagnostics.v1')
                self.assertEqual(snap['collector'], 'processes')
                self.assertEqual(snap['state'], 'stopped')
                self.assertGreaterEqual(snap['cycles'], 2)
                self.assertEqual(snap['skipped_intervals'], 0)
                self.assertEqual(snap['write_errors'], 0)
                self.assertGreaterEqual(snap['duration_ms']['last'], 250.0)
                self.assertGreaterEqual(snap['duration_ms']['max'], 250.0)
                self.assertGreaterEqual(snap['duration_ms']['mean'], 250.0)
                self.assertIsNotNone(snap['duration_ms']['p95'])
                self.assertEqual(snap['writer']['pid'], os.getpid())
                self.assertEqual(snap['writer']['version'], watch_dog.__version__)
                self.assertTrue(snapshot_path(config.storage.path).is_file())

    def test_background_job_duration_excludes_idle_waits(self):
        config = self.census_config(HOST_PLATFORM, db_name='slow.sqlite3')
        stop = threading.Event()
        started = threading.Event()

        class SlowHost:
            def list_processes(self, timeout):
                started.set()
                time.sleep(0.08)
                return ProcessList('ok', (), True)

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        thread = self.start_background(config, store, stop, host=SlowHost())
        self.assertTrue(started.wait(3))
        self.assertTrue(_wait_until(lambda: (_sidecar(config).get('cycles') or 0) >= 1))
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        snap = _sidecar(config)
        self.assertGreaterEqual(snap['cycles'], 1)
        self.assertGreaterEqual(snap['duration_ms']['last'], 50.0)
        self.assertLess(snap['duration_ms']['last'], 2000.0)
        self.assertEqual(snap['state'], 'stopped')

    def test_write_errors_count_publish_cleanup_and_presence_not_source_or_slot(self):
        config = self.census_config(db_name='publish-fail.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'publish_census', side_effect=sqlite3.OperationalError('disk')):
                self.run_inline(
                    config, _StepClock(stop_after=0.4), store=store,
                    host=_Host(error=RuntimeError('gone')))
        snap = _sidecar(config)
        self.assertEqual(snap['write_errors'], 1)
        self.assertGreaterEqual(snap['cycles'], 1)

        config = self.census_config(db_name='source-outage.sqlite3')
        self.run_inline(
            config, _StepClock(stop_after=0.4), host=_Host(error=RuntimeError('gone')))
        snap = _sidecar(config)
        self.assertEqual(snap['write_errors'], 0)
        self.assertGreaterEqual(snap['cycles'], 1)

        config = self.census_config(db_name='slot-taken.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'publish_census', return_value=False):
                self.run_inline(config, _StepClock(stop_after=0.4), store=store)
        snap = _sidecar(config)
        self.assertEqual(snap['write_errors'], 0)
        self.assertGreaterEqual(snap['cycles'], 1)

        config = self.census_config(db_name='cleanup.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'expire', side_effect=sqlite3.OperationalError('busy')):
                self.run_inline(config, _StepClock(stop_after=0.4), store=store)
        snap = _sidecar(config)
        self.assertEqual(snap['write_errors'], 1)

        config = self.census_config(db_name='cleanup-os.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'expire', side_effect=OSError('disk')):
                self.run_inline(config, _StepClock(stop_after=0.4), store=store)
        snap = _sidecar(config)
        self.assertGreaterEqual(snap['write_errors'], 1)
        self.assertEqual(snap['state'], 'stopped')

        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                config = self.subscribe_config(platform, db_name=f'{platform}-presence.sqlite3')
                with ProcessesStore(config) as store:
                    with patch.object(
                            store, 'publish_presence',
                            side_effect=sqlite3.OperationalError('disk')):
                        self.run_inline(
                            config, _StepClock(stop_after=0.3, step=0.05),
                            store=store, presence=_Feed())
                snap = _sidecar(config)
                self.assertGreaterEqual(snap['write_errors'], 1)
                self.assertEqual(snap['cycles'], 0)

        config = self.config('''
project_id = "both"
host_id = "host-a"
[storage]
path = "tracked-docker.sqlite3"
[tracked]
interval_seconds = 1
[census]
enabled = false
[docker]
interval_seconds = 1
''')
        docker = _Docker()
        with ProcessesStore(config) as store:
            with patch.object(store, 'publish_tracked', side_effect=sqlite3.OperationalError('disk')):
                with patch.object(store, 'publish_docker', side_effect=sqlite3.OperationalError('disk')):
                    self.run_inline(
                        config, _StepClock(stop_after=0.4), store=store, docker=docker)
        snap = _sidecar(config)
        self.assertEqual(snap['write_errors'], 2)
        self.assertGreaterEqual(snap['cycles'], 2)

        config = self.config('''
project_id = "docker-source"
host_id = "host-a"
[storage]
path = "docker-source.sqlite3"
[tracked]
enabled = false
[census]
enabled = false
[docker]
interval_seconds = 1
''')
        docker = _Docker(error=RuntimeError('engine'))
        self.run_inline(config, _StepClock(stop_after=0.4), docker=docker)
        snap = _sidecar(config)
        self.assertEqual(snap['write_errors'], 0)
        self.assertGreaterEqual(docker.calls, 1)
        self.assertGreaterEqual(snap['cycles'], 1)

    def test_skipped_intervals_busy_restart_and_subscription(self):
        config = self.census_config(db_name='skip.sqlite3')
        with ProcessesStore(config) as store:
            store.publish_census(999_990, 999_990, 'ok', ())
        self.run_inline(config, _JumpClock())
        snap = _sidecar(config)
        self.assertEqual(snap['cycles'], 2)
        self.assertEqual(snap['skipped_intervals'], 2)
        self.assertEqual(snap['write_errors'], 0)

        config = self.census_config(db_name='restart.sqlite3')
        with ProcessesStore(config) as store:
            store.publish_census(1_000_000, 1_000_000, 'ok', ())
        host = _Host()
        self.run_inline(config, _HoldClock(), host=host)
        snap = _sidecar(config)
        self.assertEqual(host.calls, 0)
        self.assertEqual(snap['cycles'], 0)
        self.assertEqual(snap['skipped_intervals'], 0)
        self.assertEqual(snap['write_errors'], 0)

        config = self.config('''
project_id = "busy"
host_id = "host-a"
[storage]
path = "busy.sqlite3"
[tracked]
enabled = false
[census]
interval_seconds = 60
[docker]
enabled = false
''')
        stop = threading.Event()
        entered = threading.Event()
        release = threading.Event()

        class HeldHost:
            def __init__(self):
                self.calls = 0

            def list_processes(self, timeout):
                self.calls += 1
                if self.calls == 1:
                    entered.set()
                    release.wait(3)
                return ProcessList('ok', (), True)

        host = HeldHost()
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        thread = self.start_background(config, store, stop, host=host)
        self.assertTrue(entered.wait(3))
        time.sleep(0.2)
        release.set()
        self.assertTrue(_wait_until(lambda: (_sidecar(config).get('cycles') or 0) >= 1))
        stop.set()
        thread.join(5)
        snap = _sidecar(config)
        self.assertGreaterEqual(host.calls, 1)
        self.assertGreaterEqual(snap['cycles'], 1)
        self.assertEqual(snap['skipped_intervals'], 0)
        self.assertEqual(snap['state'], 'stopped')

        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                config = self.subscribe_config(platform)
                feed = _BurstFeed()
                self.run_inline(
                    config, _StepClock(stop_after=0.6, step=0.05), presence=feed)
                snap = _sidecar(config)
                self.assertEqual(snap['state'], 'stopped')
                self.assertEqual(snap['cycles'], 0)
                self.assertEqual(snap['skipped_intervals'], 0)
                self.assertGreater(feed.step, 1)
                self.assertIsNotNone(snap['updated_at'])

    def test_subscription_restart_records_presence_without_planned_cycles(self):
        config = self.subscribe_config(db_name='restart-presence.sqlite3')
        with ProcessesStore(config) as store:
            store.publish_presence(999_000, (), state='ok', heartbeat=True)
        with ProcessesStore(config) as store:
            self.run_inline(
                config, _StepClock(stop_after=0.3, step=0.05),
                store=store, presence=_Feed())
            gaps = list(store.conn.execute('SELECT reason FROM presence_gaps'))
        snap = _sidecar(config)
        self.assertEqual(snap['cycles'], 0)
        self.assertEqual(snap['write_errors'], 0)
        self.assertTrue(any(row['reason'] == 'restart' for row in gaps))

    def test_mock_store_without_writer_lock_creates_no_sidecar(self):
        config = self.census_config(db_name='mock.sqlite3')
        self.run_inline(config, _StepClock(stop_after=0.4), store=_MockStore())
        self.assertFalse(config.storage.path.exists())
        self.assertFalse(snapshot_path(config.storage.path).exists())
        self.assertEqual(read_diagnostics(config.storage.path, 'processes')['state'], 'missing')

    def test_subscription_heartbeats_without_counting_events_as_cycles(self):
        config = self.subscribe_config(db_name='heartbeat.sqlite3')
        stop = threading.Event()
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        beats = {'n': 0}
        real_heartbeat = Diagnostics.heartbeat

        def counted(diag):
            beats['n'] += 1
            return real_heartbeat(diag)

        with patch.object(Diagnostics, 'heartbeat', counted):
            thread = self.start_background(
                config, store, stop, presence=_Feed())
            self.assertTrue(_wait_until(lambda: beats['n'] >= 2))
            self.assertTrue(snapshot_path(config.storage.path).is_file())
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(beats['n'], 2)
        snap = _sidecar(config)
        self.assertEqual(snap['cycles'], 0)
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['writer']['version'], watch_dog.__version__)

    def test_schedule_startup_and_close_failures_mark_sidecar_error(self):
        config = self.census_config(db_name='schedule-error.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'last_slot', side_effect=RuntimeError('boom')):
                with self.assertRaisesRegex(RuntimeError, 'boom'):
                    self.run_inline(config, _StepClock(), store=store)
        snap = _sidecar(config)
        self.assertEqual(snap['state'], 'error')

        config = self.subscribe_config(db_name='startup-error.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'live_processes', side_effect=RuntimeError('seed')):
                with self.assertRaisesRegex(RuntimeError, 'seed'):
                    self.run_inline(
                        config, SystemClock(), store=store, presence=_Feed())
        snap = _sidecar(config)
        self.assertEqual(snap['state'], 'error')

        config = self.subscribe_config(db_name='stop-error.sqlite3')
        with ProcessesStore(config) as store:
            with self.assertRaisesRegex(RuntimeError, 'close'):
                self.run_inline(
                    config, _StepClock(stop_after=0.2, step=0.05),
                    store=store, presence=_CloseFailFeed())
        snap = _sidecar(config)
        self.assertEqual(snap['state'], 'error')

    def test_failed_run_releases_writer_so_a_later_run_can_start(self):
        config = self.census_config(db_name='recover.sqlite3')
        with ProcessesStore(config) as store:
            with patch.object(store, 'last_slot', side_effect=RuntimeError('boom')):
                with self.assertRaisesRegex(RuntimeError, 'boom'):
                    self.run_inline(config, _StepClock(), store=store)
        self.assertEqual(_sidecar(config)['state'], 'error')
        self.run_inline(config, _StepClock(stop_after=0.4))
        snap = _sidecar(config)
        self.assertEqual(snap['state'], 'stopped')
        self.assertGreaterEqual(snap['cycles'], 1)
        self.assertEqual(snap['writer']['version'], watch_dog.__version__)

    def test_shutdown_drains_pending_publish_and_rejects_late_worker(self):
        config = self.census_config(db_name='drain.sqlite3')
        stop = threading.Event()
        started = threading.Event()
        release = threading.Event()
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        real_publish = store.publish_census

        def blocked(*args, **kwargs):
            started.set()
            release.wait(5)
            return real_publish(*args, **kwargs)

        store.publish_census = blocked
        thread = self.start_background(config, store, stop)
        self.assertTrue(started.wait(3))
        stop.set()
        time.sleep(0.1)
        self.assertTrue(thread.is_alive())
        release.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        snap = _sidecar(config)
        self.assertEqual(snap['state'], 'stopped')
        self.assertIsNotNone(store.last_slot('census'))

        config = self.census_config(db_name='late.sqlite3')
        stop = threading.Event()
        publishing = threading.Event()
        release = threading.Event()

        class LateHost:
            def list_processes(self, timeout):
                stop.set()
                publishing.set()
                release.wait(5)
                return ProcessList('ok', (), True)

        store = ProcessesStore(config)
        self.addCleanup(store.close)
        finished = threading.Event()
        errors = []

        def run():
            try:
                run_processes(
                    config, stop, host=LateHost(), services=_Idle(), docker=_Idle(),
                    clock=SystemClock(), store=store, log=_Quiet())
            except Exception as error:
                errors.append(error)
            finally:
                finished.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(publishing.wait(3))
        self.assertTrue(finished.wait(5))
        release.set()
        thread.join(3)
        self.assertFalse(errors)
        snap = _sidecar(config)
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['write_errors'], 0)
        self.assertIsNone(store.last_slot('census'))

    def test_background_collectors_share_library_diagnostics(self):
        config = self.config('''
project_id = "parallel"
host_id = "host-a"
[storage]
path = "parallel.sqlite3"
[tracked]
interval_seconds = 1
[census]
interval_seconds = 1
[docker]
enabled = false
''', platform=HOST_PLATFORM)
        stop = threading.Event()
        store = ProcessesStore(config)
        self.addCleanup(store.close)
        thread = self.start_background(config, store, stop)
        _wait_until(lambda: (_sidecar(config).get('cycles') or 0) >= 1)
        time.sleep(2.0)
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        snap = _sidecar(config)
        self.assertGreaterEqual(snap['cycles'], 2)
        self.assertEqual(snap['write_errors'], 0)
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['writer']['pid'], os.getpid())

    def test_tracked_and_docker_are_planned_cycles_when_census_is_subscribed(self):
        config = self.config('''
project_id = "mixed-plan"
host_id = "host-a"
[storage]
path = "tracked-docker-sub.sqlite3"
[tracked]
interval_seconds = 1
[census]
mode = "subscriber"
interval_seconds = 600
[docker]
interval_seconds = 1
''')
        clock = _StepClock(stop_after=1.5)
        docker = _Docker(clock=clock, advance=0.05)
        self.run_inline(config, clock, docker=docker, presence=_Feed())
        snap = _sidecar(config)
        self.assertGreaterEqual(snap['cycles'], 2)
        self.assertGreaterEqual(docker.calls, 1)
        self.assertEqual(snap['state'], 'stopped')

    def test_tracked_only_cycles_are_recorded(self):
        config = self.config('''
project_id = "tracked-only"
host_id = "host-a"
[storage]
path = "tracked-only.sqlite3"
[tracked]
interval_seconds = 1
[census]
enabled = false
[docker]
enabled = false
''')
        self.run_inline(config, _StepClock(stop_after=1.5))
        snap = _sidecar(config)
        self.assertGreaterEqual(snap['cycles'], 2)
        self.assertEqual(snap['write_errors'], 0)
        self.assertEqual(snap['state'], 'stopped')
        self.assertEqual(snap['writer']['version'], watch_dog.__version__)

    def test_unwritable_sidecar_does_not_stop_census_writes(self):
        config = self.census_config(db_name='sidecar-dir.sqlite3')
        snapshot_path(config.storage.path).mkdir()
        with ProcessesStore(config) as store:
            self.run_inline(config, _StepClock(stop_after=0.4), store=store)
            slot = store.last_slot('census')
        self.assertIsNotNone(slot)
        self.assertTrue(snapshot_path(config.storage.path).is_dir())
        self.assertEqual(read_diagnostics(config.storage.path, 'processes')['state'], 'invalid')

    def test_diagnostics_open_failure_still_stores_census(self):
        config = self.census_config(db_name='diag-open.sqlite3')
        with patch.object(Diagnostics, '__init__', side_effect=OSError('sidecar')):
            with ProcessesStore(config) as store:
                self.run_inline(config, _StepClock(stop_after=0.4), store=store)
                slot = store.last_slot('census')
        self.assertIsNotNone(slot)
        self.assertEqual(read_diagnostics(config.storage.path, 'processes')['state'], 'missing')
