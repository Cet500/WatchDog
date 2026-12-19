import errno
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from watch_dog.filesystem import MountView, assess_filesystem, covering_mount, probe_filesystem
from watch_dog.metrics.config import SERIES_BY_GROUP, UNITS
from watch_dog.metrics.sources import (
    KnownMount, KnownVolume, VolumeCensus, VolumeInfo, plan_volume_observations,
)
from watch_dog.metrics.volumes_linux import (
    FilesystemSample, MountRecord, census_from_mounts, inodes_from_counts, read_ext4_files,
    sample_filesystem,
)
from watch_dog.metrics.volumes_windows import DriveRecord, classify_drives


UTC = timezone.utc
BASE = datetime(2026, 12, 17, 12, tzinfo=UTC)


def _mount(point, volume, mode, fstype='ext4', major=8, minor=1):
    return MountView(point, volume, mode, fstype, major, minor)


def _sample(free=10, total=20, errors=None, checked_ext4=False, inode_reason=None, ext4_reason=None):
    return FilesystemSample(
        checked_inodes=True,
        inodes_total=None if inode_reason else total,
        inodes_free=None if inode_reason else free,
        inode_reason=inode_reason,
        checked_ext4=checked_ext4,
        ext4_errors=None if ext4_reason or errors is None else errors,
        ext4_first_error_time=0 if checked_ext4 and ext4_reason is None and errors is not None else None,
        ext4_last_error_time=0 if checked_ext4 and ext4_reason is None and errors is not None else None,
        ext4_errors_reason=ext4_reason,
        ext4_first_reason=ext4_reason,
        ext4_last_reason=ext4_reason,
    )


class InodeAndExt4ReaderTests(unittest.TestCase):
    def test_zero_free_inodes_stay_a_measurement_and_zero_files_do_not(self):
        zero_free = inodes_from_counts(10, 0)
        self.assertEqual((zero_free.inodes_total, zero_free.inodes_free, zero_free.inode_reason), (10, 0, None))
        unaccounted = inodes_from_counts(0, 0)
        self.assertEqual(unaccounted.inode_reason, 'unsupported')
        self.assertIsNone(unaccounted.inodes_free)
        self.assertEqual(inodes_from_counts(10, 11).inode_reason, 'invalid_reading')
        self.assertEqual(inodes_from_counts(10, -1).inode_reason, 'invalid_reading')

    def test_ext4_sysfs_reads_three_files_and_keeps_a_bad_field_local(self):
        seen = []

        def read_link(path):
            seen.append(path)
            return '../../devices/block/sda/sda1'

        def read_text(path):
            seen.append(path)
            if path.endswith('errors_count'):
                return '4\n'
            if path.endswith('first_error_time'):
                return 'nope\n'
            return '0\n'

        sample = read_ext4_files(8, 1, 'ext4', read_link, read_text, lambda path: path == '/sys/fs/ext4/sda1')
        self.assertEqual(sample.ext4_errors, 4)
        self.assertEqual(sample.ext4_first_reason, 'source_error')
        self.assertEqual(sample.ext4_last_error_time, 0)
        self.assertIsNone(sample.ext4_last_reason)
        self.assertEqual(seen, [
            '/sys/dev/block/8:1',
            '/sys/fs/ext4/sda1/errors_count',
            '/sys/fs/ext4/sda1/first_error_time',
            '/sys/fs/ext4/sda1/last_error_time',
        ])
        self.assertIsNone(read_ext4_files(8, 1, 'xfs', read_link, read_text, lambda _path: True))

    def test_missing_sysfs_permission_and_stat_failure_stay_on_their_own_facts(self):
        missing = read_ext4_files(
            8, 1, 'ext4',
            lambda _path: (_ for _ in ()).throw(FileNotFoundError(errno.ENOENT, 'gone')),
            lambda _path: '1', lambda _path: False)
        self.assertEqual(missing.ext4_errors_reason, 'unavailable')
        denied = read_ext4_files(
            8, 1, 'ext4',
            lambda _path: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'no')),
            lambda _path: '1', lambda _path: True)
        self.assertEqual(denied.ext4_errors_reason, 'permission_denied')

        def statvfs(_path):
            raise PermissionError(errno.EACCES, 'no')

        calls = []

        def ext4(mount):
            calls.append(mount.mount_point)
            return FilesystemSample(checked_ext4=True, ext4_errors=2, ext4_first_error_time=1, ext4_last_error_time=1)

        mount = MountRecord('/data', 'ext4', '/dev/sda1', frozenset({'rw'}), 8, 1)
        sample = sample_filesystem(mount, statvfs, ext4)
        self.assertEqual(sample.inode_reason, 'permission_denied')
        self.assertEqual(sample.ext4_errors, 2)
        self.assertEqual(calls, ['/data'])


class VolumeSeriesTests(unittest.TestCase):
    def test_registry_names_the_new_volume_series(self):
        names = (
            'volume.inodes_total', 'volume.inodes_free', 'volume.mount_rw',
            'volume.ext4_errors', 'volume.ext4_first_error_time', 'volume.ext4_last_error_time',
        )
        for name in names:
            self.assertIn(name, SERIES_BY_GROUP['volumes'])
            self.assertIn(name, UNITS)

    def test_mount_flags_inodes_and_ext4_stay_isolated_per_volume(self):
        bad = VolumeInfo(
            'fs:bad', '/bad', ('/bad',), 4, None, True,
            inode_checked=True, inode_reason='permission_denied',
            ext4_checked=True, ext4_errors_reason='unavailable',
            ext4_first_reason='unavailable', ext4_last_reason='unavailable')
        good = VolumeInfo(
            'fs:good', '/good', ('/good', '/good-ro'), 9, None, True,
            mount_modes=(('/good', 'rw'), ('/good-ro', 'ro')),
            inode_checked=True, inodes_total=8, inodes_free=0,
            ext4_checked=True, ext4_errors=3, ext4_first_error_time=10, ext4_last_error_time=0)
        points = {
            (item.metric, item.target_id): item
            for item in plan_volume_observations(None, VolumeCensus(True, None, (bad, good), ()), ())}
        self.assertEqual(points['volume.free', 'fs:good'].value, 9)
        self.assertEqual(points['volume.inodes_free', 'fs:good'].value, 0)
        self.assertIsNone(points['volume.inodes_free', 'fs:good'].reason)
        self.assertEqual(points['volume.inodes_free', 'fs:bad'].reason, 'permission_denied')
        self.assertIsNone(points['volume.inodes_free', 'fs:bad'].value)
        self.assertEqual(points['volume.ext4_errors', 'fs:bad'].reason, 'unavailable')
        self.assertIsNone(points['volume.ext4_errors', 'fs:bad'].value)
        self.assertEqual(points['volume.ext4_errors', 'fs:good'].value, 3)
        self.assertEqual(points['volume.ext4_last_error_time', 'fs:good'].value, 0)
        self.assertEqual(points['volume.mount_rw', 'mount:/good'].value, 1)
        self.assertEqual(points['volume.mount_rw', 'mount:/good-ro'].value, 0)
        self.assertEqual(points['volume.mount_rw', 'mount:/good'].metadata['volume_id'], 'fs:good')
        self.assertEqual(points['volume.mount_rw', 'mount:/good-ro'].metadata['mode'], 'ro')

    def test_rw_ro_rw_is_three_readings_and_a_removed_mount_is_closed_once(self):
        values = []
        for mode in ('rw', 'ro', 'rw'):
            volume = VolumeInfo(
                'fs:disk', '/data', ('/data',), 1, None, True, mount_modes=(('/data', mode),))
            rows = plan_volume_observations(None, VolumeCensus(True, None, (volume,), ()), ())
            values.append(next(item.value for item in rows if item.metric == 'volume.mount_rw'))
        self.assertEqual(values, [1.0, 0.0, 1.0])
        both = VolumeInfo(
            'fs:disk', '/data', ('/data', '/backup'), 1, None, True,
            mount_modes=(('/data', 'rw'), ('/backup', 'ro')))
        present = VolumeCensus(True, None, (both,), ())
        plan_volume_observations(None, present, ())
        known = KnownMount('mount:/backup', '/backup', 'fs:disk', 0.0, None)
        left = VolumeInfo(
            'fs:disk', '/data', ('/data',), 1, None, True, mount_modes=(('/data', 'rw'),))
        closed = plan_volume_observations(None, VolumeCensus(True, None, (left,), ()), (), (known,))
        missing = [item for item in closed if item.target_id == 'mount:/backup']
        self.assertEqual([(item.value, item.reason) for item in missing], [(None, 'missing')])
        again = plan_volume_observations(
            None, VolumeCensus(True, None, (left,), ()), (),
            (KnownMount('mount:/backup', '/backup', 'fs:disk', None, 'missing'),))
        self.assertNotIn('mount:/backup', [item.target_id for item in again])

    def test_one_mount_failure_does_not_drop_the_other_or_touch_network(self):
        mounts = (
            MountRecord('/good', 'ext4', '/dev/sda1', frozenset({'rw'}), 8, 1),
            MountRecord('/bad', 'ext4', '/dev/sdb1', frozenset({'ro'}), 8, 2),
            MountRecord('/remote', 'nfs', 'srv:/remote', frozenset({'_netdev'}), 0, 40),
        )
        calls = []

        def facts(mount):
            calls.append(mount.mount_point)
            if mount.mount_point == '/bad':
                raise PermissionError(errno.EACCES, 'denied')
            return FilesystemSample(checked_inodes=True, inodes_total=12, inodes_free=4, checked_ext4=True, ext4_errors=1)

        census = census_from_mounts(
            mounts, ('/good', '/bad', '/remote'), lambda _path: 'directory',
            lambda _path: (7, None), lambda *_args: None, facts)
        by_path = {item.display_path: item for item in census.volumes}
        self.assertEqual(calls, ['/good', '/bad'])
        self.assertEqual(by_path['/good'].inodes_free, 4)
        self.assertEqual(by_path['/good'].free_bytes, 7)
        self.assertEqual(by_path['/bad'].inode_reason, 'permission_denied')
        self.assertEqual(by_path['/bad'].free_bytes, 7)
        self.assertNotIn('/remote', by_path)
        self.assertIn('/remote', census.excluded)

    def test_windows_letters_of_one_volume_keep_their_own_read_only_flag(self):
        census = classify_drives([
            DriveRecord('C', 'fixed', 'guid-1', 10, None, False),
            DriveRecord('D', 'fixed', 'guid-1', 10, None, True),
        ], None)
        self.assertEqual(census.volumes[0].target_id, 'vol:guid-1')
        self.assertEqual(census.volumes[0].mount_modes, (('C:\\', 'rw'), ('D:\\', 'ro')))
        self.assertTrue(census.volumes[0].inode_checked)
        self.assertEqual(census.volumes[0].inode_reason, 'unsupported')


class FilesystemCheckTests(unittest.TestCase):
    def test_parent_after_unmount_is_a_different_volume_even_though_the_path_can_exist(self):
        parent = (_mount('/', 'fs:root', 'rw', 'ext4', 8, 1),)
        self.assertEqual(covering_mount(parent, '/data').volume_id, 'fs:root')
        hidden = assess_filesystem(
            {'path': '/data', 'volume': 'fs:data', 'require_rw': True}, parent, _sample(), None)
        self.assertEqual((hidden.status, hidden.reason_code), ('fail', 'volume_mismatch'))
        self.assertIn('volume=fs:root', hidden.detail)
        restored = (
            _mount('/', 'fs:root', 'rw', 'ext4', 8, 1),
            _mount('/data', 'fs:data', 'rw', 'ext4', 8, 2),
        )
        self.assertEqual(covering_mount(restored, '/data').volume_id, 'fs:data')
        back = assess_filesystem(
            {'path': '/data', 'volume': 'fs:data', 'require_rw': True}, restored, _sample(), None)
        self.assertEqual(back.status, 'ok')

    def test_two_mounts_of_one_volume_keep_their_own_rw_flag(self):
        mounts = (
            _mount('/data', 'fs:disk', 'rw'),
            _mount('/backup', 'fs:disk', 'ro'),
        )
        options = {'volume': 'fs:disk', 'require_rw': True, 'min_free_inodes': 1}
        writable = assess_filesystem({**options, 'path': '/data'}, mounts, _sample(free=5), None)
        readonly = assess_filesystem({**options, 'path': '/backup'}, mounts, _sample(free=5), None)
        self.assertEqual(writable.status, 'ok')
        self.assertEqual((readonly.status, readonly.reason_code), ('fail', 'read_only'))

    def test_inode_zero_unsupported_and_permission_are_distinct(self):
        mount = (_mount('/data', 'fs:disk', 'rw'),)
        options = {'path': '/data', 'min_free_inodes': 1}
        zero = assess_filesystem(options, mount, _sample(free=0, total=10), None)
        self.assertEqual((zero.status, zero.reason_code), ('warn', 'inodes_low'))
        none = assess_filesystem(options, mount, _sample(inode_reason='unsupported'), None)
        self.assertEqual((none.status, none.reason_code), ('unknown', 'inodes_unsupported'))
        self.assertNotEqual(none.reason_code, 'inodes_low')
        denied = assess_filesystem(options, mount, _sample(inode_reason='permission_denied'), None)
        self.assertEqual(denied.reason_code, 'permission_denied')
        allowed = assess_filesystem({'path': '/data', 'min_free_inodes': 0}, mount, _sample(free=0), None)
        self.assertEqual(allowed.status, 'ok')

    def test_ext4_baseline_does_not_repeat_and_resets_when_the_volume_changes(self):
        mount = (_mount('/data', 'fs:disk', 'rw'),)
        options = {'path': '/data', 'volume': 'fs:disk', 'ext4_errors': True}
        first = assess_filesystem(options, mount, _sample(errors=5, checked_ext4=True), None)
        self.assertEqual(first.status, 'ok')
        self.assertEqual(first.reason_code, 'ext4_baseline')
        self.assertIn('ext4_base=5|fs:disk', first.detail)
        stable = assess_filesystem(options, mount, _sample(errors=5, checked_ext4=True), (5, 'fs:disk'))
        self.assertEqual((stable.status, stable.reason_code), ('ok', 'ext4_stable'))
        grown = assess_filesystem(options, mount, _sample(errors=6, checked_ext4=True), (5, 'fs:disk'))
        self.assertEqual((grown.status, grown.reason_code), ('fail', 'ext4_errors_increased'))
        self.assertIn('ext4_base=6|fs:disk', grown.detail)
        quiet = assess_filesystem(options, mount, _sample(errors=6, checked_ext4=True), (6, 'fs:disk'))
        self.assertEqual((quiet.status, quiet.reason_code), ('ok', 'ext4_stable'))
        reset = assess_filesystem(
            {'path': '/data', 'volume': 'fs:new', 'ext4_errors': True},
            (_mount('/data', 'fs:new', 'rw'),),
            _sample(errors=9, checked_ext4=True), (6, 'fs:disk'))
        self.assertEqual((reset.status, reset.reason_code), ('ok', 'ext4_baseline'))
        self.assertIn('ext4_base=9|fs:new', reset.detail)
        decreased = assess_filesystem(options, mount, _sample(errors=1, checked_ext4=True), (6, 'fs:disk'))
        self.assertEqual(decreased.reason_code, 'ext4_baseline')
        unavailable = assess_filesystem(
            options, mount, _sample(checked_ext4=True, ext4_reason='unavailable'), (6, 'fs:disk'))
        self.assertEqual(unavailable.reason_code, 'ext4_unavailable')
        self.assertIn('ext4_base=6|fs:disk', unavailable.detail)
        other = assess_filesystem(
            options, (_mount('/data', 'fs:disk', 'rw', 'xfs'),), _sample(), (6, 'fs:disk'))
        self.assertEqual(other.reason_code, 'ext4_unsupported')

    def test_core_check_runs_without_metrics_and_without_writing(self):
        from watch_dog import checks
        from watch_dog import filesystem as filesystem_module
        from watch_dog.metrics.config import metrics_from_mapping

        metrics = metrics_from_mapping(
            {'storage': {'path': 'metrics.sqlite3'}, 'volumes': {'enabled': False}},
            Path('watch-dog-metrics.toml'))
        self.assertFalse(metrics.group('volumes').enabled)
        mounts = (_mount('/data', 'fs:disk', 'rw'),)
        sample = _sample(free=4, errors=2, checked_ext4=True)
        original_mounts = filesystem_module.read_live_mounts
        original_sample = filesystem_module.live_sample
        filesystem_module.read_live_mounts = lambda: mounts
        filesystem_module.live_sample = lambda _mount: sample
        try:
            result = checks.probe(
                'filesystem',
                {'path': '/data', 'volume': 'fs:disk', 'require_rw': True, 'min_free_inodes': 1},
                1)
        finally:
            filesystem_module.read_live_mounts = original_mounts
            filesystem_module.live_sample = original_sample
        self.assertEqual(result.status, 'ok')
        direct = probe_filesystem(
            {'path': '/data', 'volume': 'fs:disk', 'ext4_errors': True}, None,
            mounts=mounts, sample=sample)
        self.assertEqual(direct.reason_code, 'ext4_baseline')

    def test_config_requires_an_explicit_condition_and_an_absolute_path(self):
        from watch_dog.config import ConfigError, load_config

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)

        def load(body):
            path = root / 'watch.toml'
            path.write_text(
                'project_id="demo"\njournal_path="history.db"\n' + body, encoding='utf-8')
            return load_config(path, require_runtime=False)

        with self.assertRaises(ConfigError):
            load('[[checks]]\nid="fs"\nkind="filesystem"\npath="/data"\n')
        with self.assertRaises(ConfigError):
            load('[[checks]]\nid="fs"\nkind="filesystem"\npath="data"\nmin_free_inodes=1\n')
        loaded = load(
            '[[checks]]\nid="fs"\nkind="filesystem"\npath="/data"\nvolume="fs:disk"\n'
            'require_rw=true\nmin_free_inodes=0\next4_errors=true\n')
        options = loaded.checks[0].options
        self.assertEqual(options['path'], '/data')
        self.assertEqual(options['min_free_inodes'], 0)
        self.assertTrue(options['require_rw'])

    def test_previous_journal_detail_is_the_next_baseline(self):
        from watch_dog.config import load_config
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult
        from watch_dog.runner import _with_baseline

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        path = root / 'watch.toml'
        path.write_text(
            'project_id="demo"\njournal_path="history.db"\n'
            '[[checks]]\nid="fs"\nkind="filesystem"\npath="/data"\next4_errors=true\n',
            encoding='utf-8')
        config = load_config(path)
        journal = Journal(config)
        self.addCleanup(journal.close)
        spec = config.checks[0]
        journal.record(spec, ProbeResult('ok', 'ext4_baseline', 'ext4_base=5|fs:disk'), BASE, 1)
        prepared = _with_baseline(journal, spec)
        self.assertEqual(prepared.definition_id, spec.definition_id)
        self.assertIn('ext4_base=5|fs:disk', prepared.options['_baseline'])
        mount = (_mount('/data', 'fs:disk', 'rw'),)
        followed = assess_filesystem(
            {key: value for key, value in prepared.options.items() if key != '_baseline'},
            mount, _sample(errors=5, checked_ext4=True), (5, 'fs:disk'))
        self.assertEqual(followed.reason_code, 'ext4_stable')


class FilesystemMemoryTests(unittest.TestCase):
    def test_enumeration_failure_gaps_known_inode_rows_without_a_zero(self):
        known = KnownVolume(
            'fs:disk', '/data', ('/data',), 1.0, None,
            ('volume.free', 'volume.available', 'volume.inodes_free', 'volume.ext4_errors'))
        rows = plan_volume_observations(None, VolumeCensus(False, 'enumeration_failed', ()), (known,))
        by_metric = {item.metric: item for item in rows}
        self.assertIsNone(by_metric['volume.inodes_free'].value)
        self.assertEqual(by_metric['volume.inodes_free'].reason, 'enumeration_failed')
        self.assertIsNone(by_metric['volume.ext4_errors'].value)
        self.assertIsNone(by_metric['volume.free'].value)


if __name__ == '__main__':
    unittest.main()
