"""Stage 5 SMART: native counters, reset baselines, and device identity."""
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from watch_dog.metrics.config import SMART_CUMULATIVE, UNITS, load_metrics_config
from watch_dog.metrics.extended import (
    CounterPoll, _assert_smart_read, collect_smart,
)
from watch_dog.metrics.identity import smart_block_name
from watch_dog.metrics.rates import smart_points
from watch_dog.metrics.reader import read_device_links, read_history, read_latest_details, read_smart_baselines
from watch_dog.metrics.runner import _Job, _poll_extended, _start_smart
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore


SECRET = 'SERIAL-SECRET-99'
SSD_A = 'naa.5000cca0aaaa1111'
SSD_B = 'naa.5000cca0bbbb2222'
MODEL = 'Samsung SSD 870 EVO 1TB'


def _by_metric(points):
    return {point.metric: point for point in points}


def _sata():
    return {
        'serial_number': SECRET,
        'model_name': MODEL,
        'device': {'name': '/dev/sda', 'protocol': 'ATA'},
        'smart_status': {'passed': True},
        'temperature': {'current': 36},
        'power_on_time': {'hours': 120, 'minutes': 15},
        'power_cycle_count': 40,
        'ata_smart_attributes': {'table': [
            {'id': 5, 'raw': {'value': 54}},
            {'id': 9, 'raw': {'value': 100000}},
            {'id': 12, 'raw': {'value': 999}},
            {'id': 188, 'raw': {'value': 8}},
            {'id': 192, 'raw': {'value': 3}},
            {'id': 194, 'raw': {'value': 40}},
            {'id': 197, 'raw': {'value': 1}},
            {'id': 198, 'raw': {'value': 2}},
            {'id': 199, 'raw': {'value': 9}},
            {'id': 231, 'raw': {'value': 90}},
        ]},
        'ata_device_statistics': {'pages': [
            {'name': 'General Errors Statistics', 'table': [
                {'name': 'Number of Reported Uncorrectable Errors', 'value': 4},
                {'name': 'Number of Resets Between Command Acceptance and Command Completion', 'value': 6},
            ]},
            {'name': 'Transport Statistics', 'table': [
                {'name': 'Number of Interface CRC Errors', 'value': 7},
            ]},
            {'name': 'Solid State Device Statistics', 'table': [
                {'name': 'Percentage Used Endurance Indicator', 'value': 11},
            ]},
        ]},
        'sata_phy_event_counters': {'table': [
            {'id': 1, 'value': 3, 'overflow': False},
            {'id': 2, 'value': 1, 'overflow': True},
            {'id': 0x8001, 'value': 99},
        ]},
        'ata_smart_self_test_log': {'standard': {'table': [
            {'status': {'string': 'Self-test routine in progress'}},
            {'status': {'passed': True, 'string': 'Completed without error'}},
        ]}},
    }


def _nvme():
    return {
        'serial_number': SECRET,
        'model_name': MODEL,
        'device': {'name': '/dev/nvme0n1', 'protocol': 'NVMe'},
        'nvme_smart_health_information_log': {
            'critical_warning': 0,
            'temperature': 33,
            'percentage_used': 12,
            'power_cycles': 9,
            'power_on_hours': 80,
            'unsafe_shutdowns': 2,
            'media_errors': 4,
        },
        'nvme_self_test_log': {'table': [{'self_test_result': {'passed': False}}]},
    }


class SmartParseTests(unittest.TestCase):
    def test_sata_uses_native_fields_and_leaves_vendor_raw_alone(self):
        points = smart_points(_sata(), '/dev/sda')
        by_metric = _by_metric(points)
        self.assertEqual(by_metric['smart.passed'].value, 1.0)
        self.assertEqual(by_metric['smart.reallocated'].value, 54.0)
        self.assertEqual(by_metric['smart.pending'].value, 1.0)
        self.assertEqual(by_metric['smart.uncorrectable'].value, 4.0)
        self.assertEqual(by_metric['smart.uncorrectable'].metadata['field'], 'statistics:uncorrectable')
        self.assertEqual(by_metric['smart.command_timeouts'].value, 6.0)
        self.assertEqual(by_metric['smart.crc_errors'].value, 7.0)
        self.assertEqual(by_metric['smart.crc_errors'].metadata['protocol'], 'ata-statistics')
        self.assertEqual(by_metric['smart.phy_0001'].value, 3.0)
        self.assertEqual(by_metric['smart.phy_0002'].value, 1.0)
        self.assertEqual(by_metric['smart.phy_0002'].metadata['overflow'], True)
        self.assertNotIn('smart.phy_8001', by_metric)
        self.assertEqual(by_metric['smart.power_on_hours'].value, 120.0)
        self.assertEqual(by_metric['smart.power_on_hours'].metadata['field'], 'power_on_time.hours')
        self.assertEqual(by_metric['smart.power_cycles'].value, 40.0)
        self.assertEqual(by_metric['smart.temperature_celsius'].value, 36.0)
        self.assertFalse(by_metric['smart.temperature_celsius'].metadata['cumulative'])
        self.assertEqual(by_metric['smart.wear_used_percent'].value, 11.0)
        self.assertEqual(by_metric['smart.self_test'].value, 1.0)
        self.assertNotIn('smart.unsafe_shutdowns', by_metric)
        self.assertNotIn('string', json.dumps([point.metadata for point in points]))
        blob = json.dumps([
            point.metadata for point in points
        ]) + ' '.join(point.display_path for point in points)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(MODEL, blob)
        self.assertEqual(UNITS['smart.power_on_hours'], 'hours')
        self.assertEqual(UNITS['smart.temperature_celsius'], 'celsius')
        self.assertEqual(UNITS['smart.wear_used_percent'], 'percent')
        self.assertIn('smart.crc_errors', SMART_CUMULATIVE)
        self.assertIn('smart.phy_0001', SMART_CUMULATIVE)
        self.assertNotIn('smart.passed', SMART_CUMULATIVE)
        self.assertNotIn('smart.self_test', SMART_CUMULATIVE)
        self.assertNotIn('smart.temperature_celsius', SMART_CUMULATIVE)

    def test_vendor_raw_without_a_standard_counter_is_not_relabelled(self):
        points = _by_metric(smart_points({
            'device': {'name': '/dev/sda', 'protocol': 'ATA'},
            'smart_status': {'passed': True},
            'ata_smart_attributes': {'table': [
                {'id': 9, 'raw': {'value': 100000}},
                {'id': 12, 'raw': {'value': 999}},
                {'id': 188, 'raw': {'value': 8}},
                {'id': 192, 'raw': {'value': 3}},
                {'id': 194, 'raw': {'value': 40}},
                {'id': 198, 'raw': {'value': 2}},
                {'id': 199, 'raw': {'value': 9}},
                {'id': 231, 'raw': {'value': 90}},
            ]},
        }, '/dev/sda'))
        self.assertEqual(points['smart.uncorrectable'].value, 2.0)
        self.assertEqual(points['smart.uncorrectable'].metadata['field'], 'ata:198')
        for metric in (
                'smart.crc_errors', 'smart.command_timeouts', 'smart.power_on_hours',
                'smart.power_cycles', 'smart.temperature_celsius', 'smart.wear_used_percent',
                'smart.unsafe_shutdowns', 'smart.phy_0001'):
            self.assertNotIn(metric, points)

    def test_nvme_keeps_media_errors_apart_from_reallocated(self):
        points = _by_metric(smart_points(_nvme(), '/dev/nvme0n1'))
        self.assertEqual(points['smart.passed'].value, 1.0)
        self.assertEqual(points['smart.passed'].metadata['protocol'], 'nvme')
        self.assertEqual(points['smart.media_errors'].value, 4.0)
        self.assertNotIn('smart.reallocated', points)
        self.assertNotIn('smart.pending', points)
        self.assertEqual(points['smart.temperature_celsius'].value, 33.0)
        self.assertEqual(points['smart.power_on_hours'].value, 80.0)
        self.assertEqual(points['smart.power_cycles'].value, 9.0)
        self.assertEqual(points['smart.unsafe_shutdowns'].value, 2.0)
        self.assertEqual(points['smart.wear_used_percent'].value, 12.0)
        self.assertEqual(points['smart.self_test'].value, 0.0)
        self.assertNotIn(SECRET, json.dumps([point.metadata for point in points.values()]))

    def test_phy_crc_is_used_only_when_device_statistics_are_absent(self):
        points = _by_metric(smart_points({
            'device': {'name': '/dev/sda'},
            'sata_phy_event_counters': {'table': [{'id': 1, 'value': 3}]},
        }, '/dev/sda'))
        self.assertEqual(points['smart.crc_errors'].value, 3.0)
        self.assertEqual(points['smart.crc_errors'].metadata['field'], 'phy:0001')
        self.assertEqual(points['smart.phy_0001'].value, 3.0)

    def test_a_partial_document_keeps_the_fields_it_has(self):
        points = _by_metric(smart_points({
            'device': {'name': '/dev/nvme0n1'},
            'nvme_smart_health_information_log': {'media_errors': 4, 'temperature': 300},
        }, '/dev/nvme0n1'))
        self.assertEqual(points['smart.media_errors'].value, 4.0)
        self.assertIsNone(points['smart.temperature_celsius'].value)
        self.assertEqual(points['smart.temperature_celsius'].reason, 'invalid_reading')
        self.assertNotIn('smart.passed', points)
        self.assertEqual({smart_block_name('smart:/dev/sda|sat'), smart_block_name('smart:/dev/nvme0n1')},
                         {'sda', 'nvme0n1'})
        self.assertIsNone(smart_block_name('smart:/dev/disk/by-id/ata-' + SECRET))
        self.assertIsNone(smart_block_name('smart:/dev/bus/0|megaraid,0'))


class SmartPollTests(unittest.TestCase):
    def test_read_only_poll_covers_partial_denial_timeout_and_a_missing_tool(self):
        calls = []

        def run(args):
            calls.append(list(args))
            if args[:2] == ['--scan', '-j']:
                return json.dumps({'devices': [
                    {'name': '/dev/denied'}, {'name': '/dev/slow'}, {'name': '/dev/partial'},
                ]})
            name = args[-1]
            if name == '/dev/denied':
                return json.dumps({
                    'smartctl': {'exit_status': 2, 'messages': [
                        {'string': 'Smartctl open device: /dev/denied failed: Permission denied'}]},
                })
            if name == '/dev/slow':
                raise subprocess.TimeoutExpired(cmd='smartctl', timeout=20)
            return json.dumps({
                'device': {'name': name},
                'nvme_smart_health_information_log': {'media_errors': 4},
            })

        points = {(point.target_id, point.metric): (point.value, point.reason) for point in collect_smart(run)}
        self.assertEqual(points['smart:/dev/denied', 'smart.passed'], (None, 'permission_denied'))
        self.assertNotIn(('smart:/dev/denied', 'smart.media_errors'), points)
        self.assertEqual(points['smart:/dev/slow', 'smart.passed'], (None, 'source_error'))
        self.assertEqual(points['smart:/dev/partial', 'smart.passed'], (None, 'source_error'))
        self.assertEqual(points['smart:/dev/partial', 'smart.media_errors'], (4.0, None))
        self.assertEqual(calls[0], ['--scan', '-j'])
        for args in calls[1:]:
            self.assertIn('-a', args)
            self.assertNotIn('-t', args)
            self.assertNotIn('-s', args)
            self.assertFalse(any(arg.startswith('--test') or arg.startswith('--set') for arg in args))
        with self.assertRaises(ValueError):
            _assert_smart_read(['-t', 'short', '/dev/sda'])
        with self.assertRaises(ValueError):
            _assert_smart_read(['--test=short'])
        with self.assertRaises(ValueError):
            _assert_smart_read(['-s', 'on'])
        _assert_smart_read(['--scan', '-j'])
        _assert_smart_read(['-d', 'sat', '-j', '-a', '/dev/sda'])

        def missing(_args):
            raise FileNotFoundError('smartctl')

        broken = collect_smart(missing)
        self.assertEqual([(point.target_id, point.value, point.reason) for point in broken],
                         [('host', None, 'source_error')])

        def scan_timeout(_args):
            raise subprocess.TimeoutExpired(cmd='smartctl', timeout=20)

        timed = collect_smart(scan_timeout)
        self.assertEqual([(point.target_id, point.reason) for point in timed], [('host', 'source_error')])


class SmartStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self):
        path = self.root / 'watch-dog-metrics.toml'
        path.write_text(
            '''
[storage]
path = "metrics.sqlite3"
retention_seconds = 100000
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
enabled = false
[cores]
enabled = false
[temperature]
enabled = false
[smart]
interval_seconds = 3600
[pressure]
enabled = false
''',
            encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store

    def _smart(self, store, slot, points, targets):
        store.commit_poll(
            'smart', slot, 3600, slot, tuple(points), census_ok=True, smart_targets=frozenset(targets))

    def _disk(self, store, slot, sightings):
        store.commit_poll('disk', slot, 5, slot, (), device_sightings=tuple(sightings))

    def test_cumulative_growth_and_a_reset_keep_the_absolute_value(self):
        store = self.open()
        target = 'smart:/dev/sda'
        path = store.config.storage.path

        def reading(crc, passed):
            return smart_points({
                'device': {'name': '/dev/sda', 'protocol': 'ATA'},
                'smart_status': {'passed': passed},
                'ata_device_statistics': {'pages': [{'table': [
                    {'name': 'Number of Interface CRC Errors', 'value': crc},
                ]}]},
            }, '/dev/sda', target, '/dev/sda')

        self._smart(store, 3600, reading(54, True), [target])
        self._smart(store, 7200, reading(55, True), [target])
        self._smart(store, 10800, reading(40, False), [target])
        self._smart(store, 14400, reading(41, False), [target])
        crc = [row['sum'] for row in read_history(path, 'smart.crc_errors', target)]
        health = [row['sum'] for row in read_history(path, 'smart.passed', target)]
        self.assertEqual(crc, [54, 55, 40, 41])
        self.assertEqual(health, [1, 1, 0, 0])
        reasons = [
            (row['observed_at'], row['value'], row['reason'])
            for row in read_smart_baselines(path) if row['metric'] == 'smart.crc_errors']
        self.assertEqual(reasons, [(3600, 54, 'first'), (10800, 40, 'decrease')])
        self.assertFalse(any(row['metric'] == 'smart.passed' for row in read_smart_baselines(path)))
        latest = {
            row['metric']: row for row in read_latest_details(path) if row['target_id'] == target}
        self.assertIs(latest['smart.crc_errors']['metadata']['baseline'], False)
        self.assertEqual(latest['smart.passed']['value'], 0)
        self.assertNotIn('baseline_reason', latest['smart.passed']['metadata'])
        version = store.conn.execute(
            "SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0]
        self.assertEqual(version, '1')

    def test_old_windows_stay_on_their_key_and_a_later_increase_is_comparable(self):
        store = self.open()
        target = 'smart:/dev/sda'
        path = store.config.storage.path
        store.insert_window('smart.reallocated', target, 3600, 3600, 54, 54, 54, 1)
        points = smart_points({
            'serial_number': SECRET,
            'device': {'name': '/dev/sda'},
            'smart_status': {'passed': True},
            'ata_smart_attributes': {'table': [{'id': 5, 'raw': {'value': 55}}]},
        }, '/dev/sda', target, '/dev/sda')
        self._smart(store, 7200, points, [target])
        self.assertEqual(
            [row['sum'] for row in read_history(path, 'smart.reallocated', target)], [54, 55])
        self.assertEqual(read_smart_baselines(path), [])
        dump = '\n'.join(store.conn.iterdump())
        self.assertNotIn(SECRET, dump)
        legacy = self.root / 'old.sqlite3'
        conn = sqlite3.connect(legacy)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', 'watch-dog-metrics')")
        conn.execute("INSERT INTO metadata VALUES ('schema_version', '1')")
        conn.commit()
        conn.close()
        self.assertEqual(read_smart_baselines(legacy), [])

    def test_a_gap_in_permission_does_not_reset_the_counter(self):
        store = self.open()
        target = 'smart:/dev/sda'

        def reading(crc):
            return smart_points({
                'device': {'name': '/dev/sda'},
                'ata_device_statistics': {'pages': [{'table': [
                    {'name': 'Number of Interface CRC Errors', 'value': crc},
                ]}]},
            }, '/dev/sda', target, '/dev/sda')

        self._smart(store, 3600, reading(54), [target])
        self._smart(store, 7200, (
            Observation('smart.passed', None, 'permission_denied', target, '/dev/sda'),
        ), [target])
        self._smart(store, 10800, reading(55), [target])
        self.assertEqual(
            [row['reason'] for row in read_smart_baselines(store.config.storage.path)], ['first'])
        self.assertEqual(
            [row['sum'] for row in read_history(store.config.storage.path, 'smart.crc_errors', target)],
            [54, 55])

    def test_port_move_keeps_the_span_and_replacement_starts_another(self):
        store = self.open()
        path = store.config.storage.path
        sda = 'smart:/dev/sda'
        sdb = 'smart:/dev/sdb'

        def reading(name, count):
            target = f'smart:{name}'
            return smart_points({
                'device': {'name': name},
                'smart_status': {'passed': True},
                'ata_smart_attributes': {'table': [{'id': 5, 'raw': {'value': count}}]},
            }, name, target, name)

        self._disk(store, 10, [('sda', SSD_A, '0:0:0:0', None)])
        self._smart(store, 3600, reading('/dev/sda', 54), [sda])
        self._disk(store, 4000, [('sdb', SSD_A, '1:0:0:0', None)])
        self._smart(store, 7200, reading('/dev/sdb', 55), [sdb])
        links = [row for row in read_device_links(path) if row['kind'] == 'smart']
        self.assertEqual([row['series_target'] for row in links], [sda, sdb])
        self.assertEqual(links[0]['device_key'], links[1]['device_key'])
        self.assertEqual(links[0]['span_id'], links[1]['span_id'])
        self.assertEqual(links[0]['seen_until'], 3600)
        self.assertIsNone(links[1]['seen_until'])
        self.assertEqual(links[1]['boundary'], 0)
        self.assertTrue(links[0]['device_key'].startswith('host:'))
        self.assertEqual(
            [row['sum'] for row in read_history(path, 'smart.reallocated', sda)], [54])
        self.assertEqual(
            [row['sum'] for row in read_history(path, 'smart.reallocated', sdb)], [55])
        moved = [row for row in read_smart_baselines(path) if row['target_id'] == sdb]
        self.assertEqual(moved[0]['reason'], 'first')
        self.assertEqual(moved[0]['span_id'], links[1]['span_id'])

        self._disk(store, 8000, [('sda', SSD_B, '0:0:0:0', None)])
        self._smart(store, 10800, reading('/dev/sda', 55), [sda])
        replaced = [row for row in read_device_links(path) if row['kind'] == 'smart' and row['series_target'] == sda]
        self.assertEqual(replaced[-1]['boundary'], 1)
        self.assertNotEqual(replaced[-1]['span_id'], links[0]['span_id'])
        self.assertNotEqual(replaced[-1]['device_key'], links[0]['device_key'])
        fresh = [row for row in read_smart_baselines(path) if row['target_id'] == sda and row['observed_at'] == 10800]
        self.assertEqual(fresh[0]['reason'], 'identity')
        self.assertEqual(
            [row['sum'] for row in read_history(path, 'smart.reallocated', sda)], [54, 55])
        dump = '\n'.join(store.conn.iterdump())
        self.assertNotIn(SSD_A, dump)
        self.assertNotIn(SSD_B, dump)

    def test_duplicate_identifiers_and_a_visibility_gap_do_not_glue_counters(self):
        store = self.open()
        path = store.config.storage.path
        sda = 'smart:/dev/sda'
        sdb = 'smart:/dev/sdb'

        def reading(name, count):
            target = f'smart:{name}'
            return smart_points({
                'device': {'name': name},
                'ata_smart_attributes': {'table': [{'id': 5, 'raw': {'value': count}}]},
            }, name, target, name)

        self._disk(store, 10, [
            ('sda', SSD_A, '0:0:0:0', None),
            ('sdb', SSD_A, '1:0:0:0', None),
        ])
        self._smart(store, 3600, (*reading('/dev/sda', 4), *reading('/dev/sdb', 5)), [sda, sdb])
        ambiguous = [row for row in read_device_links(path) if row['kind'] == 'smart']
        self.assertEqual({row['source'] for row in ambiguous}, {'ambiguous'})
        self.assertEqual({row['boundary'] for row in ambiguous}, {1})
        self.assertEqual(len({row['device_key'] for row in ambiguous}), 2)
        self.assertTrue(all(row['device_key'].startswith('episode:') for row in ambiguous))
        self.assertNotIn(SSD_A, '\n'.join(store.conn.iterdump()))

    def test_a_virtual_disk_gap_starts_a_new_counter_baseline(self):
        store = self.open()
        path = store.config.storage.path
        vda = 'smart:/dev/vda'

        def reading(count):
            return smart_points({
                'device': {'name': '/dev/vda'},
                'ata_smart_attributes': {'table': [{'id': 5, 'raw': {'value': count}}]},
            }, '/dev/vda', vda, '/dev/vda')

        self._disk(store, 10, [('vda', None, '0:0:0:0', None)])
        self._smart(store, 3600, reading(54), [vda])
        self._disk(store, 4000, [])
        self._disk(store, 5000, [('vda', None, '0:0:0:0', None)])
        self._smart(store, 7200, reading(56), [vda])
        spans = [row['span_id'] for row in read_device_links(path) if row['kind'] == 'smart']
        self.assertEqual(len(spans), 2)
        self.assertNotEqual(spans[0], spans[1])
        reasons = [row['reason'] for row in read_smart_baselines(path) if row['metric'] == 'smart.reallocated']
        self.assertEqual(reasons, ['first', 'identity'])
        self.assertEqual(
            [row['sum'] for row in read_history(path, 'smart.reallocated', vda)], [54, 56])

    def test_a_failed_smart_poll_does_not_close_identity_and_other_groups_continue(self):
        store = self.open()
        target = 'smart:/dev/sda'
        points = smart_points({
            'device': {'name': '/dev/sda'},
            'smart_status': {'passed': True},
        }, '/dev/sda', target, '/dev/sda')
        self._smart(store, 3600, points, [target])
        store.commit_poll(
            'smart', 7200, 3600, 7200,
            (Observation('smart.passed', None, 'source_error', 'host', 'smartctl'),),
            census_ok=False, smart_targets=frozenset())
        link = [row for row in read_device_links(store.config.storage.path) if row['kind'] == 'smart'][0]
        self.assertIsNone(link['seen_until'])
        self.assertEqual(link['confirmed_at'], 3600)

        class Sources:
            def read_smart(self):
                raise subprocess.TimeoutExpired(cmd='smartctl', timeout=20)

            def read_counters(self, group, config, at):
                return CounterPoll(
                    (Observation('disk.read_bytes_per_second', 8, None, 'disk:sda', 'sda'),),
                    {'sda': True}, ())

        log = SimpleNamespace(line=lambda text: None)
        sources = Sources()
        job = _Job()
        self.assertTrue(_start_smart(job, store, store.config, 10800, 10800, sources, log))
        _poll_extended(store, store.config.group('disk'), sources, store.config, 15, log)
        job.join(2)
        self.assertFalse(job.busy())
        path = store.config.storage.path
        self.assertEqual(read_history(path, 'disk.read_bytes_per_second', 'disk:sda')[0]['sum'], 8)
        host = [row for row in read_latest_details(path) if row['target_id'] == 'host']
        self.assertEqual(host[0]['reason'], 'source_error')
