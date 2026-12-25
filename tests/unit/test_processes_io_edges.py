"""Check device continuity, clock changes and errors reading cgroup counters."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import stat
import tempfile
import unittest

from watch_dog.processes.cgroup_io import (
    CgroupIoReading, DeviceBaseline, DeviceCounters, SQLITE_INT_MAX, SysfsCgroupIo,
    _direction, _latest_confirmed_at, fold_cgroup_io,
)

APP_KEY = 'group:host-a:app:systemd:app.service:inv1'
APP_PATH = '/system.slice/app.service'
OVERFLOW = SQLITE_INT_MAX + 1


def reading(inode, devices):
    return CgroupIoReading(APP_KEY, 'group', 'ok', None, inode, APP_PATH, devices)


def counters(device, wbytes, rbytes=10, rios=1, wios=2):
    return DeviceCounters(device, rbytes, wbytes, rios, wios)


def confirmed(wbytes, at, inode=7, rbytes=10):
    return DeviceBaseline(inode, rbytes, wbytes, 1, 2, at, at, at, at)


class FixtureTree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'cgroup.controllers').write_text('cpu io memory\n', encoding='utf-8')
        self.unit = self.root / 'system.slice' / 'app.service'
        self.unit.mkdir(parents=True)
        (self.unit / 'io.stat').write_text(
            '8:0 rbytes=10 wbytes=20 rios=1 wios=2\n', encoding='utf-8')
        self.source = SysfsCgroupIo(self.root)

    def unit_stat_fails(self, error, after):
        original, seen = Path.stat, {'n': 0}

        def shifting(path, *args, **kwargs):
            if path == self.unit:
                seen['n'] += 1
                if seen['n'] > after:
                    raise error()
            return original(path, *args, **kwargs)

        return patch.object(Path, 'stat', shifting), seen

    def io_stat_fails(self, error):
        original = Path.read_text

        def failing(path, *args, **kwargs):
            if path.name == 'io.stat':
                raise error()
            return original(path, *args, **kwargs)

        return patch.object(Path, 'read_text', failing)


class ConfirmationAfterFirstStatTests(FixtureTree):
    def test_removed_directory_after_io_stat_read_is_not_an_ok_sample(self):
        patched, seen = self.unit_stat_fails(FileNotFoundError, after=1)
        with patched:
            status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertGreaterEqual(seen['n'], 2)
        self.assertEqual((status, detail, inode, devices),
                         ('unavailable', 'cgroup_missing', None, ()))
        empty, kept = fold_cgroup_io(
            {'8:0': confirmed(20, 100)},
            CgroupIoReading(APP_KEY, 'group', status, detail, inode, APP_PATH, devices), 160)
        self.assertEqual((empty, kept['8:0'].wbytes), ((), 20))

    def test_denied_or_broken_second_stat_rejects_the_reading(self):
        for error, expected in (
                (PermissionError, ('permission_denied', None)),
                (OSError, ('unavailable', 'source_error'))):
            patched, seen = self.unit_stat_fails(error, after=1)
            with patched:
                status, detail, inode, devices = self.source.read(APP_PATH)
            self.assertGreaterEqual(seen['n'], 2)
            self.assertEqual((status, detail, inode, devices),
                             (expected[0], expected[1], None, ()))

    def test_second_stat_that_is_not_a_directory_is_cgroup_missing(self):
        original, seen = Path.stat, {'n': 0}

        def file_on_confirm(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == self.unit:
                seen['n'] += 1
                if seen['n'] > 1:
                    return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_ino=info.st_ino)
            return info

        with patch.object(Path, 'stat', file_on_confirm):
            status, detail, inode, devices = self.source.read(APP_PATH)
        self.assertGreaterEqual(seen['n'], 2)
        self.assertEqual((status, detail, inode, devices),
                         ('unavailable', 'cgroup_missing', None, ()))

    def test_io_stat_denied_or_oserror_after_first_stat_keeps_the_inode(self):
        first = self.unit.stat().st_ino
        with self.io_stat_fails(PermissionError):
            denied = self.source.read(APP_PATH)
        self.assertEqual((denied[0], denied[2], denied[3]), ('permission_denied', first, ()))
        with self.io_stat_fails(OSError):
            broken = self.source.read(APP_PATH)
        self.assertEqual((broken[0], broken[1], broken[2], broken[3]),
                         ('unavailable', 'source_error', first, ()))

    def test_first_stat_denied_oserror_or_file_is_not_an_ok_sample(self):
        patched, _ = self.unit_stat_fails(PermissionError, after=0)
        with patched:
            self.assertEqual(self.source.read(APP_PATH)[0], 'permission_denied')
        patched, _ = self.unit_stat_fails(OSError, after=0)
        with patched:
            self.assertEqual(self.source.read(APP_PATH)[:2], ('unavailable', 'source_error'))
        self.unit.rename(self.root / 'previous-generation')
        self.unit.write_text('not-a-directory\n', encoding='utf-8')
        self.assertEqual(self.source.read(APP_PATH)[:2], ('unavailable', 'cgroup_missing'))


class SkippedAndReturningDeviceTests(unittest.TestCase):
    def test_skipped_device_returns_from_its_own_confirmed_baseline(self):
        extra = dict(rbytes=1, rios=1, wios=1)
        _, saved = fold_cgroup_io(
            {}, reading(7, (counters('8:0', 20), counters('8:1', 4, **extra))), 100)
        skipped, saved = fold_cgroup_io(saved, reading(7, (counters('8:0', 28),)), 160)
        self.assertEqual([item.device for item in skipped], ['8:0'])
        self.assertEqual((saved['8:1'].wbytes, saved['8:1'].wbytes_at), (4, 100))
        returned, saved = fold_cgroup_io(
            saved, reading(7, (counters('8:0', 36), counters('8:1', 9, **extra))), 220)
        by_device = {item.device: item for item in returned}
        self.assertEqual((by_device['8:0'].wbytes, by_device['8:0'].wbytes_state), (8, 'ok'))
        self.assertEqual((by_device['8:1'].wbytes, by_device['8:1'].wbytes_from,
                          by_device['8:1'].wbytes_to, saved['8:1'].wbytes), (5, 100, 220, 9))

    def test_rewound_clock_keeps_skipped_device_and_does_not_store_a_new_one(self):
        extra = dict(rbytes=1, rios=1, wios=1)
        _, saved = fold_cgroup_io(
            {}, reading(7, (counters('8:0', 20), counters('8:1', 4, **extra))), 100)
        _, saved = fold_cgroup_io(saved, reading(7, (counters('8:0', 28),)), 160)
        deltas, kept = fold_cgroup_io(
            saved, reading(99, (counters('8:0', 40), counters('8:2', 9))), 120)
        by_device = {item.device: item for item in deltas}
        self.assertEqual(by_device['8:0'].wbytes_state, 'gap')
        self.assertEqual((by_device['8:2'].wbytes_state, by_device['8:2'].wbytes), ('gap', None))
        self.assertEqual(set(kept), {'8:0', '8:1'})
        self.assertEqual((kept['8:0'].inode, kept['8:0'].wbytes, kept['8:0'].wbytes_at),
                         (7, 28, 160))
        self.assertEqual((kept['8:1'].wbytes, kept['8:1'].wbytes_at), (4, 100))
        recovered, _ = fold_cgroup_io(
            kept, reading(7, (counters('8:0', 36), counters('8:1', 9, **extra))), 220)
        later = {item.device: item for item in recovered}
        self.assertEqual((later['8:0'].wbytes, later['8:0'].wbytes_from), (8, 160))
        self.assertEqual((later['8:1'].wbytes, later['8:1'].wbytes_from), (5, 100))


class ClockRewindAndOverflowTests(unittest.TestCase):
    def test_missing_clocks_and_empty_baseline_do_not_mark_the_group_stale(self):
        self.assertIsNone(_latest_confirmed_at(None))
        self.assertIsNone(_latest_confirmed_at(DeviceBaseline(7, 10, 20, 1, 2)))
        previous = {'8:0': confirmed(28, 160), '8:1': DeviceBaseline(7, 1, 4, 1, 1), '8:2': None}
        deltas, kept = fold_cgroup_io(
            previous, reading(7, (counters('8:0', 40), counters('8:1', 9), counters('8:2', 3))),
            120)
        by_device = {item.device: item for item in deltas}
        self.assertEqual({item.wbytes_state for item in deltas}, {'gap'})
        self.assertIsNone(by_device['8:2'].wbytes)
        self.assertEqual((kept['8:0'].wbytes, kept['8:1'].wbytes, kept['8:2']), (28, 4, None))

    def test_rewound_missing_or_overflow_counter_keeps_the_confirmed_baseline(self):
        _, saved = fold_cgroup_io({}, reading(7, (counters('8:0', 20),)), 100)
        _, saved = fold_cgroup_io(saved, reading(7, (counters('8:0', 28),)), 160)
        missing, kept = fold_cgroup_io(
            saved, reading(7, (DeviceCounters('8:0', 10, None, 1, 2),)), 120)
        self.assertEqual((missing[0].wbytes_state, missing[0].wbytes), ('unavailable', None))
        overflow, kept = fold_cgroup_io(saved, reading(7, (counters('8:0', OVERFLOW),)), 90)
        self.assertEqual((overflow[0].wbytes_state, overflow[0].wbytes), ('unavailable', None))
        self.assertEqual((kept['8:0'].wbytes, kept['8:0'].wbytes_at), (28, 160))
        resumed, _ = fold_cgroup_io(kept, reading(7, (counters('8:0', 36),)), 220)
        self.assertEqual((resumed[0].wbytes, resumed[0].wbytes_from, resumed[0].wbytes_to),
                         (8, 160, 220))

    def test_equal_or_older_clock_in_direction_does_not_replace_the_baseline(self):
        self.assertEqual(_direction(20, 160, 28, 160), (None, 'gap', 20, 160, None, None))
        self.assertEqual(_direction(20, 160, 28, 90), (None, 'gap', 20, 160, None, None))
        self.assertEqual(_direction(20, 160, OVERFLOW, 220)[1], 'unavailable')
        self.assertEqual(_direction(20, 160, 28, 220), (8, 'ok', 28, 220, 160, 220))

    def test_forward_overflow_is_unavailable_and_does_not_become_zero(self):
        _, saved = fold_cgroup_io({}, reading(7, (counters('8:0', SQLITE_INT_MAX - 5),)), 100)
        edge, saved = fold_cgroup_io(saved, reading(7, (counters('8:0', SQLITE_INT_MAX),)), 160)
        self.assertEqual((edge[0].wbytes, edge[0].wbytes_state), (5, 'ok'))
        overflow, kept = fold_cgroup_io(saved, reading(7, (counters('8:0', OVERFLOW),)), 220)
        self.assertEqual((overflow[0].wbytes_state, overflow[0].wbytes), ('unavailable', None))
        self.assertEqual(kept['8:0'].wbytes, SQLITE_INT_MAX)


if __name__ == '__main__':
    unittest.main()
