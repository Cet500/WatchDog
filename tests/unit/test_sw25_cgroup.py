"""SW25 audit coverage for Processes cgroup_io systemd paths and storage."""
from pathlib import Path
import sys
import tempfile
import unittest

from watch_dog.processes.cgroup_io import (
    CgroupIoReading, DeviceCounters, SysfsCgroupIo, collect_cgroup_io, fold_cgroup_io,
    cgroup_path_parts, parse_io_stat, resolve_cgroup_dir, safe_control_group, unit_cgroup_path,
)
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.reader import read_cgroup_io, read_cgroup_io_status, read_samples
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore


ESCAPED_SLICE = r'/system.slice/system-serial\x2dgetty.slice/serial-getty@ttyS0.service'
ESCAPED_UNIT = 'serial-getty@ttyS0.service'
ESCAPED_KEY = 'group:host-a:getty:systemd:serial-getty@ttyS0.service:inv1'


def fact(pid, started, unit='app.service', cgroup='0::/system.slice/app.service'):
    return ProcessFact(
        pid, started, 'app', '/usr/bin/app', 1, 1, 1.0, 10, 4, 8, True, cgroup, unit)


def draft_for(member, key='group:host-a:app:systemd:app.service:inv1', rule='app'):
    return GroupDraft(
        rule, key, member.unit or rule, 1, member.pid,
        (process_identity('host-a', member),), True)


class PathEscapeTests(unittest.TestCase):
    def test_systemd_slice_escape_is_a_safe_control_group(self):
        self.assertEqual(
            cgroup_path_parts(ESCAPED_SLICE),
            ('system.slice', r'system-serial\x2dgetty.slice', ESCAPED_UNIT))
        self.assertEqual(safe_control_group(ESCAPED_SLICE), ESCAPED_SLICE)
        self.assertEqual(
            unit_cgroup_path(ESCAPED_SLICE, ESCAPED_UNIT),
            ESCAPED_SLICE)
        self.assertIsNone(safe_control_group(r'/system.slice/\x2e\x2e/etc'))
        self.assertIsNone(safe_control_group(r'/system.slice/foo\x2fbar.service'))
        self.assertIsNone(safe_control_group(r'/system.slice/foo\x2'))
        self.assertIsNone(resolve_cgroup_dir('/sys/fs/cgroup', '/system.slice/../etc'))

    def test_escaped_control_group_is_collected_from_systemd(self):
        member = fact(
            5, 10, ESCAPED_UNIT,
            '0::/system.slice/system-serial\\x2dgetty.slice/serial-getty@ttyS0.service')
        draft = draft_for(member, ESCAPED_KEY, 'getty')
        seen = []

        class Recorder:
            def read(self, control_group):
                seen.append(control_group)
                return 'ok', None, 11, (DeviceCounters('8:0', 4, 8, 1, 2),)

        readings = collect_cgroup_io(
            (draft,), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={ESCAPED_UNIT: ESCAPED_SLICE}, source=Recorder())
        self.assertEqual(seen, [ESCAPED_SLICE])
        self.assertEqual(readings[0].state, 'ok')
        self.assertEqual(readings[0].control_group, ESCAPED_SLICE)
        self.assertEqual(readings[0].devices[0].wbytes, 8)

    def test_confirmed_control_group_is_used_when_member_path_is_stale(self):
        member = fact(5, 10, cgroup='0::/user.slice/user-1000.slice/session-1.scope')
        draft = draft_for(member)
        seen = []

        class Recorder:
            def read(self, control_group):
                seen.append(control_group)
                return 'ok', None, 7, (DeviceCounters('8:0', 1, 2, 1, 1),)

        readings = collect_cgroup_io(
            (draft,), (member,), host_id='host-a', platform='linux', enabled=True,
            control_groups={'app.service': '/system.slice/app.service'}, source=Recorder())
        self.assertEqual(seen, ['/system.slice/app.service'])
        self.assertEqual(readings[0].state, 'ok')
        self.assertEqual(readings[0].detail, None)

    def test_sysfs_reads_nested_slice_directory(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'cgroup.controllers').write_text('cpu io memory\n', encoding='utf-8')
        slices = ['/system.slice/serial.slice/' + ESCAPED_UNIT]
        if sys.platform.startswith('linux'):
            # On Linux a literal backslash is part of the systemd directory name.
            slices.append(ESCAPED_SLICE)
        for directory in slices:
            with self.subTest(directory=directory):
                unit = root.joinpath(*directory.lstrip('/').split('/'))
                unit.mkdir(parents=True)
                (unit / 'io.stat').write_text('8:0 rbytes=9 wbytes=15 rios=1 wios=2\n', encoding='utf-8')
                status, detail, inode, devices = SysfsCgroupIo(root).read(directory)
                self.assertEqual(status, 'ok')
                self.assertIsNone(detail)
                self.assertIsNotNone(inode)
                self.assertEqual(devices[0].wbytes, 15)


class CounterAndStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self, *, enabled=True, sample_retention=90):
        path = self.root / 'watch-dog-processes.toml'
        flag = 'true' if enabled else 'false'
        path.write_text(f'''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 30
event_retention_seconds = 90
sample_retention_seconds = {sample_retention}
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

    def publish(self, store, slot, now, member, reading, closed=('app',)):
        draft = draft_for(member)
        return store.publish_tracked(
            slot, now, 'ok', 'ok', (member,), (draft,), closed, ('app',), False, 60,
            cgroup_io=(reading,))

    def reading(self, inode, wbytes, device_bytes=None, *, rbytes=10, state='ok', detail=None):
        devices = [DeviceCounters('8:0', rbytes, wbytes, 1, 2)]
        if device_bytes is not None:
            devices.append(DeviceCounters('8:1', 1, device_bytes, 1, 1))
        return CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', state, detail, inode,
            '/system.slice/app.service', tuple(devices) if state == 'ok' else ())

    def test_missing_counter_is_unavailable_and_devices_stay_separate(self):
        parsed, detail = parse_io_stat('8:0 rbytes=10 rios=1 wios=2\n8:1 rbytes=3 wbytes=4 rios=5 wios=6\n')
        self.assertIsNone(detail)
        self.assertIsNone(parsed[0].wbytes)
        self.assertEqual(parsed[1].wbytes, 4)
        first, saved = fold_cgroup_io({}, CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'ok', None, 7,
            '/system.slice/app.service', parsed), 100)
        by_device = {item.device: item for item in first}
        self.assertEqual(by_device['8:0'].wbytes_state, 'unavailable')
        self.assertIsNone(by_device['8:0'].wbytes)
        later, _ = fold_cgroup_io(saved, CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'ok', None, 7,
            '/system.slice/app.service',
            (DeviceCounters('8:0', 12, 20, 2, 3), DeviceCounters('8:1', 3, 9, 5, 7))), 160)
        later_by_device = {item.device: item for item in later}
        self.assertEqual(later_by_device['8:0'].wbytes_state, 'gap')
        self.assertEqual(later_by_device['8:1'].wbytes, 5)
        self.assertEqual(later_by_device['8:1'].wbytes_state, 'ok')

        store = self.open()
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20, 4))
        self.publish(store, 120, 160, member, self.reading(7, 28, 4))
        rows = [row for row in read_cgroup_io(store.config.storage.path) if row['slot_start'] == 120]
        self.assertEqual({row['device'] for row in rows}, {'8:0', '8:1'})
        self.assertEqual({row['device']: row['wbytes'] for row in rows}, {'8:0': 8, '8:1': 0})
        self.assertFalse(store.publish_tracked(
            120, 160, 'ok', 'ok', (member,), (draft_for(member),), ('app',), ('app',), False, 60,
            cgroup_io=(self.reading(7, 99, 9),)))
        self.assertEqual(len(read_cgroup_io(store.config.storage.path)), 4)
        self.assertEqual(len(read_cgroup_io_status(store.config.storage.path)), 2)

    def test_source_error_does_not_reset_baseline_or_write_zero(self):
        store = self.open()
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20))
        failed = CgroupIoReading(
            'group:host-a:app:systemd:app.service:inv1', 'group', 'source_error', 'source_error')
        self.publish(store, 120, 160, member, failed)
        self.publish(store, 180, 220, member, self.reading(7, 26))
        rows = {row['slot_start']: row for row in read_cgroup_io(store.config.storage.path)}
        self.assertNotIn(120, rows)
        self.assertEqual(rows[180]['wbytes'], 6)
        self.assertEqual(rows[180]['wbytes_state'], 'ok')
        status = {row['slot_start']: row['state'] for row in read_cgroup_io_status(store.config.storage.path)}
        self.assertEqual(status[120], 'source_error')

    def test_retention_drops_old_rows_and_keeps_live_counters(self):
        store = self.open(sample_retention=50)
        member = fact(5, 10)
        self.publish(store, 60, 100, member, self.reading(7, 20, 4))
        self.publish(store, 120, 160, member, self.reading(7, 28, 4))
        store.expire(110, batch_limit=10)
        self.assertEqual(
            [row['slot_start'] for row in read_cgroup_io_status(store.config.storage.path)],
            [60, 120])
        store.expire(170, batch_limit=10)
        status = [row['slot_start'] for row in read_cgroup_io_status(store.config.storage.path)]
        samples = [row['slot_start'] for row in read_cgroup_io(store.config.storage.path)]
        self.assertEqual(status, [120])
        self.assertEqual(samples, [120, 120])
        counters = store.conn.execute('SELECT COUNT(*) AS n FROM cgroup_io_counters').fetchone()['n']
        self.assertEqual(counters, 2)
        self.publish(store, 180, 220, member, self.reading(7, 36, 6))
        later = [row for row in read_cgroup_io(store.config.storage.path) if row['slot_start'] == 180]
        by_device = {row['device']: row for row in later}
        self.assertEqual(by_device['8:0']['wbytes'], 8)
        self.assertEqual(by_device['8:0']['wbytes_state'], 'ok')

        store.publish_tracked(
            240, 280, 'ok', 'ok', (), (), ('app',), ('app',), False, 60, cgroup_io=())
        store.expire(400, batch_limit=20)
        self.assertEqual(read_cgroup_io(store.config.storage.path), [])
        self.assertEqual(read_cgroup_io_status(store.config.storage.path), [])
        leftover = store.conn.execute('SELECT COUNT(*) AS n FROM cgroup_io_counters').fetchone()['n']
        self.assertEqual(leftover, 0)
        groups = store.conn.execute('SELECT COUNT(*) AS n FROM groups').fetchone()['n']
        self.assertEqual(groups, 0)

    def test_old_database_migrates_then_collects_without_rewriting_samples(self):
        store = self.open(enabled=False)
        member = fact(5, 10)
        store.publish_tracked(
            60, 60, 'ok', 'ok', (member,), (draft_for(member),), ('app',), ('app',), False, 60)
        before = [tuple(row) for row in store.conn.execute(
            'SELECT id, write_bytes, write_state FROM samples')]
        store.conn.execute('DROP VIEW IF EXISTS processes_cgroup_io_v1')
        store.conn.execute('DROP VIEW IF EXISTS processes_cgroup_io_status_v1')
        store.conn.execute('DROP TABLE IF EXISTS cgroup_io_samples')
        store.conn.execute('DROP TABLE IF EXISTS cgroup_io_status')
        store.conn.execute('DROP TABLE IF EXISTS cgroup_io_counters')
        store.conn.commit()
        path = store.config.storage.path
        store.close()
        self.assertEqual(read_cgroup_io(path), [])
        self.assertEqual(read_samples(path, subject_kind='group')[0]['slot_start'], 60)

        enabled = self.open(enabled=True)
        after = [tuple(row) for row in enabled.conn.execute(
            'SELECT id, write_bytes, write_state FROM samples')]
        self.assertEqual(after, before)
        self.publish(enabled, 120, 160, member, self.reading(7, 20, 4))
        self.assertEqual(len(read_cgroup_io(path)), 2)
        self.assertEqual(read_cgroup_io_status(path)[0]['state'], 'ok')
        names = {row[0] for row in enabled.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('cgroup_io_counters', names)


if __name__ == '__main__':
    unittest.main()
