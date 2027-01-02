"""Fast-group stamps and network/swap rates follow the counter read.

A delayed diskstats or group read must not leave cycle-start wall on
observed_at. Network and swap divide by the monotonic gap between those
counter snapshots. Disk, slots, fake call signatures, idle zeros and cores
rollback stay on the previous contracts.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import CounterPoll, ExtendedSources
from watch_dog.metrics.runner import poll_fast_groups
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStorageError, MetricsStore, unix_microseconds


WALL = 1_700_000_000.0
DELAY = 21.17
STEP = 5.0
NIC_DELTA = 500.0
SWAP_DELTA = 250.0

OFF_HOST = ''.join(
    f'[{name}]\nenabled = false\n' for name in (
        'cpu', 'memory', 'swap', 'volumes', 'smart'))
TOML = (
    '[storage]\npath = "metrics.sqlite3"\n'
    '[disk]\nenabled = true\ninterval_seconds = 5\ninclude = ["sda"]\n'
    '[swap_activity]\nenabled = true\ninterval_seconds = 5\n'
    '[network]\nenabled = true\ninterval_seconds = 5\ninclude = ["eth0"]\n'
    'external = []\ndocker = []\n'
    '[cores]\nenabled = true\ninterval_seconds = 5\n'
    '[temperature]\nenabled = true\ninterval_seconds = 5\n'
    '[pressure]\nenabled = true\ninterval_seconds = 5\n'
    + OFF_HOST
)


class Log:
    def line(self, _text):
        return None


class Clock:
    def __init__(self, now=WALL):
        self.mono = 0.0
        self.now = float(now)

    def monotonic(self):
        return self.mono

    def wall(self):
        return self.now

    def sleep(self, seconds, stop):
        self.advance(seconds)

    def advance(self, seconds):
        self.mono += seconds
        self.now += seconds


class MetricsRateTimestampsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.nic_reads = 0
        self.swap_reads = 0
        self.core_reads = 0
        self.hang_disk = False
        self.hang_network = False
        self.hang_swap = False
        self.clock = None

    def config(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-metrics.toml'
        path.write_text(TOML, encoding='utf-8')
        return load_metrics_config(path)

    def open(self, name):
        store = MetricsStore(self.config(name))
        self.addCleanup(store.close)
        return store

    def groups(self, store):
        wanted = ('disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure')
        return tuple(group for group in store.config.groups if group.name in wanted)

    def latest(self, store, metric, target):
        return store.conn.execute(
            'SELECT observed_at, observed_at_us, value FROM latest '
            'WHERE metric=? AND target_id=?',
            (metric, target)).fetchone()

    def diskstats(self):
        if self.hang_disk:
            self.hang_disk = False
            self.clock.advance(DELAY)
        return '8 0 sda 0 0 0 0 0 0 0 0 0 0 0\n'

    def network(self):
        if self.hang_network:
            self.hang_network = False
            self.clock.advance(DELAY)
        self.nic_reads += 1
        rx = 0.0 if self.nic_reads == 1 else NIC_DELTA
        return [('eth0', {
            'rx_bytes': rx, 'tx_bytes': 0, 'rx_errors': 0, 'tx_errors': 0,
        })]

    def swap(self):
        if self.hang_swap:
            self.hang_swap = False
            self.clock.advance(DELAY)
        self.swap_reads += 1
        sin = 0.0 if self.swap_reads == 1 else SWAP_DELTA
        return sin, 0.0

    def cores(self):
        self.core_reads += 1
        busy = 0.0 if self.core_reads == 1 else 2.0
        total = 10.0 if self.core_reads == 1 else 20.0
        return ((busy, total),)

    def patches(self):
        return (
            patch('watch_dog.metrics.extended.sys', SimpleNamespace(platform='linux')),
            patch('watch_dog.metrics.extended._read_proc_diskstats', self.diskstats),
            patch('watch_dog.metrics.extended.read_disk_identity', lambda *_args: None),
            patch('watch_dog.metrics.extended._is_loop_disk', lambda *_args: False),
            patch('watch_dog.metrics.extended._network_devices', self.network),
            patch('watch_dog.metrics.extended._linux_links', lambda: {}),
            patch('watch_dog.metrics.extended._swap_counters', self.swap),
            patch('watch_dog.metrics.extended._core_samples', self.cores),
            patch('watch_dog.metrics.extended._temperatures', lambda: {
                'chip': [SimpleNamespace(label='t', current=41.5)]}),
            patch('watch_dog.metrics.extended.read_pressure', lambda: (
                Observation('pressure.cpu.some.avg10', 1.25, None),)),
        )

    def poll(self, store, sources, wall):
        poll_fast_groups(
            store, self.groups(store), sources, store.config, wall, Log(),
            combine=True, clock=self.clock)

    def primed(self, name):
        store = self.open(name)
        self.clock = Clock()
        sources = ExtendedSources(self.clock)
        sources.bind_clock(self.clock)
        stack = self.patches()
        for item in stack:
            item.start()
            self.addCleanup(item.stop)
        self.poll(store, sources, self.clock.wall())
        self.clock.advance(STEP)
        return store, sources

    def assert_stamp(self, row, sample_wall):
        self.assertIsNotNone(row)
        self.assertEqual(row['observed_at'], int(sample_wall))
        self.assertEqual(row['observed_at_us'], unix_microseconds(sample_wall))
        self.assertNotEqual(row['observed_at_us'], unix_microseconds(WALL + STEP))

    def test_diskstats_delay_stamps_later_groups_and_uses_monotonic_rates(self):
        store, sources = self.primed('disk-delay')
        started = self.clock.wall()
        self.hang_disk = True
        self.poll(store, sources, started)
        sample_wall = WALL + STEP + DELAY
        elapsed = STEP + DELAY
        self.assertEqual(started, WALL + STEP)
        self.assertGreaterEqual(self.clock.wall(), sample_wall)
        self.assertEqual(store.cursor('network'), int(started) // 5 * 5)
        self.assertEqual(store.cursor('swap_activity'), int(started) // 5 * 5)
        self.assertEqual(store.cursor('cores'), int(started) // 5 * 5)
        net = self.latest(store, 'net.rx_bytes_per_second', 'nic:eth0')
        swap = self.latest(store, 'swap.in_bytes_per_second', 'host')
        cores = self.latest(store, 'cpu.core.utilization', 'cpu:0')
        temp = self.latest(store, 'temperature.celsius', 'temp:chip:t')
        pressure = self.latest(store, 'pressure.cpu.some.avg10', 'host')
        disk = self.latest(store, 'disk.coverage_seconds', 'disk:sda')
        self.assert_stamp(net, sample_wall)
        self.assert_stamp(swap, sample_wall)
        self.assert_stamp(cores, sample_wall)
        self.assert_stamp(temp, sample_wall)
        self.assert_stamp(pressure, sample_wall)
        self.assertAlmostEqual(disk['value'], elapsed)
        self.assertAlmostEqual(net['value'], NIC_DELTA / elapsed)
        self.assertAlmostEqual(swap['value'], SWAP_DELTA / elapsed)
        self.assertNotAlmostEqual(net['value'], NIC_DELTA / STEP)
        self.assertNotAlmostEqual(swap['value'], SWAP_DELTA / STEP)
        self.assertAlmostEqual(self.latest(store, 'swap.out_bytes_per_second', 'host')['value'], 0.0)
        self.assertEqual(self.nic_reads, 2)
        self.assertEqual(self.swap_reads, 2)

    def test_own_network_and_swap_reads_use_post_counter_time(self):
        store, sources = self.primed('own-delay')
        started = self.clock.wall()
        self.hang_swap = True
        self.hang_network = True
        self.poll(store, sources, started)
        swap_wall = WALL + STEP + DELAY
        net_wall = WALL + STEP + DELAY + DELAY
        self.assertEqual(store.cursor('swap_activity'), int(started) // 5 * 5)
        self.assertEqual(store.cursor('network'), int(started) // 5 * 5)
        swap = self.latest(store, 'swap.in_bytes_per_second', 'host')
        net = self.latest(store, 'net.rx_bytes_per_second', 'nic:eth0')
        cores = self.latest(store, 'cpu.core.utilization', 'cpu:0')
        self.assert_stamp(swap, swap_wall)
        self.assert_stamp(net, net_wall)
        self.assert_stamp(cores, net_wall)
        self.assertAlmostEqual(swap['value'], SWAP_DELTA / (STEP + DELAY))
        self.assertAlmostEqual(net['value'], NIC_DELTA / (STEP + DELAY + DELAY))
        self.assertNotAlmostEqual(net['value'], NIC_DELTA / STEP)

    def test_repeated_clock_does_not_emit_negative_rates(self):
        store, sources = self.primed('repeat')
        self.poll(store, sources, self.clock.wall())
        before_net = self.latest(store, 'net.rx_bytes_per_second', 'nic:eth0')
        before_swap = self.latest(store, 'swap.in_bytes_per_second', 'host')
        self.assertGreater(before_net['value'], 0.0)
        self.assertGreater(before_swap['value'], 0.0)
        frozen_mono = self.clock.mono
        self.clock.now += STEP
        self.poll(store, sources, self.clock.wall())
        self.assertEqual(self.clock.mono, frozen_mono)
        after_net = self.latest(store, 'net.rx_bytes_per_second', 'nic:eth0')
        after_swap = self.latest(store, 'swap.in_bytes_per_second', 'host')
        for row in (after_net, after_swap):
            if row is not None and row['value'] is not None:
                self.assertGreaterEqual(row['value'], 0.0)
        rates = [
            row['value_max'] for row in store.windows()
            if row['metric'] in (
                'net.rx_bytes_per_second', 'swap.in_bytes_per_second')
            and row['value_max'] is not None]
        self.assertTrue(rates)
        self.assertTrue(all(value >= 0.0 for value in rates))

    def test_unbound_network_and_swap_keep_the_explicit_at_stamp(self):
        sources = ExtendedSources()
        config = SimpleNamespace(
            disk_include=('sda',), network_include=('eth0',),
            network_external=(), network_docker=())
        self.clock = Clock()
        stack = self.patches()
        for item in stack:
            item.start()
            self.addCleanup(item.stop)
        self.assertEqual(sources.read('swap_activity', config, 0), ())
        first = sources.read_counters('network', config, 0)
        self.clock.advance(DELAY)
        swap = sources.read('swap_activity', config, 5)
        second = sources.read_counters('network', config, 5)
        self.assertIsNone(first.sampled_mono)
        self.assertIsNone(second.sampled_mono)
        self.assertEqual(swap[0].value, SWAP_DELTA / 5)
        rates = {point.metric: point.value for point in second.observations
                 if point.target_id == 'nic:eth0'}
        self.assertEqual(rates['net.rx_bytes_per_second'], NIC_DELTA / 5)

    def test_simple_fake_keeps_read_signature_and_cycle_slot(self):
        store = self.open('fake')
        self.clock = Clock(WALL + 0.25)
        seen = []

        class Fake:
            def read_counters(self, group, config, at):
                seen.append((group, at))
                if group == 'disk':
                    return CounterPoll(
                        (Observation('disk.in_flight', 0, None, 'disk:sda', 'sda'),),
                        {'sda': True}, ())
                return CounterPoll(
                    (Observation('net.rx_bytes_per_second', 0, None, 'nic:eth0', 'eth0'),),
                    {'eth0': True}, ())

            def read(self, group, config, at):
                seen.append((group, at))
                if group == 'swap_activity':
                    return (
                        Observation('swap.in_bytes_per_second', 0, None),
                        Observation('swap.out_bytes_per_second', 0, None),
                    )
                if group == 'cores':
                    return (Observation('cpu.core.utilization', 0, None, 'cpu:0', 'cpu0'),)
                if group == 'temperature':
                    return (Observation('temperature.celsius', 40, None, 'temp:cpu', 'cpu'),)
                if group == 'pressure':
                    return (Observation('pressure.cpu.some.avg10', 0, None),)
                raise AssertionError(group)

        poll_fast_groups(
            store, self.groups(store), Fake(), store.config, self.clock.wall(), Log(),
            clock=self.clock)
        self.assertEqual(
            [item[0] for item in seen],
            ['disk', 'swap_activity', 'network', 'cores', 'temperature', 'pressure'])
        self.assertTrue(all(item[1] == WALL + 0.25 for item in seen))
        self.assertEqual(store.cursor('network'), int(WALL + 0.25) // 5 * 5)
        row = self.latest(store, 'swap.in_bytes_per_second', 'host')
        self.assertEqual(row['value'], 0.0)
        self.assertEqual(row['observed_at'], int(WALL + 0.25))

    def test_failed_cores_store_rewinds_without_changing_slot_rule(self):
        store, sources = self.primed('rewind')
        held = sources.hold_cores_window()
        self.clock.advance(STEP)
        started = self.clock.wall()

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

        poll_fast_groups(
            Fail(store), self.groups(store), sources, store.config, started, Log(),
            clock=self.clock)
        self.assertEqual(sources.hold_cores_window(), held)
        self.assertEqual(store.cursor('cores'), int(WALL) // 5 * 5)
