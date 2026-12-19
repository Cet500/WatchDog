"""Device identity: stable host keys, visibility limits, and comparability boundaries."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import read_disk_connection, read_disk_holder
from watch_dog.metrics.identity import (
    accepted_wwid, empty_ledger, fold_disks, fold_volumes, host_key, published_rows, rate_tokens,
)
from watch_dog.metrics.rates import RateBook, disk_observations
from watch_dog.metrics.reader import read_device_links, read_history
from watch_dog.metrics.sources import Observation
from watch_dog.metrics.storage import MetricsStore
from watch_dog.metrics.volumes_linux import block_holder_name


SSD_A = 'naa.5000cca0aaaa1111'
SSD_B = 'naa.5000cca0bbbb2222'
SERIAL = 't10.ATA_SERIAL-SECRET-99'
MODEL = 'Samsung SSD 870 EVO 1TB'
FS_UUID = 'fs:01234567-89ab-cdef-0123-456789abcdef'


def _disk(read_bytes, read_count=1, read_time=1):
    return {
        'read_bytes': read_bytes, 'write_bytes': 0,
        'read_time': read_time, 'write_time': 0,
        'read_count': read_count, 'write_count': 0,
    }


def _rates(points):
    return {(point.target_id, point.metric): point.value for point in points}


def _blob(ledger):
    return repr(published_rows(ledger))


def _kind(ledger, kind):
    return [row for row in published_rows(ledger) if row['kind'] == kind]


class IdentityLedgerTests(unittest.TestCase):
    def test_moving_one_ssd_to_another_port_keeps_its_history(self):
        ledger = fold_disks(
            empty_ledger(), [('sda', SSD_A, '0:0:0:0', None)], 10, census_ok=True)
        ledger = fold_disks(
            ledger, [('sdb', SSD_A, '1:0:0:0', None)], 20, census_ok=True)
        rows = _kind(ledger, 'disk')
        self.assertEqual([row['series_target'] for row in rows], ['disk:sda', 'disk:sdb'])
        self.assertEqual(rows[0]['device_key'], rows[1]['device_key'])
        self.assertEqual(rows[0]['span_id'], rows[1]['span_id'])
        self.assertEqual(rows[0]['connection'], '0:0:0:0')
        self.assertEqual(rows[1]['connection'], '1:0:0:0')
        self.assertEqual(rows[0]['seen_until'], 10)
        self.assertIsNone(rows[1]['seen_until'])
        self.assertEqual(rows[0]['boundary'], 0)
        self.assertEqual(rows[1]['boundary'], 0)
        self.assertEqual(rows[0]['reliable'], 1)
        self.assertTrue(rows[0]['device_key'].startswith('host:'))
        self.assertNotIn(SSD_A, rows[0]['device_key'])
        self.assertNotIn(SSD_A, _blob(ledger))

    def test_same_model_under_the_old_name_starts_its_own_history(self):
        replaced = fold_disks(
            empty_ledger(), [('sda', SSD_A, '0:0:0:0', None)], 10, census_ok=True)
        replaced = fold_disks(
            replaced, [('sda', SSD_B, '0:0:0:0', None)], 20, census_ok=True)
        rows = _kind(replaced, 'disk')
        self.assertEqual(rows[0]['series_target'], rows[1]['series_target'])
        self.assertNotEqual(rows[0]['device_key'], rows[1]['device_key'])
        self.assertNotEqual(rows[0]['span_id'], rows[1]['span_id'])
        self.assertEqual(rows[1]['boundary'], 1)
        self.assertEqual(rows[1]['source'], 'wwid')
        self.assertNotIn(SSD_A, _blob(replaced))
        self.assertNotIn(SSD_B, _blob(replaced))

        guessed = fold_disks(
            empty_ledger(), [('sda', MODEL, '0:0:0:0', None)], 10, census_ok=True)
        self.assertEqual(guessed.bindings[0].source, 'visibility')
        self.assertIsNone(accepted_wwid(MODEL))
        self.assertIsNone(accepted_wwid('1000204886016'))
        self.assertIsNone(accepted_wwid('C'))
        self.assertIsNone(accepted_wwid(FS_UUID))
        guessed = fold_disks(guessed, [], 20, census_ok=True)
        guessed = fold_disks(
            guessed, [('sda', MODEL, '0:0:0:0', None)], 30, census_ok=True)
        self.assertNotEqual(guessed.bindings[0].device_key, guessed.bindings[1].device_key)
        self.assertEqual(guessed.bindings[1].boundary, True)
        self.assertNotEqual(guessed.bindings[0].span_id, guessed.bindings[1].span_id)
        self.assertNotIn(MODEL, _blob(guessed))
        self.assertNotIn(FS_UUID, _blob(guessed))

    def test_two_identical_identifiers_stay_apart_and_break_deltas(self):
        ledger = fold_disks(
            empty_ledger(), [('sda', SSD_A, '0:0:0:0', None)], 10, census_ok=True)
        ledger = fold_disks(ledger, [
            ('sda', SSD_A, '0:0:0:0', None),
            ('sdb', SSD_A, '1:0:0:0', None),
        ], 20, census_ok=True)
        open_rows = [row for row in _kind(ledger, 'disk') if row['seen_until'] is None]
        self.assertEqual(len(open_rows), 2)
        self.assertNotEqual(open_rows[0]['device_key'], open_rows[1]['device_key'])
        self.assertTrue(all(row['source'] == 'ambiguous' for row in open_rows))
        self.assertTrue(all(row['boundary'] == 1 for row in open_rows))
        self.assertTrue(all(row['device_key'].startswith('episode:') for row in open_rows))
        closed = [row for row in _kind(ledger, 'disk') if row['seen_until'] is not None]
        self.assertEqual(closed[0]['source'], 'wwid')
        self.assertNotEqual(closed[0]['span_id'], open_rows[0]['span_id'])

        ledger = fold_disks(
            ledger, [('sda', SSD_A, '0:0:0:0', None)], 30, census_ok=True)
        survivor = [row for row in _kind(ledger, 'disk') if row['seen_until'] is None]
        self.assertEqual(len(survivor), 1)
        self.assertEqual(survivor[0]['boundary'], 1)
        self.assertEqual(survivor[0]['reliable'], 1)
        self.assertTrue(survivor[0]['device_key'].startswith('host:'))
        self.assertNotEqual(survivor[0]['span_id'], closed[0]['span_id'])
        self.assertNotIn(SSD_A, _blob(ledger))

        book = RateBook()
        disk_observations(book, [('sda', _disk(10), SSD_A)], 0)
        self.assertIn(('disk:sda', 'disk.read_bytes_per_second'), _rates(
            disk_observations(book, [('sda', _disk(20), SSD_A)], 4)))
        mixed = disk_observations(book, [
            ('sda', _disk(30), SSD_A), ('sdb', _disk(30), SSD_A)], 8)
        self.assertNotIn(('disk:sda', 'disk.read_bytes_per_second'), _rates(mixed))
        self.assertNotIn(('disk:sdb', 'disk.read_bytes_per_second'), _rates(mixed))
        resumed = _rates(disk_observations(book, [
            ('sda', _disk(40), SSD_A), ('sdb', _disk(70), SSD_A)], 12))
        self.assertEqual(resumed[('disk:sda', 'disk.read_bytes_per_second')], 2.5)
        self.assertEqual(resumed[('disk:sdb', 'disk.read_bytes_per_second')], 10)

    def test_virtual_disk_without_a_serial_is_limited_to_confirmed_visibility(self):
        ledger = fold_disks(
            empty_ledger(), [('vda', None, '0:0:0:0', None)], 10, census_ok=True)
        ledger = fold_disks(
            ledger, [('vda', None, '0:0:0:0', None)], 20, census_ok=True)
        self.assertEqual(len(ledger.bindings), 1)
        self.assertEqual(ledger.bindings[0].confirmed_at, 20)
        self.assertEqual(ledger.bindings[0].source, 'visibility')
        self.assertFalse(ledger.bindings[0].reliable)
        held = fold_disks(ledger, [], 30, census_ok=False)
        self.assertIs(held, ledger)
        ledger = fold_disks(ledger, [], 30, census_ok=True)
        self.assertEqual(ledger.bindings[0].seen_until, 20)
        ledger = fold_disks(
            ledger, [('vda', SERIAL, '0:0:0:0', None)], 40, census_ok=False)
        self.assertEqual(ledger.bindings[0].seen_until, 20)
        ledger = fold_disks(
            ledger, [('vda', None, '0:0:0:0', None)], 40, census_ok=True)
        self.assertEqual(len(ledger.bindings), 2)
        self.assertNotEqual(ledger.bindings[0].device_key, ledger.bindings[1].device_key)
        self.assertTrue(ledger.bindings[1].boundary)
        self.assertNotEqual(ledger.bindings[0].span_id, ledger.bindings[1].span_id)
        self.assertNotIn('SECRET', _blob(ledger))
        self.assertNotIn(SERIAL, _blob(ledger))

    def test_a_new_volume_on_the_same_disk_does_not_continue_the_old_volume(self):
        ledger = fold_disks(
            empty_ledger(), [('sda', SSD_A, '0:0:0:0', None)], 10, census_ok=True)
        ledger = fold_volumes(
            ledger, [('fs:old', ('/data',), 'sda')], 10, census_ok=True)
        span = ledger.bindings[0].span_id
        key = ledger.bindings[0].device_key
        ledger = fold_volumes(
            ledger, [('fs:new', ('/data',), 'sda')], 70, census_ok=True)
        self.assertEqual(len(ledger.bindings), 1)
        self.assertIsNone(ledger.bindings[0].seen_until)
        self.assertEqual(ledger.bindings[0].span_id, span)
        self.assertEqual(ledger.bindings[0].device_key, key)
        volumes = _kind(ledger, 'volume')
        self.assertEqual(volumes[0]['volume_id'], 'fs:old')
        self.assertEqual(volumes[0]['series_target'], 'fs:old')
        self.assertEqual(volumes[0]['seen_until'], 10)
        self.assertEqual(volumes[1]['volume_id'], 'fs:new')
        self.assertEqual(volumes[1]['series_target'], 'fs:new')
        self.assertEqual(volumes[1]['device_key'], key)
        self.assertIsNone(volumes[1]['seen_until'])

    def test_several_paths_to_one_volume_stay_one_volume(self):
        ledger = fold_disks(
            empty_ledger(), [('sda', SSD_A, '0:0:0:0', None)], 10, census_ok=True)
        ledger = fold_volumes(
            ledger, [('fs:data', ('/data', '/mnt/data'), 'sda')], 10, census_ok=True)
        volumes = _kind(ledger, 'volume')
        self.assertEqual([row['mount_path'] for row in volumes], ['/data', '/mnt/data'])
        self.assertEqual({row['volume_id'] for row in volumes}, {'fs:data'})
        self.assertEqual({row['series_target'] for row in volumes}, {'fs:data'})
        self.assertEqual(len({row['device_key'] for row in volumes}), 1)
        self.assertEqual(len({row['span_id'] for row in volumes}), 1)
        self.assertEqual(volumes[0]['device_key'], ledger.bindings[0].device_key)

    def test_a_partition_is_not_a_second_copy_of_its_holder(self):
        tokens = rate_tokens([
            ('sda', SSD_A, None),
            ('sda1', SSD_A, 'sda'),
        ])
        self.assertEqual(tokens['sda'], SSD_A)
        self.assertEqual(tokens['sda1'], SSD_A)
        shared = rate_tokens([('sda', SSD_A, None), ('sdb', SSD_A, None)])
        self.assertIsNone(shared['sda'])
        self.assertIsNone(shared['sdb'])
        ledger = fold_disks(empty_ledger(), [
            ('sda', SSD_A, '0:0:0:0', None),
            ('sda1', SSD_A, None, 'sda'),
        ], 10, census_ok=True)
        self.assertEqual([binding.system_name for binding in ledger.bindings], ['sda'])
        book = RateBook()
        disk_observations(book, [
            ('sda', _disk(10), SSD_A, None),
            ('sda1', _disk(1), SSD_A, 'sda'),
        ], 0)
        rates = _rates(disk_observations(book, [
            ('sda', _disk(20), SSD_A, None),
            ('sda1', _disk(5), SSD_A, 'sda'),
        ], 4))
        self.assertEqual(rates[('disk:sda', 'disk.read_bytes_per_second')], 2.5)
        self.assertEqual(rates[('disk:sda1', 'disk.read_bytes_per_second')], 1)
        moved = disk_observations(book, [('sdb', _disk(90), SSD_A)], 8)
        self.assertNotIn(('disk:sdb', 'disk.read_bytes_per_second'), _rates(moved))

    def test_sysfs_helpers_do_not_read_a_serial(self):
        self.assertIsNone(block_holder_name(8, 1, root=Path(tempfile.gettempdir()) / 'missing-sysfs'))
        self.assertIsNone(block_holder_name(True, 1))
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        disk = root / 'sda'
        disk.mkdir()
        (disk / 'serial').write_text('SECRET-SERIAL', encoding='utf-8')
        self.assertIsNone(read_disk_connection(root, 'sda'))
        self.assertIsNone(read_disk_holder(root, 'sda'))
        self.assertEqual((disk / 'serial').read_text(encoding='utf-8'), 'SECRET-SERIAL')
        self.assertEqual(host_key(SERIAL), host_key(SERIAL))
        self.assertNotIn('SECRET', host_key(SERIAL))


class IdentityStorageTests(unittest.TestCase):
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
[[storage.stages]]
start_age_seconds = 0
bucket_seconds = 5
[cpu]
enabled = false
[memory]
enabled = false
[swap]
enabled = false
[volumes]
interval_seconds = 5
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
''',
            encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        return store

    def test_old_series_stay_readable_and_serials_are_not_stored(self):
        store = self.open()
        store.commit_poll(
            'disk', 10, 5, 10,
            (Observation('disk.read_bytes_per_second', 8, None, 'disk:sda', 'sda'),),
            device_sightings=(('sda', SERIAL, '0:0:0:0', None),))
        store.commit_poll(
            'volumes', 10, 5, 10,
            (Observation('volume.free', 100, None, 'fs:old', '/data', ('/data',)),),
            volume_placements=(('fs:old', ('/data',), 'sda'),))
        store.commit_poll(
            'disk', 15, 5, 15, (),
            device_sightings=(('sdb', SERIAL, '1:0:0:0', None),))
        store.commit_poll(
            'volumes', 15, 5, 15, (),
            volume_placements=(('fs:new', ('/data', '/mnt/data'), 'sdb'),))
        path = store.config.storage.path
        history = read_history(path, 'disk.read_bytes_per_second', target_id='disk:sda')
        self.assertEqual(history[0]['sum'], 8)
        volume_history = read_history(path, 'volume.free', target_id='fs:old')
        self.assertEqual(volume_history[0]['sum'], 100)
        version = store.conn.execute(
            "SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0]
        self.assertEqual(version, '1')
        dump = '\n'.join(store.conn.iterdump())
        self.assertNotIn('SERIAL-SECRET', dump)
        self.assertNotIn(SERIAL, dump)
        links = read_device_links(path)
        disks = [row for row in links if row['kind'] == 'disk']
        self.assertEqual(disks[0]['device_key'], disks[1]['device_key'])
        self.assertEqual(disks[0]['span_id'], disks[1]['span_id'])
        self.assertEqual(disks[0]['series_target'], 'disk:sda')
        self.assertEqual(disks[1]['series_target'], 'disk:sdb')
        self.assertEqual(disks[1]['boundary'], 0)
        self.assertTrue(disks[0]['device_key'].startswith('host:'))
        volumes = [row for row in links if row['kind'] == 'volume']
        self.assertEqual(volumes[0]['series_target'], 'fs:old')
        self.assertEqual(volumes[0]['seen_until'], 10)
        fresh = [row for row in volumes if row['volume_id'] == 'fs:new']
        self.assertEqual(sorted(row['mount_path'] for row in fresh), ['/data', '/mnt/data'])
        self.assertEqual({row['device_key'] for row in fresh}, {disks[1]['device_key']})
        store.close()
        again = self.open()
        self.assertEqual(read_device_links(again.config.storage.path), links)

    def test_a_failed_poll_does_not_close_identity_and_an_old_reader_sees_no_view(self):
        store = self.open()
        store.commit_poll(
            'disk', 10, 5, 10, (),
            device_sightings=(('sda', SSD_A, '0:0:0:0', None),))
        store.commit_poll(
            'disk', 15, 5, 15,
            (Observation('disk.read_bytes_per_second', None, 'source_error', 'disk:sda', 'sda'),))
        open_row = read_device_links(store.config.storage.path)[0]
        self.assertIsNone(open_row['seen_until'])
        self.assertEqual(open_row['confirmed_at'], 10)
        store.commit_poll('disk', 20, 5, 20, (), device_sightings=())
        closed = read_device_links(store.config.storage.path)[0]
        self.assertEqual(closed['seen_until'], 10)
        legacy = self.root / 'old.sqlite3'
        conn = sqlite3.connect(legacy)
        conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute("INSERT INTO metadata VALUES ('product_id', 'watch-dog-metrics')")
        conn.execute("INSERT INTO metadata VALUES ('schema_version', '1')")
        conn.commit()
        conn.close()
        self.assertEqual(read_device_links(legacy), [])
