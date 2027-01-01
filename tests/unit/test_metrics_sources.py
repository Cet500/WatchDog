import unittest

from watch_dog.metrics.config import MetricsConfigError
from watch_dog.metrics.sources import (
    HostReading, KnownVolume, VolumeCensus, VolumeInfo, host_observations, plan_volume_observations,
    require_psutil,
)
from watch_dog.metrics.volumes_linux import (
    MountRecord, census_from_mounts, classify_mounts, is_local, is_volume_mount, parse_mountinfo,
    visible_mounts,
)
from watch_dog.metrics.volumes_windows import DriveRecord, census_from_drives, classify_drives


class HostSourceTests(unittest.TestCase):
    def test_second_cpu_sample_and_memory_identity(self):
        priming = host_observations(HostReading(cpu_percent=0, cpu_ready=False, memory_total=1000, memory_available=400, swap_total=0, swap_used=0))
        self.assertNotIn('cpu.utilization', [item.metric for item in priming])
        ready = host_observations(HostReading(cpu_percent=12.5, cpu_ready=True, memory_total=1000, memory_available=400, swap_total=0, swap_used=0))
        by_metric = {item.metric: item for item in ready}
        self.assertEqual(by_metric['cpu.utilization'].value, 12.5)
        self.assertEqual(by_metric['memory.available'].value, 400)
        self.assertEqual(by_metric['memory.used'].value, 600)
        self.assertEqual(by_metric['swap.used'].value, 0)
        self.assertIsNone(by_metric['swap.used'].reason)

    def test_invalid_numbers_are_rejected_and_real_zero_is_kept(self):
        rejected = host_observations(HostReading(
            cpu_percent=120, cpu_ready=True, memory_total=10, memory_available=12, swap_total=None, swap_used=1))
        self.assertTrue(all(item.value is None and item.reason == 'invalid_reading' for item in rejected))
        zero = host_observations(HostReading(memory_total=0, memory_available=0, swap_total=0, swap_used=0))
        self.assertEqual({item.metric: item.value for item in zero}, {
            'memory.available': 0, 'memory.used': 0, 'swap.used': 0})

    def test_psutil_adapter_waits_for_the_second_cpu_reading(self):
        import sys
        from watch_dog.metrics.sources import PsutilHost

        class FakeTimes:
            def __init__(self, user, idle):
                self.user = user
                self.idle = idle

            def _asdict(self):
                return {
                    'user': self.user, 'nice': 0, 'system': 0, 'idle': self.idle,
                    'iowait': 0, 'irq': 0, 'softirq': 0, 'steal': 0,
                    'guest': 0, 'guest_nice': 0,
                }

        class FakePsutil:
            def __init__(self):
                self.calls = 0

            def cpu_times(self):
                self.calls += 1
                if self.calls == 1:
                    return FakeTimes(0, 100)
                return FakeTimes(15, 185)

            def virtual_memory(self):
                return type('M', (), {'total': 50, 'available': 20})()

            def swap_memory(self):
                return type('S', (), {'total': 0, 'used': 0})()

        fake = FakePsutil()
        original = sys.modules.get('psutil')
        sys.modules['psutil'] = fake
        try:
            host = PsutilHost()
            first = host_observations(host.read())
            second = host_observations(host.read())
        finally:
            if original is None:
                sys.modules.pop('psutil', None)
            else:
                sys.modules['psutil'] = original
        self.assertNotIn('cpu.utilization', [item.metric for item in first])
        self.assertEqual({item.metric: item.value for item in second}['cpu.utilization'], 15)


class VolumeSourceTests(unittest.TestCase):
    def test_linux_mounts_merge_root_and_exclude_network_even_when_named(self):
        text = '\n'.join([
            '1 0 8:1 / / rw - ext4 /dev/sda1 rw',
            '2 1 8:1 / /home rw - ext4 /dev/sda1 rw',
            '3 1 0:40 / /mnt/nfs rw,_netdev - nfs 10.0.0.5:/export rw',
            '4 1 0:41 / /mnt/My\\040Disk rw - ext4 /dev/sdb1 rw',
            '5 1 0:42 / /run rw - tmpfs tmpfs rw',
            '6 1 0:43 / /overlay rw - overlay overlay rw',
            '7 0 0:44 / / rw - overlay overlay rw',
        ])
        mounts = parse_mountinfo(text)
        self.assertEqual(mounts[3].mount_point, '/mnt/My Disk')
        census = classify_mounts(mounts, ('/', '/mnt/nfs', '/mnt/My Disk', '/missing'))
        merged = next(item for item in census.volumes if '/home' in item.mount_points)
        self.assertEqual(merged.display_path, '/')
        self.assertTrue(merged.target_id.startswith('dev:'))
        self.assertFalse(merged.stable)
        displays = {item.display_path for item in census.volumes}
        self.assertNotIn('/mnt/nfs', displays)
        self.assertIn('/mnt/nfs', census.excluded)
        self.assertIn('/mnt/My Disk', displays)
        self.assertNotIn('/run', displays)
        self.assertNotIn('/overlay', displays)
        disk = next(item for item in census.volumes if item.display_path == '/mnt/My Disk')
        self.assertTrue(disk.target_id.startswith('dev:'))
        self.assertFalse(disk.stable)
        named = classify_mounts([
            MountRecord('/mnt/nfs', 'ext4', '/dev/sdc1', frozenset(), 8, 3, 'abc', 10, None),
        ], None)
        self.assertEqual(named.volumes[0].target_id, 'fs:abc')
        self.assertTrue(named.volumes[0].stable)
        self.assertTrue(is_local(MountRecord('/', 'overlay', 'overlay', frozenset(), 0, 1)))
        self.assertFalse(is_local(MountRecord('/data', 'nfs', 'srv:/data', frozenset(), 0, 2)))
        self.assertFalse(is_volume_mount(MountRecord('/etc/hosts', 'ext4', '/dev/sda1', frozenset(), 8, 1), False))
        self.assertTrue(is_volume_mount(MountRecord('/', 'ext4', '/dev/sda1', frozenset(), 8, 1), True))

    def test_windows_letters_guid_and_remote_exclusion(self):
        first = classify_drives([
            DriveRecord('C', 'fixed', 'guid-1', 100, None),
            DriveRecord('Z', 'remote', None, 1, None),
        ], ('C:\\', 'Z:\\'))
        self.assertEqual([item.target_id for item in first.volumes], ['vol:guid-1'])
        self.assertEqual(first.excluded, ('Z:\\',))
        self.assertTrue(first.volumes[0].stable)
        moved = classify_drives([DriveRecord('D', 'fixed', 'guid-1', 80, None)], None)
        self.assertEqual(moved.volumes[0].target_id, 'vol:guid-1')
        self.assertEqual(moved.volumes[0].display_path, 'D:\\')
        replaced = classify_drives([DriveRecord('C', 'fixed', 'guid-2', 5, None)], None)
        self.assertEqual(replaced.volumes[0].target_id, 'vol:guid-2')
        fallback = classify_drives([DriveRecord('E', 'removable', None, 0, None)], None)
        self.assertEqual(fallback.volumes[0].target_id, 'letter:E')
        self.assertFalse(fallback.volumes[0].stable)
        self.assertEqual(fallback.volumes[0].free_bytes, 0)

    def test_availability_missing_and_enumeration_failure(self):
        present = VolumeInfo('vol:1', 'C:\\', ('C:\\',), 50, None, True)
        broken = VolumeInfo('vol:2', 'D:\\', ('D:\\',), None, 'OSError', True)
        census = VolumeCensus(True, None, (present, broken), ())
        points = {(item.metric, item.target_id): item for item in plan_volume_observations(('C:\\', 'D:\\', 'E:\\'), census, ())}
        self.assertEqual(points['volume.free', 'vol:1'].value, 50)
        self.assertEqual(points['volume.available', 'vol:1'].value, 1)
        self.assertIsNone(points['volume.free', 'vol:2'].value)
        self.assertIsNone(points['volume.available', 'vol:2'].value)
        self.assertEqual(points['volume.available', 'path:E:\\'].value, 0)
        self.assertEqual(points['volume.free', 'path:E:\\'].reason, 'missing')
        gone = plan_volume_observations(None, VolumeCensus(True, None, (), ()), (('vol:1', 'C:\\'),))
        self.assertEqual({(item.metric, item.value, item.reason) for item in gone}, {
            ('volume.available', 0.0, 'missing'), ('volume.free', None, 'missing')})
        failed = plan_volume_observations(None, VolumeCensus(False, 'enumeration_failed', ()), (('vol:1', 'C:\\'),))
        self.assertTrue(all(item.value is None and item.reason == 'enumeration_failed' for item in failed))
        removed = plan_volume_observations(('C:\\',), VolumeCensus(True, None, (present,), ()), (('vol:9', 'D:\\'),))
        self.assertNotIn('vol:9', [item.target_id for item in removed])

    def test_selected_path_keeps_its_volume_id_when_the_mount_changes(self):
        known = KnownVolume('fs:a', '/short', ('/selected', '/short'), 1.0, None)
        gone = plan_volume_observations(('/selected',), VolumeCensus(True, None, (), ()), (known,))
        self.assertEqual({item.target_id for item in gone}, {'fs:a'})
        self.assertEqual({item.reason for item in gone}, {'missing'})
        self.assertNotIn('path:/selected', {item.target_id for item in gone})
        ended = KnownVolume('fs:a', '/short', ('/selected', '/short'), 0.0, 'missing')
        self.assertEqual(plan_volume_observations(('/selected',), VolumeCensus(True, None, (), ()), (ended,)), ())
        self.assertEqual(plan_volume_observations(None, VolumeCensus(True, None, (), ()), (ended,)), ())
        moved = VolumeCensus(True, None, (VolumeInfo('fs:a', '/other', ('/other',), 4, None, True),), ())
        moved_ids = {item.target_id for item in plan_volume_observations(('/selected',), moved, (known,))}
        self.assertEqual(moved_ids, {'fs:a'})
        replaced = VolumeCensus(True, None, (VolumeInfo('fs:b', '/selected', ('/selected',), 7, None, True),), ())
        rows = plan_volume_observations(('/selected',), replaced, (known,))
        closed = next(item for item in rows if item.target_id == 'fs:a' and item.metric == 'volume.available')
        opened = next(item for item in rows if item.target_id == 'fs:b' and item.metric == 'volume.available')
        self.assertEqual((closed.value, closed.reason), (0.0, 'missing'))
        self.assertEqual(opened.value, 1.0)
        self.assertNotIn('path:/selected', {item.target_id for item in rows})

    def test_linux_probe_skips_network_and_unselected_and_keeps_an_unreadable_mount(self):
        mounts = (
            MountRecord('/', 'ext4', '/dev/sda1', frozenset(), 8, 1),
            MountRecord('/hidden', 'ext4', '/dev/sdb1', frozenset(), 8, 2),
            MountRecord('/remote', 'nfs', '10.0.0.5:/export', frozenset({'_netdev'}), 0, 40),
            MountRecord('/unselected', 'ext4', '/dev/sdc1', frozenset(), 8, 3),
            MountRecord('/etc/hosts', 'ext4', '/dev/sda1', frozenset(), 8, 1),
        )
        calls = []

        def path_kind(path):
            calls.append(path)
            if path == '/hidden':
                return 'unreadable'
            if path == '/etc/hosts':
                return 'other'
            return 'directory'

        def free_bytes(path):
            calls.append(('free', path))
            return 10, None

        census = census_from_mounts(
            mounts, ('/', '/hidden', '/remote'), path_kind, free_bytes, lambda _major, _minor: None)
        self.assertNotIn('/remote', calls)
        self.assertNotIn('/unselected', calls)
        self.assertIn('/', calls)
        self.assertIn('/hidden', calls)
        self.assertNotIn(('free', '/hidden'), calls)
        self.assertNotIn(('free', '/remote'), calls)
        hidden = next(item for item in census.volumes if '/hidden' in item.mount_points)
        self.assertEqual(hidden.reason, 'unreadable')
        self.assertIsNone(hidden.free_bytes)
        self.assertIn('/remote', census.excluded)
        known = KnownVolume(hidden.target_id, '/hidden', ('/hidden',), 1.0, None)
        observed = plan_volume_observations(('/hidden',), census, (known,))
        hidden_rows = [item for item in observed if item.target_id == hidden.target_id]
        self.assertTrue(hidden_rows)
        self.assertTrue(all(item.value is None and item.reason == 'unreadable' for item in hidden_rows))

    def test_network_mount_covering_a_local_path_is_not_read_as_that_disk(self):
        covered = MountRecord(
            '/data', 'ext4', '/dev/sda1', frozenset(), 8, 1, 'local-disk', None, None, 10, 1)
        network = MountRecord(
            '/data', 'nfs', 'srv:/data', frozenset(), 0, 50, None, None, None, 11, 10)
        calls = []

        def path_kind(path):
            calls.append(path)
            return 'directory'

        def free_bytes(path):
            calls.append(('free', path))
            return 99, None

        census = census_from_mounts((covered, network), ('/data',), path_kind, free_bytes, lambda major, _minor: 'local-disk' if major == 8 else None)
        self.assertEqual(calls, [])
        self.assertEqual(census.volumes, ())
        self.assertIn('/data', census.excluded)
        other = MountRecord('/backup', 'ext4', '/dev/sda1', frozenset(), 8, 1, 'local-disk', None, None, 12, 1)
        kept = census_from_mounts(
            (covered, network, other), ('/backup',), path_kind, free_bytes,
            lambda major, _minor: 'local-disk' if major == 8 else None)
        self.assertEqual(calls, ['/backup', ('free', '/backup')])
        self.assertEqual(kept.volumes[0].target_id, 'fs:local-disk')
        self.assertEqual(kept.volumes[0].mount_points, ('/backup',))
        self.assertNotIn('/data', kept.volumes[0].mount_points)

    def test_descendant_under_a_covered_mount_is_not_read(self):
        parent = MountRecord('/data', 'ext4', '/dev/sda2', frozenset(), 8, 2, None, None, None, 2, 1)
        cover = MountRecord('/data', 'nfs', 'srv:/data', frozenset(), 0, 40, None, None, None, 3, 2)
        nested = MountRecord('/data/archive', 'ext4', '/dev/sda3', frozenset(), 8, 3, None, None, None, 4, 2)
        on_visible = MountRecord('/data/real', 'ext4', '/dev/sda5', frozenset(), 8, 5, 'visible-disk', None, None, 5, 3)
        calls = []

        def path_kind(path):
            calls.append(path)
            return 'directory'

        def free_bytes(path):
            calls.append(('free', path))
            return 4, None

        hidden = census_from_mounts(
            (parent, cover, nested), ('/data/archive',), path_kind, free_bytes,
            lambda major, minor: f'{major}:{minor}')
        self.assertEqual(calls, [])
        self.assertEqual(hidden.volumes, ())
        self.assertIn('/data/archive', hidden.excluded)
        shown = census_from_mounts(
            (parent, cover, nested, on_visible), ('/data/real',), path_kind, free_bytes,
            lambda _major, minor: 'visible-disk' if minor == 5 else None)
        self.assertEqual(calls, ['/data/real', ('free', '/data/real')])
        self.assertEqual([item.target_id for item in shown.volumes], ['fs:visible-disk'])
        self.assertEqual(shown.volumes[0].mount_points, ('/data/real',))

    def test_root_that_parents_itself_keeps_both_branches(self):
        root = MountRecord('/', 'ext4', '/dev/sda1', frozenset(), 8, 1, None, None, None, 1, 1)
        parent = MountRecord('/data', 'ext4', '/dev/sda2', frozenset(), 8, 2, None, None, None, 2, 1)
        cover = MountRecord('/data', 'nfs', 'srv:/data', frozenset(), 0, 40, None, None, None, 3, 2)
        nested = MountRecord('/data/archive', 'ext4', '/dev/sda3', frozenset(), 8, 3, None, None, None, 4, 2)
        on_visible = MountRecord('/data/real', 'ext4', '/dev/sda5', frozenset(), 8, 5, 'visible-disk', None, None, 5, 3)
        mounts = (root, parent, cover, nested, on_visible)
        visible = {mount.mount_id for mount in visible_mounts(mounts)}
        self.assertIn(1, visible)
        self.assertIn(5, visible)
        self.assertNotIn(2, visible)
        self.assertNotIn(4, visible)
        calls = []

        def path_kind(path):
            calls.append(path)
            return 'directory'

        def free_bytes(path):
            calls.append(('free', path))
            return 7, None

        def uuid_for(_major, minor):
            return {1: 'root-disk', 5: 'visible-disk'}.get(minor)

        census = census_from_mounts(mounts, None, path_kind, free_bytes, uuid_for)
        self.assertEqual(calls, ['/', ('free', '/'), '/data/real', ('free', '/data/real')])
        self.assertEqual(
            {item.target_id: item.mount_points for item in census.volumes},
            {'fs:root-disk': ('/',), 'fs:visible-disk': ('/data/real',)})
        calls.clear()
        hidden = census_from_mounts(mounts, ('/data/archive',), path_kind, free_bytes, uuid_for)
        self.assertEqual(calls, [])
        self.assertEqual(hidden.volumes, ())
        self.assertIn('/data/archive', hidden.excluded)

    def test_enumeration_failure_does_not_reopen_a_confirmed_removal(self):
        missing = KnownVolume('fs:a', '/data', ('/data',), 0.0, 'missing')
        present = KnownVolume('fs:b', '/', ('/',), 1.0, None)
        failed = plan_volume_observations(None, VolumeCensus(False, 'enumeration_failed', ()), (missing, present))
        self.assertNotIn('fs:a', {item.target_id for item in failed})
        self.assertTrue(all(item.value is None and item.reason == 'enumeration_failed' for item in failed))
        self.assertEqual(plan_volume_observations(None, VolumeCensus(True, None, (), ()), (missing,)), ())
        returned = VolumeCensus(True, None, (VolumeInfo('fs:a', '/data', ('/data',), 5, None, True),), ())
        back = plan_volume_observations(None, returned, (missing,))
        available = next(item for item in back if item.metric == 'volume.available')
        self.assertEqual(available.value, 1.0)
        self.assertIsNone(available.reason)

    def test_windows_free_space_is_read_only_for_the_selected_volume(self):
        calls = []

        def free_bytes(path):
            calls.append(path)
            return 5, None

        drives = (
            DriveRecord('C', 'fixed', 'guid-1'),
            DriveRecord('E', 'fixed', 'guid-1'),
            DriveRecord('D', 'fixed', 'guid-2'),
            DriveRecord('Z', 'remote', None),
        )
        census = census_from_drives(drives, ('C:\\', 'Z:\\'), free_bytes)
        self.assertEqual(calls, ['C:\\', 'E:\\'])
        self.assertEqual([item.target_id for item in census.volumes], ['vol:guid-1'])
        self.assertEqual(census.volumes[0].mount_points, ('C:\\', 'E:\\'))
        self.assertIn('Z:\\', census.excluded)

    def test_missing_psutil_is_rejected_before_sampling_unless_only_volumes_are_enabled(self):
        from watch_dog.metrics.config import load_metrics_config
        root = self._config_root()
        host = root / 'watch-dog-metrics.toml'
        host.write_text('[cpu]\ninterval_seconds = 5\n', encoding='utf-8')
        loaded = load_metrics_config(host)
        with self.assertRaises(MetricsConfigError) as caught:
            require_psutil(loaded, importer=self._missing_import)
        self.assertIn('uv sync --locked --extra metrics', str(caught.exception))
        off = ''.join(
            f'[{name}]\nenabled = false\n'
            for name in (
                'cpu', 'memory', 'swap', 'disk', 'swap_activity', 'network', 'cores', 'temperature'))
        volumes = root / 'volumes.toml'
        volumes.write_text(off + '[smart]\nenabled = false\n', encoding='utf-8')
        require_psutil(load_metrics_config(volumes), importer=self._missing_import)
        smart = root / 'smart.toml'
        smart.write_text(off + '[volumes]\nenabled = false\n', encoding='utf-8')
        require_psutil(load_metrics_config(smart), importer=self._missing_import)

    def _config_root(self):
        import tempfile
        from pathlib import Path
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    @staticmethod
    def _missing_import(_name):
        raise ImportError('psutil')


if __name__ == '__main__':
    unittest.main()
