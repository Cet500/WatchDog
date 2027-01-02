"""CPU sample time after delayed cursor/cpu_times, precise latest snapshot."""
from collections import namedtuple
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.reader import read_latest, read_latest_precise
from watch_dog.metrics.runner import _poll_host, _start_volumes, run_metrics
from watch_dog.metrics.sources import Observation, PsutilHost, VolumeCensus, VolumeInfo
from watch_dog.metrics.storage import MetricsStore, unix_microseconds

WALL = 1_700_000_000
Times = namedtuple('Times', 'user nice system idle iowait irq softirq steal guest guest_nice')
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'swap', 'volumes', 'disk', 'swap_activity', 'network', 'cores',
        'temperature', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cpu]\nenabled = true\ninterval_seconds = 10\n'
    '[memory]\nenabled = true\ninterval_seconds = 10\n' + OFF
)
VOL_TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cpu]\nenabled = false\n'
    '[memory]\nenabled = false\n'
    '[volumes]\nenabled = true\ninterval_seconds = 10\n'
    + ''.join(
        f'[{name}]\nenabled = false\n' for name in (
            'swap', 'disk', 'swap_activity', 'network', 'cores',
            'temperature', 'smart', 'pressure'))
)
OLD_UPSERT = '''
INSERT INTO latest(metric, target_id, observed_at, value, reason, display_path, details)
VALUES(?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(metric, target_id) DO UPDATE SET
  observed_at=excluded.observed_at, value=excluded.value,
  reason=excluded.reason, display_path=excluded.display_path, details=excluded.details
'''
V1_LATEST = (
    'metric', 'target_id', 'display_path', 'observed_at', 'value', 'unit', 'reason', 'state')


def precise_observed_at(stamp, micros):
    if stamp is None or micros is None:
        return stamp
    return f'{stamp[:-1]}.{micros % 1_000_000:06d}Z'


class FakeClock:
    def __init__(self, now):
        self.now = float(now)
        self.wall_calls = 0

    def monotonic(self):
        return self.now

    def wall(self):
        self.wall_calls += 1
        return self.now

    def sleep(self, seconds, stop):
        self.now += seconds
        stop_at = getattr(self, 'stop_at', None)
        if stop_at is not None and self.now + 1e-12 >= stop_at:
            stop.set()

    def advance(self, seconds):
        self.now += seconds


class FakeCpu:
    def __init__(self, clock, cpu_delay=0.0, memory_delay=0.0):
        self.clock = clock
        self.cpu_delay = cpu_delay
        self.memory_delay = memory_delay
        self.cpu_calls = 0
        self.busy_rate = 0.25
        self.after_cpu = None

    def cpu_times(self, percpu=False):
        self.cpu_calls += 1
        self.clock.advance(self.cpu_delay)
        self.after_cpu = self.clock.now
        elapsed = max(self.clock.now - WALL, 0.0)
        busy = elapsed * self.busy_rate
        return Times(busy, 0.0, 0.0, max(elapsed - busy, 0.0), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def virtual_memory(self):
        self.clock.advance(self.memory_delay)
        self.after_memory = self.clock.now
        return type('M', (), {'total': 1000, 'available': 400})()

    def swap_memory(self):
        return type('S', (), {'total': 50, 'used': 10})()


class DelayCursor:
    def __init__(self, inner, clock, delay):
        self._inner = inner
        self._clock = clock
        self._delay = delay
        self.config = inner.config

    def cursor(self, group):
        self._clock.advance(self._delay)
        return self._inner.cursor(group)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Log:
    def line(self, _text):
        return None


class Idle:
    def bind_clock(self, _clock):
        return None

    def read(self, group, _config, _at):
        raise AssertionError(group)


class MetricsTimestampSamplingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.original_psutil = sys.modules.get('psutil')
        self.addCleanup(self._restore_psutil)

    def _restore_psutil(self):
        if self.original_psutil is None:
            sys.modules.pop('psutil', None)
        else:
            sys.modules['psutil'] = self.original_psutil

    def config(self, name, text=TOML):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(text, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, name, text=TOML):
        store = MetricsStore(self.config(name, text))
        self.addCleanup(store.close)
        return store

    def latest_cpu(self, store):
        return store.conn.execute(
            'SELECT observed_at, observed_at_us, value FROM latest '
            'WHERE metric=? AND target_id=?',
            ('cpu.utilization', 'host')).fetchone()

    def precise_cpu(self, path):
        return [item for item in read_latest_precise(path)
                if item['metric'] == 'cpu.utilization'][0]

    def v1_cpu(self, path):
        return [item for item in read_latest(path) if item['metric'] == 'cpu.utilization'][0]

    def host_groups(self, store):
        return tuple(
            group for group in store.config.groups
            if group.enabled and group.name in ('cpu', 'memory'))

    def prepare_host(self, clock, cpu_delay=0.0, memory_delay=0.0):
        fake = FakeCpu(clock, cpu_delay=cpu_delay, memory_delay=memory_delay)
        sys.modules['psutil'] = fake
        host = PsutilHost(clock)
        return fake, host

    def test_delay_inside_second_stamps_after_cpu_times_not_tick_start(self):
        store = self.open('inside')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare_host(clock, cpu_delay=0.20, memory_delay=0.30)
        delayed = DelayCursor(store, clock, 0.05)
        groups = self.host_groups(store)
        _poll_host(delayed, groups, host, clock.wall(), Log(), clock=clock)
        self.assertEqual(fake.cpu_calls, 1)
        self.assertIsNone(self.latest_cpu(store))
        clock.now = WALL + 10.10
        fake.cpu_delay = 0.20
        _poll_host(delayed, groups, host, clock.wall(), Log(), clock=clock)
        self.assertEqual(fake.cpu_calls, 2)
        sample_wall = fake.after_cpu
        row = self.latest_cpu(store)
        self.assertGreater(sample_wall, WALL + 10.10)
        self.assertLess(sample_wall, WALL + 11)
        self.assertEqual(row['observed_at'], int(sample_wall))
        self.assertEqual(row['observed_at_us'], unix_microseconds(sample_wall))
        self.assertNotEqual(row['observed_at_us'], unix_microseconds(WALL + 10.10))
        self.assertLess(sample_wall, clock.now)
        self.assertEqual(store.cursor('cpu'), WALL + 10)
        window = [item for item in store.windows() if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(window['bucket_start'], WALL + 10)
        self.assertAlmostEqual(row['value'], 25.0)
        precise = self.precise_cpu(store.config.storage.path)
        v1 = self.v1_cpu(store.config.storage.path)
        self.assertEqual(tuple(v1), V1_LATEST)
        self.assertEqual(precise['value'], v1['value'])
        self.assertEqual(
            precise['observed_at'],
            precise_observed_at(v1['observed_at'], unix_microseconds(sample_wall)))
        self.assertEqual(precise['observed_at_us'], unix_microseconds(sample_wall))
        mem = [item for item in read_latest_precise(store.config.storage.path)
               if item['metric'] == 'memory.used'][0]
        self.assertEqual(mem['observed_at_us'], unix_microseconds(fake.after_memory))
        self.assertGreater(mem['observed_at_us'], precise['observed_at_us'])

    def test_delay_across_second_keeps_slot_and_moves_observed_second(self):
        store = self.open('cross')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare_host(clock, cpu_delay=0.0)
        groups = self.host_groups(store)
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        clock.now = WALL + 10.90
        fake.cpu_delay = 0.20
        delayed = DelayCursor(store, clock, 0.05)
        _poll_host(delayed, groups, host, clock.wall(), Log(), clock=clock)
        self.assertEqual(fake.cpu_calls, 2)
        sample_wall = fake.after_cpu
        self.assertGreaterEqual(sample_wall, WALL + 11)
        row = self.latest_cpu(store)
        self.assertEqual(store.cursor('cpu'), WALL + 10)
        self.assertEqual(row['observed_at'], int(sample_wall))
        self.assertEqual(row['observed_at_us'], unix_microseconds(sample_wall))
        self.assertNotEqual(row['observed_at'], WALL + 10)
        window = [item for item in store.windows() if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(window['bucket_start'], WALL + 10)
        precise = self.precise_cpu(store.config.storage.path)
        v1 = self.v1_cpu(store.config.storage.path)
        self.assertEqual(precise['value'], v1['value'])
        self.assertEqual(
            precise['observed_at'],
            precise_observed_at(v1['observed_at'], unix_microseconds(sample_wall)))
        self.assertEqual(precise['observed_at_us'], unix_microseconds(sample_wall))
        self.assertAlmostEqual(row['value'], 25.0)

    def test_unbound_host_keeps_caller_wall_for_old_poll_path(self):
        store = self.open('legacy-wall')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare_host(clock, cpu_delay=0.40)
        host.bind_clock(None)
        groups = (store.config.group('cpu'),)
        _poll_host(store, groups, host, WALL + 0.10, Log())
        clock.now = WALL + 10.10
        _poll_host(store, groups, host, WALL + 10.50, Log())
        row = self.latest_cpu(store)
        self.assertEqual(fake.cpu_calls, 2)
        self.assertEqual(row['observed_at'], WALL + 10)
        self.assertEqual(row['observed_at_us'], unix_microseconds(WALL + 10.50))

    def test_precise_snapshot_matches_old_reader_without_new_storage(self):
        store = self.open('match')
        store.commit_poll(
            'cpu', WALL, 10, WALL, (Observation('cpu.utilization', 12.5, None),),
            observed_at_us=WALL * 1_000_000 + 123_456)
        path = store.config.storage.path
        precise = self.precise_cpu(path)
        v1 = self.v1_cpu(path)
        self.assertEqual(tuple(v1), V1_LATEST)
        self.assertNotIn('observed_at_us', v1)
        self.assertEqual(precise['value'], 12.5)
        self.assertEqual(precise['value'], v1['value'])
        self.assertEqual(v1['observed_at'], '2023-11-14T22:13:20Z')
        self.assertEqual(precise['observed_at'], '2023-11-14T22:13:20.123456Z')
        self.assertEqual(precise['observed_at_us'], WALL * 1_000_000 + 123_456)
        self.assertEqual(
            {row['name'] for row in store.conn.execute('PRAGMA table_info(latest)')} & {
                'observed_at_us'},
            {'observed_at_us'})

    def test_late_same_second_write_keeps_newer_fraction(self):
        store = self.open('same-second')
        store.commit_poll(
            'cpu', WALL, 10, WALL, (Observation('cpu.utilization', 1.0, None),),
            observed_at_us=WALL * 1_000_000 + 100_000)
        store.commit_poll(
            'cpu', WALL + 10, 10, WALL, (Observation('cpu.utilization', 2.0, None),),
            observed_at_us=WALL * 1_000_000 + 400_000)
        row = self.latest_cpu(store)
        self.assertEqual(row['observed_at'], WALL)
        self.assertEqual(row['value'], 2.0)
        self.assertEqual(row['observed_at_us'], WALL * 1_000_000 + 400_000)
        precise = self.precise_cpu(store.config.storage.path)
        self.assertEqual(precise['value'], 2.0)
        self.assertEqual(precise['observed_at_us'], WALL * 1_000_000 + 400_000)

    def test_delayed_sample_does_not_replace_a_newer_sample_in_the_same_second(self):
        store = self.open('out-of-order')
        for index, fraction in enumerate((800_000, 100_000)):
            store.commit_poll(
                'cpu', WALL + index * 10, 10, WALL,
                (Observation('cpu.utilization', 20.0 + index, None),),
                observed_at_us=WALL * 1_000_000 + fraction)
        row = self.precise_cpu(store.config.storage.path)
        self.assertEqual(row['value'], 20.0)
        self.assertEqual(row['observed_at_us'], WALL * 1_000_000 + 800_000)
        self.assertEqual(row['observed_at'], '2023-11-14T22:13:20.800000Z')
        self.assertEqual(len(store.windows()), 2)

    def test_integer_writer_leaves_precision_unknown(self):
        store = self.open('unknown')
        store.commit_poll(
            'cpu', WALL, 10, WALL, (Observation('cpu.utilization', 4.5, None),))
        row = self.latest_cpu(store)
        self.assertEqual(row['observed_at'], WALL)
        self.assertIsNone(row['observed_at_us'])
        precise = self.precise_cpu(store.config.storage.path)
        self.assertEqual(precise['value'], 4.5)
        self.assertIsNone(precise['observed_at_us'])
        v1 = self.v1_cpu(store.config.storage.path)
        self.assertEqual(v1['observed_at'], '2023-11-14T22:13:20Z')

    def test_reopen_keeps_trigger_without_drop_create(self):
        store = self.open('trigger')
        path = store.config.storage.path
        cfg = store.config
        first = store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='latest_observed_at_us_guard'").fetchone()
        self.assertIsNotNone(first)
        store.close()
        again = MetricsStore(cfg)
        self.addCleanup(again.close)
        rows = list(again.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name='latest_observed_at_us_guard'"))
        self.assertEqual(len(rows), 1)
        again.commit_poll(
            'cpu', WALL, 10, WALL, (Observation('cpu.utilization', 11.0, None),),
            observed_at_us=WALL * 1_000_000 + 123_456)
        again.close()
        conn = sqlite3.connect(path)
        conn.execute(OLD_UPSERT, ('cpu.utilization', 'host', WALL, 15.0, None, 'host', None))
        same = conn.execute(
            'SELECT observed_at, observed_at_us, value FROM latest WHERE metric=?',
            ('cpu.utilization',)).fetchone()
        conn.commit()
        conn.close()
        self.assertEqual(same[0], WALL)
        self.assertEqual(same[2], 15.0)
        self.assertIsNone(same[1])
        precise = self.precise_cpu(path)
        self.assertEqual(precise['value'], 15.0)
        self.assertIsNone(precise['observed_at_us'])

    def test_failed_cpu_store_rewinds_without_second_cpu_times(self):
        store = self.open('rewind')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare_host(clock, cpu_delay=0.0)
        groups = self.host_groups(store)
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        clock.now = WALL + 10.10
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        held = host.hold_cpu_window()
        clock.now = WALL + 20.10
        fake.cpu_delay = 0.15

        class Fail:
            def __init__(self, inner):
                self._inner = inner
                self.config = inner.config

            def cursor(self, group):
                return self._inner.cursor(group)

            def commit_polls(self, polls):
                from watch_dog.metrics.storage import MetricsStorageError
                raise MetricsStorageError('not stored')

            def commit_poll(self, *args, **kwargs):
                from watch_dog.metrics.storage import MetricsStorageError
                raise MetricsStorageError('not stored')

        _poll_host(Fail(store), groups, host, clock.wall(), Log(), clock=clock)
        self.assertEqual(fake.cpu_calls, 3)
        self.assertEqual(host.hold_cpu_window(), held)
        self.assertEqual(store.cursor('cpu'), WALL + 10)

    def test_volume_stamp_is_after_census_not_tick_start(self):
        store = self.open('volumes', VOL_TOML)
        clock = FakeClock(WALL + 0.20)

        seen = {}

        def volumes(_include):
            clock.advance(0.40)
            seen['after'] = clock.now
            return VolumeCensus(True, None, (VolumeInfo(
                'vol-1', '/', ('/',), 50, None, True),))

        class Immediate:
            def start(self, target):
                target()
                return True

        started = _start_volumes(
            Immediate(), store, store.config, WALL, clock.wall(), volumes, Log(), clock=clock)
        self.assertTrue(started)
        row = store.conn.execute(
            'SELECT observed_at, observed_at_us FROM latest WHERE metric=?',
            ('volume.available',)).fetchone()
        self.assertEqual(store.cursor('volumes'), WALL)
        self.assertEqual(row['observed_at'], int(seen['after']))
        self.assertEqual(row['observed_at_us'], unix_microseconds(seen['after']))
        self.assertNotEqual(row['observed_at_us'], unix_microseconds(WALL + 0.20))
        self.assertGreater(seen['after'], WALL + 0.20)

    def test_run_metrics_binds_host_clock_and_samples_cpu_once_per_slot(self):
        store = self.open('loop')
        clock = FakeClock(WALL + 0.10)
        clock.stop_at = WALL + 10.80
        fake, host = self.prepare_host(clock, cpu_delay=0.20)
        stop = threading.Event()
        run_metrics(
            store.config, stop, host=host, volumes=lambda _include: (_ for _ in ()).throw(
                AssertionError('volumes')),
            clock=clock, store=store, log=Log(), extended=Idle())
        self.assertGreaterEqual(fake.cpu_calls, 2)
        row = self.latest_cpu(store)
        self.assertIsNotNone(row)
        precise = self.precise_cpu(store.config.storage.path)
        v1 = self.v1_cpu(store.config.storage.path)
        self.assertEqual(precise['value'], v1['value'])
        self.assertEqual(
            precise['observed_at'],
            precise_observed_at(v1['observed_at'], precise['observed_at_us']))
        self.assertIsNotNone(precise['observed_at_us'])
