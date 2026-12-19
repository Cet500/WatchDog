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
        stuck_names = [item.metric for item in stuck]
        self.assertEqual(stuck_names[:2], [
            'disk.read_bytes_per_second', 'disk.write_bytes_per_second'])
        self.assertNotIn('disk.read_latency_seconds', stuck_names)
        self.assertNotIn('disk.read_time_seconds', stuck_names)
        self.assertNotIn('disk.read_time_completions', stuck_names)
        stuck_by_metric = {item.metric: item for item in stuck}
        self.assertEqual(stuck_by_metric['disk.read_completions'].value, 2)
        self.assertEqual(stuck_by_metric['disk.write_completions'].value, 0)
        self.assertEqual(stuck_by_metric['disk.write_time_seconds'].value, 0)

    def test_disk_read_latency_is_not_clipped_by_the_poll_period(self):
        book = RateBook()
        self.assertEqual(disk_observations(book, [('sda', _disk(100, 50, 10, 20, 2, 1))], 1000), ())
        points = disk_observations(book, [('sda', _disk(100, 50, 24294, 20, 4, 1))], 1005)
        by_metric = {item.metric: item for item in points}
        self.assertEqual(by_metric['disk.read_latency_seconds'].value, 12.142)
        self.assertNotIn('disk.write_latency_seconds', by_metric)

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

    def test_idle_core_rounding_does_not_drop_the_snapshot(self):
        idle_core = {
            'user': 519.84, 'nice': 0, 'system': 547.24, 'idle': 3776.87,
            'iowait': 234.99, 'irq': 0, 'softirq': 120.36, 'steal': 0,
            'guest': 0, 'guest_nice': 0,
        }
        book = CoreBook()
        self.assertEqual(core_observations(book, [split_cpu_time(idle_core), (10, 50)]), ())

        idle_core['idle'] = 3780.98
        points = core_observations(book, [split_cpu_time(idle_core), (12, 55)])
        self.assertEqual([point.value for point in points], [0.0, 40.0])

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

    def test_smart_open_denial_other_open_failure_and_bad_health_differ(self):
        def run(args):
            if args[0] == '--scan':
                return json.dumps({'devices': [{'name': '/dev/' + name} for name in ('a', 'b', 'c', 'd')]})
            name = args[-1]
            if name == '/dev/c':
                return json.dumps({'smartctl': {'exit_status': 8}, 'smart_status': {'passed': False}})
            error = {'/dev/a': 'Permission denied', '/dev/b': 'No such device',
                     '/dev/d': 'Operation not permitted'}[name]
            return json.dumps({
                'smartctl': {'exit_status': 2, 'messages': [
                    {'string': f'Smartctl open device: {name} failed: {error}', 'severity': 'error'}]},
                'smart_status': {'passed': True},
            })

        self.assertEqual(
            [(point.target_id, point.value, point.reason) for point in collect_smart(run)],
            [('smart:/dev/a', None, 'permission_denied'), ('smart:/dev/b', None, 'source_error'),
             ('smart:/dev/c', 0.0, None), ('smart:/dev/d', None, 'permission_denied')])

    def test_smart_autodetect_retries_only_single_generic_scsi_with_unsupported_health(self):
        devices = [
            ('/dev/fallback', 'scsi'), ('/dev/denied', 'scsi'), ('/dev/failed', 'scsi'),
            ('/dev/shared', 'scsi'), ('/dev/shared', 'sat'), ('/dev/typed', 'ata'),
            ('/dev/unchanged', 'scsi'), ('/dev/retry-denied', 'scsi'), ('/dev/unknown', 'scsi'),
        ]
        calls = []

        def health(passed, count):
            return {
                'device': {'name': '/dev/fallback', 'type': 'sat'},
                'smart_status': {'passed': passed},
                'ata_smart_attributes': {'table': [{'id': 5, 'raw': {'value': count}}]},
            }

        def run(args):
            if args[0] == '--scan':
                return json.dumps({'devices': [{'name': name, 'type': kind} for name, kind in devices]})
            kind, name = args[1], args[-1]
            calls.append((name, kind))
            if kind == 'auto':
                if name == '/dev/retry-denied':
                    from watch_dog.metrics.extended import _SmartOpenDenied
                    raise _SmartOpenDenied
                return json.dumps(health(True, 2) if name == '/dev/fallback' else {})
            unsupported = {'smartctl': {'exit_status': 4}, 'smart_support': {'available': False}}
            if name == '/dev/denied':
                unsupported['smartctl'] = {'exit_status': 2, 'messages': [
                    {'string': f'Smartctl open device: {name} failed: Operation not permitted'}]}
            elif name == '/dev/failed':
                unsupported.update(health(False, 4))
            elif name in ('/dev/unchanged', '/dev/retry-denied'):
                unsupported['ata_smart_attributes'] = health(True, 7)['ata_smart_attributes']
            elif name == '/dev/unknown':
                unsupported.pop('smart_support')
            return json.dumps(unsupported)

        points = {(point.target_id, point.metric): (point.value, point.reason) for point in collect_smart(run)}
        self.assertEqual(points['smart:/dev/fallback|scsi', 'smart.passed'], (1, None))
        self.assertEqual(points['smart:/dev/fallback|scsi', 'smart.reallocated'], (2, None))
        self.assertEqual(points['smart:/dev/denied|scsi', 'smart.passed'], (None, 'permission_denied'))
        self.assertEqual(points['smart:/dev/failed|scsi', 'smart.passed'], (0, None))
        self.assertEqual(points['smart:/dev/unchanged|scsi', 'smart.passed'], (None, 'source_error'))
        self.assertEqual(points['smart:/dev/unchanged|scsi', 'smart.reallocated'], (7, None))
        self.assertEqual(points['smart:/dev/retry-denied|scsi', 'smart.passed'], (None, 'permission_denied'))
        self.assertEqual(points['smart:/dev/retry-denied|scsi', 'smart.reallocated'], (7, None))
        self.assertEqual([name for name, kind in calls if kind == 'auto'],
                         ['/dev/fallback', '/dev/unchanged', '/dev/retry-denied'])

    def test_linux_census_filters_confirmed_loop_and_veth_and_respects_overrides(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources

        disks = [('odd', _disk(10, 0, 0, 0, 0, 0)),
                 ('loop23', _disk(10, 0, 0, 0, 0, 0))]
        nics = [(name, dict(rx_bytes=0, tx_bytes=0, rx_errors=0, tx_errors=0))
                for name in ('peer0', 'veth-looking', 'br0', 'bond0', 'vlan10')]
        cfg = SimpleNamespace(
            disk_include=None, network_include=None, network_external=None, network_docker=None)
        sources = ExtendedSources()
        with patch('watch_dog.metrics.extended._disk_devices', return_value=disks), \
                patch('watch_dog.metrics.extended._network_devices', return_value=nics), \
                patch.object(__import__('sys'), 'platform', 'linux'), \
                patch.object(Path, 'is_dir', lambda path: path.as_posix().endswith('/odd/loop')), \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=json.dumps([
                    {'ifname': 'peer0', 'linkinfo': {'info_kind': 'veth'}},
                    {'ifname': 'br0', 'linkinfo': {'info_kind': 'bridge'}},
                    {'ifname': 'bond0', 'linkinfo': {'info_kind': 'bond'}},
                    {'ifname': 'vlan10', 'linkinfo': {'info_kind': 'vlan'}},
                ]))):
            sources.read('disk', cfg, 0)
            self.assertEqual(
                {point.target_id for point in sources.read('disk', cfg, 5) if point.value is not None},
                {'disk:loop23'})
            sources.read('network', cfg, 0)
            self.assertEqual(
                {point.target_id for point in sources.read('network', cfg, 5)
                 if point.value is not None and point.target_id.startswith('nic:')},
                {'nic:veth-looking', 'nic:br0', 'nic:bond0', 'nic:vlan10'})
            cfg.network_include = ('peer0',)
            self.assertFalse(any(point.target_id == 'nic:peer0' and point.value is not None
                                 for point in sources.read('network', cfg, 10)))
            self.assertIn('nic:peer0', {point.target_id for point in sources.read('network', cfg, 15)})
            cfg.disk_include = ('odd',)
            sources.read('disk', cfg, 10)
            self.assertEqual(
                {point.target_id for point in sources.read('disk', cfg, 15) if point.value is not None},
                {'disk:odd'})
            cfg.disk_include = ()
            self.assertFalse(sources.read('disk', cfg, 20))
            cfg.disk_include = ('odd',)
            self.assertFalse(sources.read('disk', cfg, 25))

    def test_network_summary_uses_one_slot_and_rejects_a_bridge_and_its_member(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources

        cfg = SimpleNamespace(network_include=None, network_external=('eth0', 'eth1'),
                              network_docker=('br0', 'port0'))
        sources = ExtendedSources()

        def counters(rx, tx):
            return dict(rx_bytes=rx, tx_bytes=tx, rx_errors=0, tx_errors=0)

        def summary():
            return {point.target_id + '/' + point.metric: point for point in
                    sources.read('network', cfg, now) if point.target_id.startswith('net-group:')}

        links = [
            {'ifname': 'eth0'}, {'ifname': 'eth1'},
            {'ifname': 'br0', 'linkinfo': {'info_kind': 'bridge'}},
            {'ifname': 'port0', 'master': 'br0'},
        ]
        baseline = [('eth0', counters(0, 0)), ('eth1', counters(0, 0)),
                    ('br0', counters(0, 0)), ('port0', counters(0, 0))]
        complete = [('eth0', counters(30, 50)), ('eth1', counters(20, 100)),
                    ('br0', counters(30, 50)), ('port0', counters(30, 50))]
        partial = [('eth0', counters(80, 150))]
        with patch.object(__import__('sys'), 'platform', 'linux'), \
                patch('watch_dog.metrics.extended._network_devices', side_effect=(baseline, complete, partial)), \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=json.dumps(links))):
            now = 0
            summary()
            now = 5
            points = summary()
            rx = points['net-group:external/net.group.rx_bytes_per_second']
            self.assertEqual((rx.value, rx.metadata), (10.0, {'available': 2, 'total': 2}))
            tx = points['net-group:external/net.group.tx_bytes_per_second']
            self.assertEqual(tx.value, 30.0)
            docker = points['net-group:docker/net.group.rx_bytes_per_second']
            self.assertIsNone(docker.value)
            self.assertEqual(docker.reason, 'overlapping_sources')
            now = 10
            rx = summary()['net-group:external/net.group.rx_bytes_per_second']
            self.assertIsNone(rx.value)
            self.assertEqual((rx.reason, rx.metadata), ('partial', {'available': 1, 'total': 2}))

    def test_auto_external_counts_a_physical_link_without_counters(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources

        cfg = SimpleNamespace(network_include=None, network_external=None, network_docker=None)
        sources = ExtendedSources()
        counters = dict(rx_bytes=20, tx_bytes=10, rx_errors=0, tx_errors=0)
        links = {'eth0': {}, 'eth1': {}}

        with patch.object(__import__('sys'), 'platform', 'linux'), \
                patch('watch_dog.metrics.extended._network_devices', return_value=[('eth0', counters)]), \
                patch('watch_dog.metrics.extended._linux_links', return_value=links), \
                patch.object(Path, 'exists', lambda path: path.name == 'device'):
            sources.read('network', cfg, 0)
            rx, = [point for point in sources.read('network', cfg, 5)
                   if point.target_id == 'net-group:external' and '.rx_' in point.metric]
            self.assertEqual((rx.value, rx.reason, rx.metadata),
                             (None, 'partial', {'available': 1, 'total': 2}))

    def test_renamed_nic_starts_a_new_series_and_auto_follows_one_physical_link(self):
        import shutil
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources
        from watch_dog.metrics.reader import read_history
        from watch_dog.metrics.sources import Observation

        bridges = ('br-a', 'br-b')
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        net = root / 'net'

        def layout(*physical):
            if net.exists():
                shutil.rmtree(net)
            for name in physical:
                (net / name / 'device').mkdir(parents=True)
            for name in bridges:
                (net / name / 'bridge').mkdir(parents=True)
            (net / 'veth0').mkdir(parents=True)

        def link(name, kind=None):
            item = {'ifname': name}
            if kind:
                item['linkinfo'] = {'info_kind': kind}
            return item

        links = []
        devices = []

        def run_ip(*_args, **_kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps(links))

        def nic_points(poll):
            return {point.target_id: point for point in poll.observations
                    if point.metric == 'net.rx_bytes_per_second'}

        def group_point(poll, group, metric):
            target = f'net-group:{group}'
            return next(point for point in poll.observations
                        if point.target_id == target and point.metric == metric)

        layout('enp6s0')
        links[:] = [link('enp6s0'), link('br-a', 'bridge'), link('br-b', 'bridge'), link('veth0', 'veth')]
        devices.append([
            ('enp6s0', _nic(1000, 500)),
            ('br-a', _nic(0, 0)), ('br-b', _nic(0, 0)), ('veth0', _nic(9, 9)),
        ])
        fixed = SimpleNamespace(
            network_include=('enp6s0', 'br-a', 'br-b'),
            network_external=('enp6s0',),
            network_docker=bridges)
        sources = ExtendedSources()
        with patch.object(__import__('sys'), 'platform', 'linux'), \
                patch('watch_dog.metrics.extended._SYS_NETWORK', net), \
                patch('watch_dog.metrics.extended._network_devices', side_effect=lambda: devices[-1]), \
                patch('subprocess.run', side_effect=run_ip):
            sources.read_counters('network', fixed, 0)
            devices.append([
                ('enp5s0', _nic(50, 30)),
                ('br-a', _nic(0, 0)), ('br-b', _nic(0, 0)), ('veth0', _nic(9, 9)),
            ])
            links[:] = [link('enp5s0'), link('br-a', 'bridge'), link('br-b', 'bridge'), link('veth0', 'veth')]
            renamed = sources.read_counters('network', fixed, 10)
            names = nic_points(renamed)
            self.assertNotIn('nic:enp6s0', names)
            self.assertNotIn('nic:enp5s0', names)
            self.assertNotIn('nic:veth0', names)
            external = group_point(renamed, 'external', 'net.group.rx_bytes_per_second')
            self.assertIsNone(external.value)
            self.assertEqual((external.reason, external.metadata), ('partial', {'available': 0, 'total': 1}))
            docker = group_point(renamed, 'docker', 'net.group.rx_bytes_per_second')
            self.assertEqual((docker.value, docker.reason, docker.metadata),
                             (0.0, None, {'available': 2, 'total': 2}))
            fixed.network_include = ('enp5s0', 'br-a', 'br-b')
            fixed.network_external = ('enp5s0',)
            baseline = sources.read_counters('network', fixed, 15)
            self.assertNotIn('nic:enp5s0', nic_points(baseline))
            devices.append([
                ('enp5s0', _nic(550, 280)),
                ('br-a', _nic(0, 0)), ('br-b', _nic(0, 0)), ('veth0', _nic(9, 9)),
            ])
            rated = sources.read_counters('network', fixed, 20)
            rx = nic_points(rated)['nic:enp5s0']
            tx = next(point for point in rated.observations
                      if point.target_id == 'nic:enp5s0' and point.metric == 'net.tx_bytes_per_second')
            self.assertEqual((rx.value, tx.value), (100.0, 50.0))
            external = group_point(rated, 'external', 'net.group.rx_bytes_per_second')
            external_tx = group_point(rated, 'external', 'net.group.tx_bytes_per_second')
            self.assertEqual((external.value, external.reason), (100.0, None))
            self.assertEqual(external_tx.value, 50.0)
            self.assertEqual(group_point(rated, 'docker', 'net.group.rx_bytes_per_second').value, 0.0)

            layout('enp6s0')
            links[:] = [link('enp6s0'), link('br-a', 'bridge'), link('br-b', 'bridge'), link('veth0', 'veth')]
            devices.append([
                ('enp6s0', _nic(1000, 500)),
                ('br-a', _nic(0, 0)), ('br-b', _nic(0, 0)), ('veth0', _nic(40, 40)),
            ])
            auto = SimpleNamespace(network_include=None, network_external=None, network_docker=bridges)
            detected = ExtendedSources()
            detected.read_counters('network', auto, 0)
            layout('enp5s0')
            links[:] = [link('enp5s0'), link('br-a', 'bridge'), link('br-b', 'bridge'), link('veth0', 'veth')]
            devices.append([
                ('enp5s0', _nic(50, 30)),
                ('br-a', _nic(0, 0)), ('br-b', _nic(0, 0)), ('veth0', _nic(80, 80)),
            ])
            first = detected.read_counters('network', auto, 5)
            self.assertNotIn('nic:enp6s0', nic_points(first))
            self.assertNotIn('nic:enp5s0', nic_points(first))
            self.assertNotIn('nic:veth0', nic_points(first))
            waiting = group_point(first, 'external', 'net.group.rx_bytes_per_second')
            self.assertEqual((waiting.value, waiting.reason, waiting.metadata),
                             (None, 'partial', {'available': 0, 'total': 1}))
            devices.append([
                ('enp5s0', _nic(550, 280)),
                ('br-a', _nic(0, 0)), ('br-b', _nic(0, 0)), ('veth0', _nic(80, 80)),
            ])
            followed = detected.read_counters('network', auto, 10)
            self.assertEqual(nic_points(followed)['nic:enp5s0'].value, 100.0)
            followed_tx = next(point for point in followed.observations
                               if point.target_id == 'nic:enp5s0' and point.metric == 'net.tx_bytes_per_second')
            self.assertEqual(followed_tx.value, 50.0)
            external = group_point(followed, 'external', 'net.group.rx_bytes_per_second')
            self.assertEqual((external.value, external.reason, external.metadata),
                             (100.0, None, {'available': 1, 'total': 1}))
            self.assertEqual(group_point(followed, 'docker', 'net.group.rx_bytes_per_second').value, 0.0)
            self.assertNotIn('nic:veth0', nic_points(followed))

        path = root / 'watch-dog-metrics.toml'
        path.write_text('[storage]\npath = "metrics.sqlite3"\n[network]\ninterval_seconds = 5\n', encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        store.commit_poll('network', 1000, 5, 1000, (
            Observation('net.rx_bytes_per_second', 10, None, 'nic:enp6s0', 'enp6s0'),))
        store.commit_poll('network', 1005, 5, 1005, (
            Observation('net.rx_bytes_per_second', 100, None, 'nic:enp5s0', 'enp5s0'),),
            counter_targets={'enp5s0': True, 'br-a': True, 'br-b': True})
        database = store.config.storage.path
        self.assertEqual([row['max'] for row in read_history(database, 'net.rx_bytes_per_second', 'nic:enp6s0')], [10])
        self.assertEqual([row['max'] for row in read_history(database, 'net.rx_bytes_per_second', 'nic:enp5s0')], [100])
        old = next(row for row in read_latest(database) if row['target_id'] == 'nic:enp6s0')
        self.assertEqual(old['reason'], 'missing')

    def test_auto_external_also_counts_a_second_standalone_nic(self):
        import shutil
        from types import SimpleNamespace
        from unittest.mock import patch
        from watch_dog.metrics.extended import ExtendedSources

        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        net = root / 'net'
        for name in ('enp5s0', 'enp7s0'):
            (net / name / 'device').mkdir(parents=True)
        links = [
            {'ifname': 'enp5s0'},
            {'ifname': 'enp7s0'},
        ]
        stages = [
            [('enp5s0', _nic(50, 30)), ('enp7s0', _nic(0, 0))],
            [('enp5s0', _nic(550, 280)), ('enp7s0', _nic(100, 0))],
        ]
        cfg = SimpleNamespace(network_include=None, network_external=None, network_docker=None)
        sources = ExtendedSources()
        with patch.object(__import__('sys'), 'platform', 'linux'), \
                patch('watch_dog.metrics.extended._SYS_NETWORK', net), \
                patch('watch_dog.metrics.extended._network_devices', side_effect=stages), \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=json.dumps(links))):
            sources.read_counters('network', cfg, 0)
            poll = sources.read_counters('network', cfg, 5)
        external = next(point for point in poll.observations
                        if point.target_id == 'net-group:external'
                        and point.metric == 'net.group.rx_bytes_per_second')
        self.assertEqual((external.value, external.reason, external.metadata),
                         (120.0, None, {'available': 2, 'total': 2}))
        nics = {point.target_id: point.value for point in poll.observations
                if point.metric == 'net.rx_bytes_per_second'}
        self.assertEqual(nics, {'nic:enp5s0': 100.0, 'nic:enp7s0': 20.0})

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

        config = SimpleNamespace(disk_include=None, network_include=None, network_external=None, network_docker=None)
        sources = ExtendedSources()
        with patch.object(sys, 'platform', 'win32'), \
                patch.object(psutil, 'disk_io_counters', disk_io_counters), \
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

            def nic_points(at):
                return tuple(point for point in sources.read('network', config, at)
                             if point.target_id == 'nic:eth0')

            nics['eth0'] = nic(500)
            self.assertEqual(nic_points(0), ())
            nics['eth0'] = nic(1000)
            self.assertEqual(nic_points(5)[0].value, 100)
            nics.clear()
            self.assertEqual(nic_points(10), ())
            nics['eth0'] = nic(100)
            self.assertEqual(nic_points(15), ())
            nics['eth0'] = nic(150)
            self.assertEqual(nic_points(20)[0].value, 10)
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
