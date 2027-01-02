"""Host CPU/memory/swap observation time follows each delayed counter read."""
from collections import namedtuple
from pathlib import Path
import sys
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.runner import _poll_host
from watch_dog.metrics.sources import HostReading, PsutilHost
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore, unix_microseconds

WALL = 1_700_000_000
Times = namedtuple('Times', 'user nice system idle iowait irq softirq steal guest guest_nice')
CPU_DELAY = 1.25
MEMORY_DELAY = 2.50
SWAP_DELAY = 3.75
OFF = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'volumes', 'disk', 'swap_activity', 'network', 'cores',
        'temperature', 'smart', 'pressure'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[cpu]\nenabled = true\ninterval_seconds = 10\n'
    '[memory]\nenabled = true\ninterval_seconds = 10\n'
    '[swap]\nenabled = true\ninterval_seconds = 10\n' + OFF
)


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
        stop.set()

    def advance(self, seconds):
        self.now += seconds


class FakePsutil:
    def __init__(self, clock, cpu_delay=0.0, memory_delay=0.0, swap_delay=0.0):
        self.clock = clock
        self.cpu_delay = cpu_delay
        self.memory_delay = memory_delay
        self.swap_delay = swap_delay
        self.cpu_calls = 0
        self.memory_calls = 0
        self.swap_calls = 0
        self.cpu_error = None
        self.memory_error = None
        self.swap_error = None
        self.after_cpu = None
        self.after_memory = None
        self.after_swap = None

    def cpu_times(self, percpu=False):
        self.cpu_calls += 1
        self.clock.advance(self.cpu_delay)
        self.after_cpu = self.clock.now
        if self.cpu_error is not None:
            raise self.cpu_error
        elapsed = max(self.clock.now - WALL, 0.0)
        busy = elapsed * 0.25
        return Times(busy, 0.0, 0.0, max(elapsed - busy, 0.0), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def virtual_memory(self):
        self.memory_calls += 1
        self.clock.advance(self.memory_delay)
        self.after_memory = self.clock.now
        if self.memory_error is not None:
            raise self.memory_error
        return type('M', (), {'total': 1000, 'available': 400})()

    def swap_memory(self):
        self.swap_calls += 1
        self.clock.advance(self.swap_delay)
        self.after_swap = self.clock.now
        if self.swap_error is not None:
            raise self.swap_error
        return type('S', (), {'total': 50, 'used': 10})()


class Log:
    def line(self, _text):
        return None


class MetricsHostTimestampsTests(unittest.TestCase):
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

    def open_store(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store

    def host_groups(self, store):
        return tuple(
            group for group in store.config.groups
            if group.enabled and group.name in ('cpu', 'memory', 'swap'))

    def prepare(self, clock, **delays):
        fake = FakePsutil(clock, **delays)
        sys.modules['psutil'] = fake
        host = PsutilHost(clock)
        return fake, host

    def latest(self, store, metric):
        return store.conn.execute(
            'SELECT observed_at, observed_at_us, value, reason FROM latest '
            'WHERE metric=? AND target_id=?',
            (metric, 'host')).fetchone()

    def prime_and_delay(self, store, clock, fake, host):
        groups = self.host_groups(store)
        fake.cpu_delay = fake.memory_delay = fake.swap_delay = 0.0
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        clock.now = WALL + 10.10
        fake.cpu_delay = CPU_DELAY
        fake.memory_delay = MEMORY_DELAY
        fake.swap_delay = SWAP_DELAY
        started = clock.wall()
        _poll_host(store, groups, host, started, Log(), clock=clock)
        return started

    def test_stepwise_delays_stamp_each_group_after_its_own_read(self):
        store = self.open_store('steps')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare(clock)
        started = self.prime_and_delay(store, clock, fake, host)
        self.assertEqual(fake.cpu_calls, 2)
        self.assertEqual(fake.memory_calls, 2)
        self.assertEqual(fake.swap_calls, 2)
        self.assertGreater(fake.after_cpu, started)
        self.assertGreater(fake.after_memory, fake.after_cpu)
        self.assertGreater(fake.after_swap, fake.after_memory)
        cpu = self.latest(store, 'cpu.utilization')
        memory = self.latest(store, 'memory.used')
        swap = self.latest(store, 'swap.used')
        self.assertEqual(cpu['observed_at_us'], unix_microseconds(fake.after_cpu))
        self.assertEqual(memory['observed_at_us'], unix_microseconds(fake.after_memory))
        self.assertEqual(swap['observed_at_us'], unix_microseconds(fake.after_swap))
        self.assertNotEqual(memory['observed_at_us'], cpu['observed_at_us'])
        self.assertNotEqual(swap['observed_at_us'], cpu['observed_at_us'])
        self.assertNotEqual(swap['observed_at_us'], memory['observed_at_us'])
        self.assertEqual(cpu['observed_at'], int(fake.after_cpu))
        self.assertEqual(memory['observed_at'], int(fake.after_memory))
        self.assertEqual(swap['observed_at'], int(fake.after_swap))
        self.assertEqual(store.cursor('cpu'), WALL + 10)
        self.assertEqual(store.cursor('memory'), WALL + 10)
        self.assertEqual(store.cursor('swap'), WALL + 10)
        window = [item for item in store.windows() if item['metric'] == 'cpu.utilization'][0]
        self.assertEqual(window['bucket_start'], WALL + 10)

    def test_read_due_records_group_stamps_without_extra_psutil_calls(self):
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare(
            clock, cpu_delay=CPU_DELAY, memory_delay=MEMORY_DELAY, swap_delay=SWAP_DELAY)
        first = host.read_due(('cpu', 'memory', 'swap'))
        self.assertFalse(first.cpu_ready)
        self.assertEqual(fake.cpu_calls, 1)
        self.assertEqual(fake.memory_calls, 1)
        self.assertEqual(fake.swap_calls, 1)
        clock.now = WALL + 10.10
        fake.after_cpu = fake.after_memory = fake.after_swap = None
        reading = host.read_due(('cpu', 'memory', 'swap'))
        self.assertEqual(fake.cpu_calls, 2)
        self.assertEqual(fake.memory_calls, 2)
        self.assertEqual(fake.swap_calls, 2)
        self.assertEqual(reading.cpu_sampled_wall, fake.after_cpu)
        self.assertEqual(reading.memory_sampled_wall, fake.after_memory)
        self.assertEqual(reading.swap_sampled_wall, fake.after_swap)
        self.assertNotEqual(reading.memory_sampled_wall, reading.cpu_sampled_wall)
        self.assertNotEqual(reading.swap_sampled_wall, reading.memory_sampled_wall)

    def test_memory_only_and_swap_only_stamp_after_their_reads(self):
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare(clock, memory_delay=MEMORY_DELAY, swap_delay=SWAP_DELAY)
        memory = host.read_due(('memory',))
        self.assertEqual(fake.cpu_calls, 0)
        self.assertEqual(fake.memory_calls, 1)
        self.assertEqual(fake.swap_calls, 0)
        self.assertEqual(memory.memory_sampled_wall, fake.after_memory)
        self.assertIsNone(memory.cpu_sampled_wall)
        swap = host.read_due(('swap',))
        self.assertEqual(fake.swap_calls, 1)
        self.assertEqual(swap.swap_sampled_wall, fake.after_swap)
        self.assertIsNone(swap.memory_sampled_wall)

    def test_failed_memory_read_still_stamps_after_the_attempt(self):
        store = self.open_store('mem-error')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare(clock)
        groups = self.host_groups(store)
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        clock.now = WALL + 10.10
        fake.cpu_delay = CPU_DELAY
        fake.memory_delay = MEMORY_DELAY
        fake.swap_delay = SWAP_DELAY
        fake.memory_error = OSError('memory unavailable')
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        memory = self.latest(store, 'memory.used')
        swap = self.latest(store, 'swap.used')
        self.assertEqual(memory['reason'], 'source_error')
        self.assertEqual(memory['observed_at_us'], unix_microseconds(fake.after_memory))
        self.assertEqual(swap['observed_at_us'], unix_microseconds(fake.after_swap))
        self.assertEqual(fake.memory_calls, 2)
        self.assertEqual(fake.cpu_calls, 2)

    def test_plain_substitute_without_fraction_keeps_caller_wall(self):
        store = self.open_store('plain')

        class Plain:
            def read(self):
                return HostReading(
                    cpu_percent=12.5, cpu_ready=True, memory_total=1000,
                    memory_available=400, swap_total=50, swap_used=10)

        host = Plain()
        groups = self.host_groups(store)
        _poll_host(store, groups, host, WALL + 0.25, Log())
        _poll_host(store, groups, host, WALL + 10.50, Log())
        cpu = self.latest(store, 'cpu.utilization')
        memory = self.latest(store, 'memory.used')
        swap = self.latest(store, 'swap.used')
        expected = unix_microseconds(WALL + 10.50)
        self.assertEqual(cpu['observed_at_us'], expected)
        self.assertEqual(memory['observed_at_us'], expected)
        self.assertEqual(swap['observed_at_us'], expected)
        self.assertEqual(cpu['observed_at'], WALL + 10)

    def test_substitute_sampled_wall_without_group_fraction_is_shared(self):
        store = self.open_store('shared')
        stamp = WALL + 10.40

        class Shared:
            def read(self):
                return HostReading(
                    cpu_percent=12.5, cpu_ready=True, memory_total=1000,
                    memory_available=400, swap_total=50, swap_used=10,
                    sampled_wall=stamp)

        host = Shared()
        groups = self.host_groups(store)
        _poll_host(store, groups, host, WALL + 0.25, Log())
        stamp_first = WALL + 0.40
        host.read = lambda: HostReading(
            cpu_percent=12.5, cpu_ready=True, memory_total=1000,
            memory_available=400, swap_total=50, swap_used=10,
            sampled_wall=stamp_first)
        _poll_host(store, groups, host, WALL + 0.25, Log())
        host.read = lambda: HostReading(
            cpu_percent=12.5, cpu_ready=True, memory_total=1000,
            memory_available=400, swap_total=50, swap_used=10,
            sampled_wall=stamp)
        _poll_host(store, groups, host, WALL + 10.10, Log())
        expected = unix_microseconds(stamp)
        self.assertEqual(self.latest(store, 'cpu.utilization')['observed_at_us'], expected)
        self.assertEqual(self.latest(store, 'memory.used')['observed_at_us'], expected)
        self.assertEqual(self.latest(store, 'swap.used')['observed_at_us'], expected)

    def test_clock_fallback_when_substitute_omits_fraction(self):
        store = self.open_store('clock-fallback')
        clock = FakeClock(WALL + 0.25)

        class Plain:
            def read(self):
                clock.advance(0.80)
                return HostReading(
                    cpu_percent=12.5, cpu_ready=True, memory_total=1000,
                    memory_available=400, swap_total=50, swap_used=10)

        host = Plain()
        groups = self.host_groups(store)
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        clock.now = WALL + 10.10
        started = clock.wall()
        _poll_host(store, groups, host, started, Log(), clock=clock)
        expected = unix_microseconds(started + 0.80)
        self.assertEqual(self.latest(store, 'cpu.utilization')['observed_at_us'], expected)
        self.assertEqual(self.latest(store, 'memory.used')['observed_at_us'], expected)
        self.assertNotEqual(expected, unix_microseconds(started))

    def test_failed_cpu_store_rewinds_without_second_cpu_times(self):
        store = self.open_store('rewind')
        clock = FakeClock(WALL + 0.10)
        fake, host = self.prepare(clock)
        groups = self.host_groups(store)
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        clock.now = WALL + 10.10
        _poll_host(store, groups, host, clock.wall(), Log(), clock=clock)
        held = host.hold_cpu_window()
        clock.now = WALL + 20.10
        fake.cpu_delay = CPU_DELAY

        class Fail:
            def __init__(self, inner):
                self._inner = inner
                self.config = inner.config

            def cursor(self, group):
                return self._inner.cursor(group)

            def commit_polls(self, polls):
                raise MetricsStorageError('not stored')

            def commit_poll(self, *args, **kwargs):
                raise MetricsStorageError('not stored')

        _poll_host(Fail(store), groups, host, clock.wall(), Log(), clock=clock)
        self.assertEqual(fake.cpu_calls, 3)
        self.assertEqual(host.hold_cpu_window(), held)
        self.assertEqual(store.cursor('cpu'), WALL + 10)
