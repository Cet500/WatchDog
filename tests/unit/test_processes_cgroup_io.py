from pathlib import Path
import tempfile
import unittest

from watch_dog.processes.cgroup_io import (
    CgroupIoReading, DeviceCounters, SysfsCgroupIo, collect_cgroup_io, fold_cgroup_io,
    parse_io_stat, resolve_cgroup_dir, unified_cgroup_path,
)
from watch_dog.processes.config import RuleSpec, load_processes_config
from watch_dog.processes.reader import (
    read_cgroup_io, read_cgroup_io_status, read_samples,
)
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore


def fact(pid, started, unit='app.service', cgroup='0::/system.slice/app.service'):
    return ProcessFact(
        pid, started, 'app', '/usr/bin/app', 1, 1, 1.0, 10, 4, 8, True, cgroup, unit)


def draft_for(member, key='group:host-a:app:systemd:app.service:inv1'):
    return GroupDraft(
        'app', key, 'app.service', 1, member.pid,
        (process_identity('host-a', member),), True)


class ParseTests(unittest.TestCase):
    def test_parse_keeps_devices_separate_and_rejects_duplicates(self):
        parsed, detail = parse_io_stat(
            '8:0 rbytes=10 wbytes=20 rios=1 wios=2 dbytes=9 dios=3\n'
            '8:1 rbytes=3 wbytes=4 rios=5 wios=6\n')
        self.assertIsNone(detail)
        self.assertEqual([item.device for item in parsed], ['8:0', '8:1'])
        self.assertEqual(parsed[0].wbytes, 20)
        self.assertEqual(parsed[1].rios, 5)
        bad, reason = parse_io_stat('8:0 rbytes=1 wbytes=1 rios=1 wios=1\n08:00 rbytes=2 wbytes=2 rios=2 wios=2\n')
        self.assertIsNone(bad)
        self.assertEqual(reason, 'io_stat_duplicate_device')
        broken, invalid = parse_io_stat('not-a-device rbytes=1\n')
        self.assertIsNone(broken)
        self.assertEqual(invalid, 'io_stat_invalid')
        huge, overflow = parse_io_stat('8:0 rbytes=9223372036854775808 wbytes=1 rios=1 wios=1\n')
        self.assertIsNone(huge)
        self.assertEqual(overflow, 'io_stat_invalid')
        edge, edge_detail = parse_io_stat('8:0 rbytes=9223372036854775807 wbytes=0 rios=1 wios=1\n')
        self.assertIsNone(edge_detail)
        self.assertEqual(edge[0].rbytes, 9223372036854775807)
        empty, empty_detail = parse_io_stat('\n')
        self.assertEqual(empty, ())
        self.assertIsNone(empty_detail)

    def test_unified_path_and_unsafe_control_group(self):
        self.assertEqual(unified_cgroup_path('0::/system.slice/app.service\n'), '/system.slice/app.service')
        self.assertIsNone(unified_cgroup_path('1:memory:/system.slice/app.service\n'))
        self.assertIsNone(resolve_cgroup_dir('/sys/fs/cgroup', '/system.slice/../etc'))
        self.assertIsNone(resolve_cgroup_dir('/sys/fs/cgroup', '/'))


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'cgroup.controllers').write_text('cpu io memory\n', encoding='utf-8')
        self.unit = self.root / 'system.slice' / 'app.service'
        self.unit.mkdir(parents=True)
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=100 wbytes=200 rios=3 wios=4\n'
            '8:1 rbytes=10 wbytes=20 rios=1 wios=2\n',
            encoding='utf-8')
        self.source = SysfsCgroupIo(self.root)

    def test_collects_only_unambiguous_systemd_groups(self):
        member = fact(5, 10)
        draft = draft_for(member)
        windows = GroupDraft(
            'win', 'group:host-a:win:root:9:1', 'app', 1, 9,
            (process_identity('host-a', member),), True)
        readings = collect_cgroup_io(
            (draft, windows), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'}, source=self.source)
        self.assertEqual(len(readings), 1)
        self.assertEqual(readings[0].state, 'ok')
        self.assertEqual({item.device for item in readings[0].devices}, {'8:0', '8:1'})
        self.assertEqual(sum(item.wbytes for item in readings[0].devices), 220)

    def test_shared_cgroup_and_incomplete_membership_are_not_collected(self):
        member = fact(5, 10)
        first = draft_for(member)
        second = draft_for(member, 'group:host-a:other:systemd:app.service:inv1')
        shared = collect_cgroup_io(
            (first, second), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'}, source=self.source)
        self.assertEqual({item.detail for item in shared}, {'cgroup_shared'})
        confirmed = collect_cgroup_io(
            (first,), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'}, source=self.source,
            cgroup_complete=False)
        self.assertEqual(confirmed[0].state, 'ok')
        self.assertEqual(confirmed[0].control_group, '/system.slice/app.service')
        unread = collect_cgroup_io(
            (first,), (member,), host_id='host-a', platform='linux', enabled=True,
            source=self.source, cgroup_complete=False)
        self.assertEqual(unread[0].detail, 'membership_unconfirmed')

    def test_missing_file_and_disabled_collection(self):
        member = fact(5, 10)
        draft = draft_for(member)
        (self.unit / 'io.stat').unlink()
        missing = collect_cgroup_io(
            (draft,), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'}, source=self.source)
        self.assertEqual(missing[0].state, 'unavailable')
        self.assertEqual(missing[0].detail, 'io_stat_missing')
        self.assertEqual(
            collect_cgroup_io(
                (draft,), (member,), host_id='host-a', platform='linux', enabled=False,
                source=self.source),
            ())

    def test_permission_denied_is_not_zero(self):
        class Denied:
            def read(self, control_group):
                return 'permission_denied', None, 11, ()

        member = fact(5, 10)
        readings = collect_cgroup_io(
            (draft_for(member),), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'}, source=Denied())
        self.assertEqual(readings[0].state, 'permission_denied')
        self.assertEqual(readings[0].devices, ())


class FoldTests(unittest.TestCase):
    def test_first_sample_reset_and_inode_change_are_gaps(self):
        reading = CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'ok', None, 7,
            '/system.slice/app.service',
            (DeviceCounters('8:0', 10, 20, 1, 2), DeviceCounters('8:1', 1, 2, 3, 4)))
        first, saved = fold_cgroup_io({}, reading, 100)
        self.assertEqual({item.wbytes_state for item in first}, {'gap'})
        later = CgroupIoReading(
            reading.identity_key, 'group', 'ok', None, 7, reading.control_group,
            (DeviceCounters('8:0', 10, 25, 1, 3), DeviceCounters('8:1', 1, 2, 3, 4)))
        second, saved = fold_cgroup_io(saved, later, 160)
        by_device = {item.device: item for item in second}
        self.assertEqual(by_device['8:0'].wbytes, 5)
        self.assertEqual(by_device['8:0'].wbytes_state, 'ok')
        self.assertEqual(by_device['8:0'].wios, 1)
        self.assertEqual(by_device['8:1'].wbytes, 0)
        reset = CgroupIoReading(
            reading.identity_key, 'group', 'ok', None, 7, reading.control_group,
            (DeviceCounters('8:0', 10, 1, 1, 1),))
        third, saved = fold_cgroup_io(saved, reset, 220)
        self.assertEqual(third[0].wbytes_state, 'gap')
        moved = CgroupIoReading(
            reading.identity_key, 'group', 'ok', None, 99, reading.control_group,
            (DeviceCounters('8:0', 50, 80, 9, 9),))
        fourth, _ = fold_cgroup_io(saved, moved, 280)
        self.assertEqual(fourth[0].wbytes_state, 'gap')
        denied = CgroupIoReading(reading.identity_key, 'group', 'permission_denied')
        empty, kept = fold_cgroup_io(saved, denied, 300)
        self.assertEqual(empty, ())
        self.assertEqual(kept['8:0'].wbytes, 1)

    def test_inode_is_kept_per_device_when_membership_changes(self):
        key = 'group:host-a:app:systemd:app.service:inv1'
        path = '/system.slice/app.service'
        both = CgroupIoReading(
            key, 'group', 'ok', None, 7, path,
            (DeviceCounters('8:0', 10, 20, 1, 2), DeviceCounters('8:1', 1, 4, 1, 1)))
        _, saved = fold_cgroup_io({}, both, 100)
        only_a = CgroupIoReading(
            key, 'group', 'ok', None, 99, path, (DeviceCounters('8:0', 11, 21, 1, 2),))
        first_new, saved = fold_cgroup_io(saved, only_a, 160)
        self.assertEqual(first_new[0].device, '8:0')
        self.assertEqual(first_new[0].wbytes_state, 'gap')
        self.assertNotIn('8:1', saved)
        self.assertEqual(saved['8:0'].inode, 99)
        both_again = CgroupIoReading(
            key, 'group', 'ok', None, 99, path,
            (DeviceCounters('8:0', 11, 30, 1, 3), DeviceCounters('8:1', 1, 9, 1, 2)))
        second, saved = fold_cgroup_io(saved, both_again, 220)
        by_device = {item.device: item for item in second}
        self.assertEqual(by_device['8:0'].wbytes, 9)
        self.assertEqual(by_device['8:0'].wbytes_state, 'ok')
        self.assertEqual(by_device['8:1'].wbytes_state, 'gap')
        self.assertIsNone(by_device['8:1'].wbytes)
        self.assertEqual(saved['8:1'].inode, 99)
        self.assertEqual(saved['8:1'].wbytes, 9)

    def test_empty_reading_keeps_same_inode_and_drops_new_inode(self):
        key = 'group:host-a:app:systemd:app.service:inv1'
        path = '/system.slice/app.service'
        both = CgroupIoReading(
            key, 'group', 'ok', None, 7, path,
            (DeviceCounters('8:0', 10, 20, 1, 2), DeviceCounters('8:1', 1, 4, 1, 1)))
        _, saved = fold_cgroup_io({}, both, 100)
        empty_same = CgroupIoReading(key, 'group', 'ok', None, 7, path, ())
        deltas, kept = fold_cgroup_io(saved, empty_same, 160)
        self.assertEqual(deltas, ())
        self.assertEqual(set(kept), {'8:0', '8:1'})
        later = CgroupIoReading(
            key, 'group', 'ok', None, 7, path,
            (DeviceCounters('8:0', 10, 25, 1, 3), DeviceCounters('8:1', 1, 4, 1, 1)))
        continued, kept = fold_cgroup_io(kept, later, 220)
        by_device = {item.device: item for item in continued}
        self.assertEqual(by_device['8:0'].wbytes, 5)
        empty_new = CgroupIoReading(key, 'group', 'ok', None, 42, path, ())
        gone, cleared = fold_cgroup_io(kept, empty_new, 280)
        self.assertEqual(gone, ())
        self.assertEqual(cleared, {})
        revived = CgroupIoReading(
            key, 'group', 'ok', None, 42, path, (DeviceCounters('8:0', 3, 4, 1, 1),))
        first, _ = fold_cgroup_io(cleared, revived, 340)
        self.assertEqual(first[0].wbytes_state, 'gap')


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self, enabled):
        path = self.root / 'watch-dog-processes.toml'
        flag = 'true' if enabled else 'false'
        path.write_text(f'''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[docker]
enabled = false
[cgroup_io]
enabled = {flag}
[[rules]]
id = "app"
systemd_unit = "app.service"
''', encoding='utf-8')
        store = ProcessesStore(load_processes_config(path, platform='linux'))
        self.addCleanup(store.close)
        return store

    def publish(self, store, slot, now, member, reading):
        draft = draft_for(member)
        return store.publish_tracked(
            slot, now, 'ok', 'ok', (member,), (draft,), ('app',), ('app',), False, 60,
            cgroup_io=(reading,))

    def reading(self, inode, wbytes, device_bytes=None):
        devices = [DeviceCounters('8:0', 10, wbytes, 1, 2)]
        if device_bytes is not None:
            devices.append(DeviceCounters('8:1', 1, device_bytes, 1, 1))
        return CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'ok', None, inode,
            '/system.slice/app.service', tuple(devices))

    def test_disabled_collection_keeps_old_sample_fields(self):
        store = self.open(False)
        member = fact(5, 10)
        self.publish(store, 60, 60, member, self.reading(7, 20))
        samples = read_samples(store.config.storage.path, subject_kind='group')
        self.assertEqual(len(samples), 1)
        self.assertIn('write_bytes', samples[0])
        self.assertEqual(read_cgroup_io(store.config.storage.path), [])
        self.assertEqual(read_cgroup_io_status(store.config.storage.path), [])

    def test_enabled_collection_writes_device_deltas_without_duplicates(self):
        store = self.open(True)
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20, 4))
        self.publish(store, 120, 160, member, self.reading(7, 28, 4))
        self.assertFalse(store.publish_tracked(
            120, 160, 'ok', 'ok', (member,), (draft_for(member),), ('app',), ('app',), False, 60,
            cgroup_io=(self.reading(7, 99, 9),)))
        rows = read_cgroup_io(store.config.storage.path, subject_kind='group')
        self.assertEqual(len(rows), 4)
        later = [row for row in rows if row['slot_start'] == 120]
        by_device = {row['device']: row for row in later}
        self.assertEqual(by_device['8:0']['wbytes'], 8)
        self.assertEqual(by_device['8:0']['wbytes_state'], 'ok')
        self.assertEqual(by_device['8:1']['wbytes'], 0)
        self.assertEqual((by_device['8:0']['wbytes_from'], by_device['8:0']['wbytes_to']), (100, 160))
        samples = read_samples(store.config.storage.path, subject_kind='group')
        self.assertEqual(samples[-1]['write_state'], 'ok')
        status = read_cgroup_io_status(store.config.storage.path)
        self.assertEqual([row['state'] for row in status], ['ok', 'ok'])

    def test_permission_denied_and_inode_reset_do_not_become_zero(self):
        store = self.open(True)
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20))
        denied = CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'permission_denied', None, 7,
            '/system.slice/app.service')
        self.publish(store, 120, 160, member, denied)
        self.publish(store, 180, 220, member, self.reading(7, 26))
        self.publish(store, 240, 280, member, self.reading(42, 30))
        rows = {row['slot_start']: row for row in read_cgroup_io(store.config.storage.path)}
        self.assertEqual(rows[180]['wbytes'], 6)
        self.assertEqual(rows[180]['wbytes_state'], 'ok')
        self.assertEqual((rows[180]['wbytes_from'], rows[180]['wbytes_to']), (100, 220))
        self.assertEqual(rows[240]['wbytes_state'], 'gap')
        self.assertIsNone(rows[240]['wbytes'])
        status = {row['slot_start']: row['state'] for row in read_cgroup_io_status(store.config.storage.path)}
        self.assertEqual(status[120], 'permission_denied')
        self.assertNotIn(120, rows)

    def test_inode_change_does_not_reuse_absent_device_or_reset_kept_device(self):
        store = self.open(True)
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20, 4))
        self.publish(store, 120, 160, member, self.reading(7, 28, 4))
        only_a = CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'ok', None, 99,
            '/system.slice/app.service', (DeviceCounters('8:0', 10, 40, 1, 2),))
        self.publish(store, 180, 220, member, only_a)
        self.publish(store, 240, 280, member, self.reading(99, 48, 9))
        rows = read_cgroup_io(store.config.storage.path)
        by_slot = {}
        for row in rows:
            by_slot.setdefault(row['slot_start'], {})[row['device']] = row
        self.assertEqual(by_slot[180]['8:0']['wbytes_state'], 'gap')
        self.assertNotIn('8:1', by_slot[180])
        self.assertEqual(by_slot[240]['8:0']['wbytes'], 8)
        self.assertEqual(by_slot[240]['8:0']['wbytes_state'], 'ok')
        self.assertEqual(by_slot[240]['8:1']['wbytes_state'], 'gap')
        self.assertIsNone(by_slot[240]['8:1']['wbytes'])
        counters = {
            row['device']: row['inode']
            for row in store.conn.execute('SELECT device, inode FROM cgroup_io_counters')}
        self.assertEqual(counters, {'8:0': 99, '8:1': 99})

    def test_skipped_slot_and_repeated_slot_do_not_write_extra_rows(self):
        store = self.open(True)
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20, 4))
        self.publish(store, 180, 220, member, self.reading(7, 32, 6))
        self.assertFalse(store.publish_tracked(
            180, 220, 'ok', 'ok', (member,), (draft_for(member),), ('app',), ('app',), False, 60,
            cgroup_io=(self.reading(7, 99, 9),)))
        rows = read_cgroup_io(store.config.storage.path)
        later = [row for row in rows if row['slot_start'] == 180]
        by_device = {row['device']: row for row in later}
        self.assertEqual(len(rows), 4)
        self.assertEqual(by_device['8:0']['wbytes'], 12)
        self.assertEqual((by_device['8:0']['wbytes_from'], by_device['8:0']['wbytes_to']), (100, 220))
        self.assertEqual(by_device['8:1']['wbytes'], 2)
        status = read_cgroup_io_status(store.config.storage.path)
        self.assertEqual([row['slot_start'] for row in status], [60, 180])
        samples = store.conn.execute('SELECT COUNT(*) AS n FROM cgroup_io_samples').fetchone()['n']
        counters = store.conn.execute('SELECT COUNT(*) AS n FROM cgroup_io_counters').fetchone()['n']
        self.assertEqual(samples, 4)
        self.assertEqual(counters, 2)

    def test_large_sqlite_counter_is_stored_and_overflow_does_not_crash(self):
        store = self.open(True)
        member = fact(5, 10)
        edge = 9223372036854775807
        first = CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'ok', None, 7,
            '/system.slice/app.service', (DeviceCounters('8:0', 1, edge - 5, 1, 1),))
        second = CgroupIoReading(
            first.identity_key, 'group', 'ok', None, 7, first.control_group,
            (DeviceCounters('8:0', 1, edge, 1, 2),))
        self.publish(store, 60, 100, member, first)
        self.publish(store, 120, 160, member, second)
        rows = {row['slot_start']: row for row in read_cgroup_io(store.config.storage.path)}
        self.assertEqual(rows[120]['wbytes'], 5)
        self.assertEqual(rows[120]['wbytes_state'], 'ok')
        overflow = CgroupIoReading(
            first.identity_key, 'group', 'ok', None, 7, first.control_group,
            (DeviceCounters('8:0', 1, 9223372036854775808, 1, 3),))
        self.publish(store, 180, 220, member, overflow)
        later = [row for row in read_cgroup_io(store.config.storage.path) if row['slot_start'] == 180]
        self.assertEqual(later[0]['wbytes_state'], 'unavailable')
        self.assertIsNone(later[0]['wbytes'])
        kept = store.conn.execute(
            'SELECT wbytes FROM cgroup_io_counters WHERE device=?', ('8:0',)).fetchone()
        self.assertEqual(kept['wbytes'], edge)

    def test_old_database_migrates_without_rewriting_samples(self):
        store = self.open(False)
        member = fact(5, 10)
        store.publish_tracked(
            60, 60, 'ok', 'ok', (member,), (draft_for(member),), ('app',), ('app',), False, 60)
        before = [tuple(row) for row in store.conn.execute('SELECT id, write_bytes, write_state FROM samples')]
        store.conn.execute('DROP VIEW IF EXISTS processes_cgroup_io_v1')
        store.conn.execute('DROP VIEW IF EXISTS processes_cgroup_io_status_v1')
        store.conn.execute('DROP TABLE IF EXISTS cgroup_io_samples')
        store.conn.execute('DROP TABLE IF EXISTS cgroup_io_status')
        store.conn.execute('DROP TABLE IF EXISTS cgroup_io_counters')
        store.conn.commit()
        path = store.config.storage.path
        store.close()
        self.assertEqual(read_cgroup_io(path), [])
        again = ProcessesStore(store.config)
        self.addCleanup(again.close)
        after = [tuple(row) for row in again.conn.execute('SELECT id, write_bytes, write_state FROM samples')]
        self.assertEqual(after, before)
        self.assertEqual(read_samples(path, subject_kind='group')[0]['slot_start'], 60)
        self.assertEqual(read_cgroup_io(path), [])
        names = {row[0] for row in again.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('cgroup_io_samples', names)


if __name__ == '__main__':
    unittest.main()
