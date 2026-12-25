"""Race between directory stat and io.stat read, duplicate devices and large counters.

Synthetic fixtures only. Kernel io.stat values are stored as reported: lost
writeback in a user cgroup is not reconstructed with weights. A directory inode
that changes between the first stat and the file read must not produce an ok
sample that mixes generations. A repeated device and a counter outside SQLite
INTEGER stay source_error, not a partial sum or zero.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import unittest

from watch_dog.processes.cgroup_io import (
    CgroupIoReading, DeviceCounters, SQLITE_INT_MAX, SysfsCgroupIo, collect_cgroup_io,
    fold_cgroup_io, parse_io_stat, sqlite_integer,
)
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity


APP_KEY = 'group:host-a:app:systemd:app.service:inv1'
APP_PATH = '/system.slice/app.service'
EDGE = SQLITE_INT_MAX
OVERFLOW = SQLITE_INT_MAX + 1
U64_MAX = (1 << 64) - 1


def fact(pid=5, started=10):
    return ProcessFact(
        pid, started, 'app', '/usr/bin/app', 1, 1, 1.0, 10, 4, 8, True,
        '0::/system.slice/app.service', 'app.service')


def draft_for(member):
    return GroupDraft(
        'app', APP_KEY, 'app.service', 1, member.pid,
        (process_identity('host-a', member),), True)


class FixtureTree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'cgroup.controllers').write_text('cpu io memory\n', encoding='utf-8')
        self.unit = self.root / 'system.slice' / 'app.service'
        self.unit.mkdir(parents=True)
        self.write_stat('8:0 rbytes=10 wbytes=20 rios=1 wios=2 dbytes=99 dios=3\n')
        self.source = SysfsCgroupIo(self.root)

    def write_stat(self, text):
        (self.unit / 'io.stat').write_text(text, encoding='utf-8')

    def replace_unit(self, text):
        # Keep the old directory alive so ext4 cannot reuse its inode.
        self.unit.rename(self.root / 'previous-generation')
        self.unit.mkdir(parents=True)
        self.write_stat(text)


class InodeRaceTests(FixtureTree):
    def test_stable_directory_still_returns_ok_with_the_same_inode(self):
        first = self.source.read(APP_PATH)
        second = self.source.read(APP_PATH)
        self.assertEqual(first[0], 'ok')
        self.assertEqual(second[0], 'ok')
        self.assertEqual(first[2], second[2])
        self.assertEqual(first[3][0].wbytes, 20)

    def test_inode_change_between_stat_and_read_is_not_an_ok_mixed_sample(self):
        before = self.unit.stat().st_ino
        original = Path.read_text

        def racing_read(path, *args, **kwargs):
            if path.name == 'io.stat':
                self.replace_unit('8:0 rbytes=90 wbytes=100 rios=9 wios=9\n')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'read_text', racing_read):
            status, detail, inode, devices = self.source.read(APP_PATH)
        after = self.unit.stat().st_ino
        self.assertNotEqual(before, after)
        mixed = status == 'ok' and inode == sqlite_integer(int(before)) and devices and devices[0].wbytes == 100
        self.assertFalse(mixed)
        self.assertNotEqual(status, 'ok')
        self.assertEqual(devices, ())
        self.assertIsNone(inode)
        self.assertIn(status, {'unavailable', 'source_error'})
        self.assertIsNotNone(detail)

    def test_mixed_race_sample_does_not_advance_the_confirmed_baseline(self):
        status, _, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'ok')
        first, saved = fold_cgroup_io(
            {}, CgroupIoReading(APP_KEY, 'group', 'ok', None, inode, APP_PATH, devices),
            100)
        self.assertEqual(first[0].wbytes_state, 'gap')
        self.write_stat('8:0 rbytes=10 wbytes=28 rios=1 wios=3\n')
        status, _, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'ok')
        second, saved = fold_cgroup_io(
            saved, CgroupIoReading(APP_KEY, 'group', 'ok', None, inode, APP_PATH, devices),
            160)
        self.assertEqual(second[0].wbytes, 8)
        original = Path.read_text

        def racing_read(path, *args, **kwargs):
            if path.name == 'io.stat':
                self.replace_unit('8:0 rbytes=90 wbytes=100 rios=9 wios=9\n')
            return original(path, *args, **kwargs)

        with patch.object(Path, 'read_text', racing_read):
            status, detail, inode, devices = self.source.read(APP_PATH)
        raced = CgroupIoReading(APP_KEY, 'group', status, detail, inode, APP_PATH, devices)
        empty, kept = fold_cgroup_io(saved, raced, 220)
        self.assertEqual(empty, ())
        self.assertEqual(kept['8:0'].wbytes, 28)
        self.assertEqual(kept['8:0'].wbytes_at, 160)
        recovered = self.source.read(APP_PATH)
        self.assertEqual(recovered[0], 'ok')
        later, saved = fold_cgroup_io(
            kept, CgroupIoReading(
                APP_KEY, 'group', recovered[0], recovered[1], recovered[2], APP_PATH,
                recovered[3]),
            280)
        self.assertEqual(later[0].wbytes_state, 'gap')
        self.write_stat('8:0 rbytes=90 wbytes=111 rios=9 wios=10\n')
        continued_read = self.source.read(APP_PATH)
        continued, _ = fold_cgroup_io(
            saved, CgroupIoReading(
                APP_KEY, 'group', continued_read[0], continued_read[1], continued_read[2],
                APP_PATH, continued_read[3]),
            340)
        self.assertEqual(continued[0].wbytes, 11)
        self.assertEqual(continued[0].wbytes_state, 'ok')

    def test_second_stat_with_a_different_inode_rejects_the_reading(self):
        real_stat = Path.stat
        seen = {'n': 0}

        def shifting_stat(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == self.unit:
                seen['n'] += 1
                if seen['n'] > 1:
                    return SimpleNamespace(st_mode=info.st_mode, st_ino=int(info.st_ino) + 1)
            return info

        with patch.object(Path, 'stat', shifting_stat):
            status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertGreaterEqual(seen['n'], 2)
        self.assertNotEqual(status, 'ok')
        self.assertEqual(devices, ())
        self.assertIsNone(inode)
        self.assertIsNotNone(detail)

    def test_missing_io_stat_keeps_the_existing_unavailable_detail(self):
        (self.unit / 'io.stat').unlink()
        status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'unavailable')
        self.assertEqual(detail, 'io_stat_missing')
        self.assertIsNotNone(inode)
        self.assertEqual(devices, ())


class DuplicateDeviceTests(FixtureTree):
    def test_repeated_device_is_source_error_not_a_sum(self):
        parsed, reason = parse_io_stat(
            '8:0 rbytes=10 wbytes=20 rios=1 wios=2\n'
            '8:0 rbytes=3 wbytes=4 rios=5 wios=6\n')
        self.assertIsNone(parsed)
        self.assertEqual(reason, 'io_stat_duplicate_device')
        padded, padded_reason = parse_io_stat(
            '8:0 rbytes=1 wbytes=1 rios=1 wios=1\n'
            '08:00 rbytes=2 wbytes=2 rios=2 wios=2\n')
        self.assertIsNone(padded)
        self.assertEqual(padded_reason, 'io_stat_duplicate_device')
        short, short_reason = parse_io_stat(
            '8:1 rbytes=1 wbytes=1 rios=1 wios=1\n'
            '8:01 rbytes=9 wbytes=9 rios=9 wios=9\n')
        self.assertIsNone(short)
        self.assertEqual(short_reason, 'io_stat_duplicate_device')

    def test_duplicate_device_on_sysfs_read_does_not_publish_partial_counters(self):
        self.write_stat(
            '8:0 rbytes=10 wbytes=20 rios=1 wios=2\n'
            '8:1 rbytes=1 wbytes=2 rios=1 wios=1\n'
            '8:0 rbytes=30 wbytes=40 rios=3 wios=4\n')
        status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'source_error')
        self.assertEqual(detail, 'io_stat_duplicate_device')
        self.assertIsNotNone(inode)
        self.assertEqual(devices, ())
        member = fact()
        readings = collect_cgroup_io(
            (draft_for(member),), (member,), host_id='host-a', platform='linux',
            enabled=True, control_groups={'app.service': APP_PATH}, source=self.source)
        self.assertEqual(readings[0].state, 'source_error')
        self.assertEqual(readings[0].detail, 'io_stat_duplicate_device')
        self.assertEqual(readings[0].devices, ())
        empty, kept = fold_cgroup_io(
            {'8:0': _baseline(20)}, readings[0], 160)
        self.assertEqual(empty, ())
        self.assertEqual(kept['8:0'].wbytes, 20)


class LargeCounterTests(FixtureTree):
    def test_sqlite_edge_is_kept_and_larger_kernel_values_are_rejected(self):
        edge, edge_detail = parse_io_stat(
            f'8:0 rbytes={EDGE} wbytes=0 rios={EDGE} wios=1\n')
        self.assertIsNone(edge_detail)
        self.assertEqual(edge[0].rbytes, EDGE)
        for raw in (OVERFLOW, U64_MAX, -1):
            parsed, reason = parse_io_stat(
                f'8:0 rbytes={raw} wbytes=1 rios=1 wios=1\n')
            self.assertIsNone(parsed)
            self.assertEqual(reason, 'io_stat_invalid')
        self.assertIsNone(sqlite_integer(OVERFLOW))
        self.assertIsNone(sqlite_integer(U64_MAX))
        self.assertEqual(sqlite_integer(EDGE), EDGE)

    def test_overflow_read_is_source_error_and_does_not_become_zero(self):
        self.write_stat(f'8:0 rbytes=1 wbytes={OVERFLOW} rios=1 wios=1\n')
        status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'source_error')
        self.assertEqual(detail, 'io_stat_invalid')
        self.assertIsNotNone(inode)
        self.assertEqual(devices, ())
        _, saved = fold_cgroup_io(
            {}, CgroupIoReading(
                APP_KEY, 'group', 'ok', None, 7, APP_PATH,
                (DeviceCounters('8:0', 1, EDGE - 5, 1, 1),)),
            100)
        delta, kept = fold_cgroup_io(
            saved, CgroupIoReading(
                APP_KEY, 'group', 'ok', None, 7, APP_PATH,
                (DeviceCounters('8:0', 1, EDGE, 1, 2),)),
            160)
        self.assertEqual(delta[0].wbytes, 5)
        self.assertEqual(delta[0].wbytes_state, 'ok')
        overflow, kept = fold_cgroup_io(
            kept, CgroupIoReading(
                APP_KEY, 'group', 'ok', None, 7, APP_PATH,
                (DeviceCounters('8:0', 1, OVERFLOW, 1, 3),)),
            220)
        self.assertEqual(overflow[0].wbytes_state, 'unavailable')
        self.assertIsNone(overflow[0].wbytes)
        self.assertEqual(kept['8:0'].wbytes, EDGE)

    def test_inode_outside_sqlite_integer_is_rejected_before_the_file_is_trusted(self):
        real_stat = Path.stat

        def huge_inode(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == self.unit:
                return SimpleNamespace(st_mode=info.st_mode, st_ino=OVERFLOW)
            return info

        with patch.object(Path, 'stat', huge_inode):
            status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'source_error')
        self.assertEqual(detail, 'inode_invalid')
        self.assertIsNone(inode)
        self.assertEqual(devices, ())


class KernelValueBoundaryTests(FixtureTree):
    def test_reported_write_bytes_are_kept_without_writeback_weights(self):
        status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertEqual(status, 'ok')
        self.assertIsNone(detail)
        self.assertIsNotNone(inode)
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].device, '8:0')
        self.assertEqual(devices[0].rbytes, 10)
        self.assertEqual(devices[0].wbytes, 20)
        self.assertEqual(devices[0].rios, 1)
        self.assertEqual(devices[0].wios, 2)
        parsed, reason = parse_io_stat(
            '8:0 rbytes=10 wbytes=20 rios=1 wios=2 dbytes=99 dios=3\n'
            '8:16 rbytes=1 wbytes=2 rios=1 wios=1\n')
        self.assertIsNone(reason)
        self.assertEqual([item.device for item in parsed], ['8:0', '8:16'])
        self.assertEqual(parsed[0].wbytes, 20)
        self.assertEqual(parsed[1].wbytes, 2)
        self.assertEqual(sum(item.wbytes for item in parsed), 22)


def _baseline(wbytes):
    from watch_dog.processes.cgroup_io import DeviceBaseline
    return DeviceBaseline(7, 10, wbytes, 1, 2, 100, 100, 100, 100)


if __name__ == '__main__':
    unittest.main()
