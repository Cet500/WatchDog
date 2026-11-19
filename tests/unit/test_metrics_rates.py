import json
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import effective_stages, load_metrics_config
from watch_dog.metrics.extended import collect_smart
from watch_dog.metrics.rates import (
    CoreBook, RateBook, core_observations, disk_observations, network_observations,
    smart_points, split_cpu_time, swap_observations, temperature_observations,
)
from watch_dog.metrics.reader import read_latest
from watch_dog.metrics.storage import MetricsStore


def _disk(read_bytes, write_bytes, read_time, write_time, read_count, write_count):
    return {
        'read_bytes': read_bytes, 'write_bytes': write_bytes,
        'read_time': read_time, 'write_time': write_time,
        'read_count': read_count, 'write_count': write_count,
    }


def _nic(rx, tx, rx_errors=0, tx_errors=0):
    return {'rx_bytes': rx, 'tx_bytes': tx, 'rx_errors': rx_errors, 'tx_errors': tx_errors}


class RateTests(unittest.TestCase):
    def test_disk_rate_waits_for_a_pair_and_restarts_after_a_reset(self):
        book = RateBook()
        devices = [('sda', _disk(100, 50, 10, 20, 2, 1))]
        self.assertEqual(disk_observations(book, devices, 1000), ())
        points = disk_observations(book, [('sda', _disk(300, 50, 1010, 20, 4, 1))], 1005)
        by_metric = {item.metric: item for item in points}
        self.assertEqual(by_metric['disk.read_bytes_per_second'].value, 40)
        self.assertEqual(by_metric['disk.write_bytes_per_second'].value, 0)
        self.assertEqual(by_metric['disk.read_latency_seconds'].value, 0.5)
        self.assertNotIn('disk.write_latency_seconds', by_metric)
        self.assertEqual(by_metric['disk.read_bytes_per_second'].target_id, 'disk:sda')
        self.assertEqual(disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 1010), ())
        restarted = disk_observations(book, [('sda', _disk(50, 0, 0, 0, 1, 0))], 1012)
        self.assertEqual(restarted[0].value, 25)
        stuck = disk_observations(book, [('sda', _disk(80, 0, 0, 0, 3, 0))], 1014)
        self.assertEqual(
            [item.metric for item in stuck],
            ['disk.read_bytes_per_second', 'disk.write_bytes_per_second'])

    def test_one_reset_disk_does_not_drop_another(self):
        book = RateBook()
        first = [('sda', _disk(10, 0, 0, 0, 1, 0)), ('sdb', _disk(10, 0, 0, 0, 1, 0))]
        disk_observations(book, first, 0)
        second = [('sda', _disk(0, 0, 0, 0, 0, 0)), ('sdb', _disk(30, 0, 0, 0, 1, 0))]
        points = disk_observations(book, second, 4)
        self.assertEqual({item.target_id for item in points}, {'disk:sdb'})
        self.assertEqual(points[0].value, 5)

    def test_a_missing_disk_drops_its_baseline_and_leaves_its_neighbor(self):
        book = RateBook()
        disk_observations(book, [
            ('sda', _disk(10, 0, 0, 0, 1, 0)),
            ('sdb', _disk(10, 0, 0, 0, 1, 0)),
        ], 0)
        stayed = disk_observations(book, [('sdb', _disk(30, 0, 0, 0, 1, 0))], 4)
        self.assertEqual({item.target_id for item in stayed}, {'disk:sdb'})
        returned = disk_observations(book, [
            ('sda', _disk(100, 0, 0, 0, 1, 0)),
            ('sdb', _disk(30, 0, 0, 0, 1, 0)),
        ], 8)
        self.assertNotIn('disk:sda', {item.target_id for item in returned})
        later = disk_observations(book, [
            ('sda', _disk(140, 0, 0, 0, 1, 0)),
            ('sdb', _disk(30, 0, 0, 0, 1, 0)),
        ], 12)
        sda = next(item for item in later if item.target_id == 'disk:sda')
        self.assertEqual(sda.value, 10)

    def test_clock_rollback_starts_the_pair_over(self):
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 100)
        self.assertEqual(disk_observations(book, [('sda', _disk(80, 0, 0, 0, 1, 0))], 90), ())
        points = disk_observations(book, [('sda', _disk(100, 0, 0, 0, 1, 0))], 95)
        self.assertEqual(points[0].value, 4)

    def test_swap_and_network_rates_skip_the_first_sample_and_loopback(self):
        book = RateBook()
        self.assertEqual(swap_observations(book, 0, 0, 10), ())
        points = swap_observations(book, 100, 0, 12)
        self.assertEqual([(item.metric, item.value, item.target_id) for item in points], [
            ('swap.in_bytes_per_second', 50, 'host'),
            ('swap.out_bytes_per_second', 0, 'host'),
        ])
        quiet = [('lo', _nic(0, 0)), ('eth0', _nic(0, 0)), ('Loopback Pseudo-Interface 1', _nic(0, 0))]
        moved = [('lo', _nic(1000, 0)), ('eth0', _nic(100, 40, 2, 0)), ('Loopback Pseudo-Interface 1', _nic(9, 9))]
        self.assertEqual(network_observations(book, quiet, 0, None), ())
        selected = network_observations(book, moved, 5, None)
        self.assertEqual({item.target_id for item in selected}, {'nic:eth0'})
        self.assertEqual(selected[0].value, 20)
        self.assertEqual(selected[2].value, 0.4)
        loop = RateBook()
        self.assertEqual(network_observations(loop, [('lo', _nic(0, 0)), ('eth0', _nic(10, 0))], 0, ('LO',)), ())
        kept = network_observations(loop, [('lo', _nic(50, 0)), ('eth0', _nic(90, 0))], 2, ('LO',))
        self.assertEqual([item.target_id for item in kept], ['nic:lo', 'nic:lo', 'nic:lo', 'nic:lo'])
        self.assertEqual(kept[0].value, 25)
        self.assertEqual(network_observations(loop, moved, 5, ()), ())

    def test_core_percent_restarts_when_the_cpu_count_changes(self):
        book = CoreBook()
        self.assertEqual(core_observations(book, [(0, 10)]), ())
        self.assertEqual(core_observations(book, [(0, 10), (0, 10)]), ())
        points = core_observations(book, [(5, 20), (0, 20)])
        self.assertEqual([item.value for item in points], [50.0, 0.0])
        self.assertEqual([item.display_path for item in points], ['cpu0', 'cpu1'])
        self.assertIsNone(book.advance([(20, 25), (0, 25)]))
        recovered = core_observations(book, [(30, 45), (5, 35)])
        self.assertEqual([item.value for item in recovered], [50.0, 50.0])

    def test_guest_time_is_not_added_twice(self):
        busy, total = split_cpu_time({
            'user': 10, 'nice': 0, 'system': 5, 'idle': 85,
            'iowait': 0, 'irq': 0, 'softirq': 0, 'steal': 0,
            'guest': 4, 'guest_nice': 0,
        })
        self.assertEqual((busy, total), (15, 100))

    def test_iowait_is_not_counted_as_core_busy(self):
        def sample(user, idle, iowait):
            return {
                'user': user, 'nice': 0, 'system': 0, 'idle': idle,
                'iowait': iowait, 'irq': 0, 'softirq': 0, 'steal': 0,
            }

        book = CoreBook()
        self.assertEqual(core_observations(book, [split_cpu_time(sample(1, 10, 0))]), ())
        waited = core_observations(book, [split_cpu_time(sample(1, 10, 5))])
        self.assertEqual(waited[0].value, 0.0)
        mixed = core_observations(book, [split_cpu_time(sample(3, 12, 6))])
        self.assertEqual(mixed[0].value, 40.0)

    def test_temperature_skips_a_missing_sensor_and_keeps_a_bad_reading(self):
        self.assertEqual(temperature_observations({}), ())
        self.assertEqual(temperature_observations({'coretemp': [{'label': 'Package', 'current': None}]}), ())
        points = temperature_observations({
            'coretemp': [
                {'label': 'Package', 'current': 42.5},
                {'label': 'Package', 'current': float('nan')},
            ],
        })
        self.assertEqual(points[0].value, 42.5)
        self.assertEqual(points[0].target_id, 'temp:coretemp:Package')
        self.assertEqual(points[1].reason, 'invalid_reading')
        self.assertNotEqual(points[0].target_id, points[1].target_id)

    def test_smart_reads_ata_and_nvme_and_stops_at_the_device_cap(self):
        ata = smart_points({
            'device': {'name': '/dev/sda'},
            'smart_status': {'passed': False},
            'ata_smart_attributes': {'table': [
                {'id': 5, 'raw': {'value': 3}},
                {'id': 197, 'raw': {'value': 1}},
            ]},
        }, '/dev/sda')
        by_metric = {item.metric: item.value for item in ata}
        self.assertEqual(by_metric, {'smart.passed': 0.0, 'smart.reallocated': 3.0, 'smart.pending': 1.0})
        nvme = smart_points({
            'device': {'name': '/dev/nvme0'},
            'nvme_smart_health_information_log': {'critical_warning': 0, 'media_errors': 4},
        }, '/dev/nvme0')
        self.assertEqual({item.metric: item.value for item in nvme}, {
            'smart.passed': 1.0, 'smart.media_errors': 4.0,
        })
        self.assertNotIn('smart.reallocated', {item.metric for item in nvme})
        names = [f'/dev/sd{index}' for index in range(33)]

        def run(args):
            if args[:2] == ['--scan', '-j']:
                return json.dumps({'devices': [{'name': name} for name in names]})
            name = args[-1]
            if name == '/dev/sd1':
                return 'not-json'
            return json.dumps({
                'device': {'name': name},
                'smart_status': {'passed': True},
                'ata_smart_attributes': {'table': [{'id': 5, 'raw': {'value': 0}}]},
            })

        points = collect_smart(run)
        targets = [item.target_id for item in points if item.metric == 'smart.passed']
        self.assertNotIn('smart:/dev/sd32', targets)
        self.assertIn('smart:/dev/sd31', targets)
        broken = next(item for item in points if item.target_id == 'smart:/dev/sd1')
        self.assertEqual(broken.reason, 'source_error')
        self.assertIsNone(broken.value)

    def test_smart_keeps_the_scan_type_and_splits_one_path(self):
        calls = []

        def run(args):
            calls.append(list(args))
            if args[:2] == ['--scan', '-j']:
                return json.dumps({'devices': [
                    {'name': '/dev/sda', 'type': 'sat'},
                    {'name': '/dev/bus/0', 'type': 'megaraid,0'},
                    {'name': '/dev/bus/0', 'type': 'megaraid,1'},
                    {'name': '/dev/sdb', 'type': '-sat'},
                ]})
            return json.dumps({
                'device': {'name': args[-1]},
                'smart_status': {'passed': True},
            })

        points = collect_smart(run)
        self.assertEqual(calls[1], ['-d', 'sat', '-j', '-a', '/dev/sda'])
        self.assertEqual(calls[2], ['-d', 'megaraid,0', '-j', '-a', '/dev/bus/0'])
        self.assertEqual(calls[3], ['-d', 'megaraid,1', '-j', '-a', '/dev/bus/0'])
        self.assertEqual(len(calls), 4)
        by_target = {item.target_id: item for item in points}
        self.assertEqual(by_target['smart:/dev/sda|sat'].value, 1.0)
        self.assertEqual(by_target['smart:/dev/sda|sat'].display_path, '/dev/sda sat')
        self.assertEqual(by_target['smart:/dev/bus/0|megaraid,0'].display_path, '/dev/bus/0 megaraid,0')
        self.assertEqual(by_target['smart:/dev/bus/0|megaraid,1'].display_path, '/dev/bus/0 megaraid,1')
        self.assertEqual(by_target['smart:/dev/sdb'].reason, 'source_error')
        self.assertIsNone(by_target['smart:/dev/sdb'].value)

    def test_a_typed_disk_keeps_its_id_when_the_scan_is_partial(self):
        steps = [
            {'megaraid,0': True, 'megaraid,1': False},
            {'megaraid,0': True},
            {'megaraid,1': False},
            {'megaraid,0': True, 'megaraid,1': False},
        ]
        current = {}

        def run(args):
            if args[:2] == ['--scan', '-j']:
                return json.dumps({'devices': [
                    {'name': '/dev/sda', 'type': dev_type} for dev_type in current
                ]})
            dev_type = args[1]
            return json.dumps({
                'device': {'name': '/dev/sda'},
                'smart_status': {'passed': current[dev_type]},
            })

        seen = []
        for step in steps:
            current.clear()
            current.update(step)
            points = collect_smart(run)
            by_id = {item.target_id: item.value for item in points if item.metric == 'smart.passed'}
            seen.append(by_id)
            self.assertNotIn('smart:/dev/sda', by_id)
            self.assertEqual(by_id, {
                f'smart:/dev/sda|{dev_type}': 1.0 if passed else 0.0
                for dev_type, passed in step.items()
            })
        self.assertEqual(seen[0], seen[3])
        self.assertEqual(seen[1], {'smart:/dev/sda|megaraid,0': 1.0})
        self.assertEqual(seen[2], {'smart:/dev/sda|megaraid,1': 0.0})

    def test_missing_smartctl_is_a_source_error(self):
        def run(_args):
            raise FileNotFoundError('smartctl')

        points = collect_smart(run)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0].reason, 'source_error')
        self.assertEqual(points[0].target_id, 'host')
        self.assertIsNone(points[0].value)

    def test_disk_rate_is_visible_through_the_reader(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        path = root / 'watch-dog-metrics.toml'
        path.write_text('[storage]\npath = "metrics.sqlite3"\n[disk]\ninterval_seconds = 5\n', encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 1000)
        store.commit_poll('disk', 1000, 5, 1000, ())
        points = disk_observations(book, [('sda', _disk(500, 0, 2000, 0, 4, 0))], 1010)
        store.commit_poll('disk', 1010, 5, 1010, points)
        latest = {
            (row['metric'], row['target_id']): row
            for row in read_latest(store.config.storage.path)
        }
        stored = latest['disk.read_bytes_per_second', 'disk:sda']
        self.assertEqual(stored['value'], 50)
        self.assertEqual(stored['unit'], 'bytes_per_second')
        self.assertEqual(latest['disk.read_latency_seconds', 'disk:sda']['value'], 0.5)
        profile = effective_stages(3600, store.config.storage.stages)
        self.assertEqual([(stage.start_age_seconds, stage.bucket_seconds) for stage in profile], [(0, 3600)])

    def test_adapter_reads_raw_counters_and_forgets_a_missing_name(self):
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch
        import psutil
        from watch_dog.metrics.extended import ExtendedSources

        disks = {}
        nics = {}
        calls = []

        def disk_io_counters(perdisk=False, nowrap=True):
            calls.append(('disk', perdisk, nowrap))
            return dict(disks)

        def net_io_counters(pernic=False, nowrap=True):
            calls.append(('net', pernic, nowrap))
            return dict(nics)

        def disk(read_bytes, read_count=1, read_time=0):
            return SimpleNamespace(
                read_bytes=read_bytes, write_bytes=0, read_time=read_time, write_time=0,
                read_count=read_count, write_count=0)

        def nic(rx):
            return SimpleNamespace(bytes_recv=rx, bytes_sent=0, errin=0, errout=0)

        config = SimpleNamespace(network_include=None)
        sources = ExtendedSources()
        with patch.object(psutil, 'disk_io_counters', disk_io_counters), \
                patch.object(psutil, 'net_io_counters', net_io_counters):
            disks['sda'] = disk(200)
            self.assertEqual(sources.read('disk', config, 0), ())
            disks['sda'] = disk(20)
            self.assertEqual(sources.read('disk', config, 5), ())
            disks['sda'] = disk(40)
            self.assertEqual(sources.read('disk', config, 10)[0].value, 4)
            disks.clear()
            self.assertEqual(sources.read('disk', config, 15), ())
            disks['sda'] = disk(1000)
            self.assertEqual(sources.read('disk', config, 20), ())
            disks['sda'] = disk(1100)
            self.assertEqual(sources.read('disk', config, 25)[0].value, 20)

            nics['eth0'] = nic(500)
            self.assertEqual(sources.read('network', config, 0), ())
            nics['eth0'] = nic(1000)
            self.assertEqual(sources.read('network', config, 5)[0].value, 100)
            nics.clear()
            self.assertEqual(sources.read('network', config, 10), ())
            nics['eth0'] = nic(100)
            self.assertEqual(sources.read('network', config, 15), ())
            nics['eth0'] = nic(150)
            self.assertEqual(sources.read('network', config, 20)[0].value, 10)
        self.assertIn(('disk', True, False), calls)
        self.assertIn(('net', True, False), calls)

        def refuse():
            raise AssertionError('Windows sin/sout are not a measurement')

        windows = ExtendedSources()
        with patch.object(sys, 'platform', 'win32'), patch.object(psutil, 'swap_memory', refuse):
            self.assertEqual(windows.read('swap_activity', config, 0), ())
            self.assertEqual(windows.read('swap_activity', config, 5), ())

        class Measured:
            sin = 0
            sout = 0

        measured = ExtendedSources()
        with patch.object(sys, 'platform', 'linux'), patch.object(psutil, 'swap_memory', lambda: Measured()):
            self.assertEqual(measured.read('swap_activity', config, 0), ())
            quiet = measured.read('swap_activity', config, 5)
        self.assertEqual([item.value for item in quiet], [0.0, 0.0])


if __name__ == '__main__':
    unittest.main()
