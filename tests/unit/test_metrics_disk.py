import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from watch_dog.metrics.config import load_metrics_config
from watch_dog.metrics.extended import ExtendedSources, _disk_devices, read_disk_identity
from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats
from watch_dog.metrics.reader import read_history
from watch_dog.metrics.retention import aggregate
from watch_dog.metrics.storage import MetricsStore


def _disk(read_bytes, write_bytes, read_time, write_time, read_count, write_count, **extra):
    values = {
        'read_bytes': read_bytes, 'write_bytes': write_bytes,
        'read_time': read_time, 'write_time': write_time,
        'read_count': read_count, 'write_count': write_count,
    }
    values.update(extra)
    return values


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _window(value):
    return (value, value, value, 1)


def _diskstats(name, reads=0, read_sectors=0, read_ms=0, writes=0, write_sectors=0, write_ms=0,
               inflight=0, io_ms=0, weighted_ms=0, discard=None, flush=None):
    fields = [
        8, 0, name, reads, 0, read_sectors, read_ms, writes, 0, write_sectors, write_ms,
        inflight, io_ms, weighted_ms,
    ]
    if discard is not None or flush is not None:
        count, spent = discard if discard is not None else (0, 0)
        fields.extend((count, 0, 0, spent))
    if flush is not None:
        fields.extend(flush)
    return ' '.join(str(item) for item in fields)


class DiskWorkTests(unittest.TestCase):
    def test_write_iops_and_latency_use_the_actual_gap(self):
        book = RateBook()
        self.assertEqual(disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 1_000), ())
        points = disk_observations(book, [('sda', _disk(0, 4096, 0, 2_000, 0, 8))], 1_004)
        values = _by_metric(points)
        self.assertEqual(values['disk.write_operations_per_second'], 2)
        self.assertEqual(values['disk.write_latency_seconds'], 0.25)
        self.assertEqual(values['disk.write_completions'], 8)
        self.assertEqual(values['disk.write_time_seconds'], 2)
        self.assertEqual(values['disk.write_time_completions'], 8)
        self.assertEqual(values['disk.coverage_seconds'], 4)
        self.assertNotEqual(values['disk.write_operations_per_second'], 8 / 5)

    def test_operation_weighted_latency_survives_two_rollup_stages(self):
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 0)
        slow = _by_metric(disk_observations(book, [('sda', _disk(0, 0, 1_000, 0, 1, 0))], 4))
        fast = _by_metric(disk_observations(book, [('sda', _disk(0, 0, 1_999, 0, 1_000, 0))], 8))
        self.assertEqual(slow['disk.read_latency_seconds'], 1)
        self.assertAlmostEqual(fast['disk.read_latency_seconds'], 0.001)
        parent_time = aggregate([
            _window(slow['disk.read_time_seconds']), _window(fast['disk.read_time_seconds'])])
        parent_count = aggregate([
            _window(slow['disk.read_time_completions']), _window(fast['disk.read_time_completions'])])
        grand_time = aggregate([parent_time, _window(0)])
        grand_count = aggregate([parent_count, _window(0)])
        weighted_ms = 1_000 * grand_time[2] / grand_count[2]
        self.assertAlmostEqual(weighted_ms, 1.999, places=6)
        latency = aggregate([
            _window(slow['disk.read_latency_seconds']), _window(fast['disk.read_latency_seconds'])])
        sample_average = latency[2] / latency[3]
        self.assertAlmostEqual(sample_average, 0.5005, places=6)
        self.assertGreater(abs(sample_average - grand_time[2] / grand_count[2]), 0.1)
        self.assertEqual(latency[1], 1)
        self.assertEqual(aggregate([latency, _window(0.25)])[1], 1)
        self.assertFalse(any(name.startswith('disk.') and 'percentile' in name for name in slow))

    def test_idle_poll_is_zero_work_and_undefined_latency(self):
        book = RateBook()
        quiet = _disk(10, 4, 20, 30, 2, 1)
        disk_observations(book, [('sda', quiet)], 10)
        points = disk_observations(book, [('sda', quiet)], 14)
        values = _by_metric(points)
        names = {point.metric for point in points}
        self.assertEqual(values['disk.read_completions'], 0)
        self.assertEqual(values['disk.write_completions'], 0)
        self.assertEqual(values['disk.read_operations_per_second'], 0)
        self.assertEqual(values['disk.write_operations_per_second'], 0)
        self.assertEqual(values['disk.read_time_seconds'], 0)
        self.assertEqual(values['disk.read_time_completions'], 0)
        self.assertEqual(values['disk.coverage_seconds'], 4)
        self.assertNotIn('disk.read_latency_seconds', names)
        self.assertNotIn('disk.write_latency_seconds', names)

    def test_incomplete_service_pairs_are_not_mixed_after_rollup(self):
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 0)
        stuck = _by_metric(disk_observations(book, [('sda', _disk(0, 0, 0, 0, 2, 0))], 4))
        measured = _by_metric(disk_observations(book, [('sda', _disk(0, 0, 4_000, 0, 6, 0))], 8))
        self.assertEqual(stuck['disk.read_completions'], 2)
        self.assertNotIn('disk.read_time_seconds', stuck)
        self.assertNotIn('disk.read_time_completions', stuck)
        self.assertNotIn('disk.read_latency_seconds', stuck)
        completions = aggregate([_window(stuck['disk.read_completions']), _window(measured['disk.read_completions'])])
        timed = aggregate([_window(measured['disk.read_time_completions'])])
        spent = aggregate([_window(measured['disk.read_time_seconds'])])
        self.assertEqual(completions[2], 6)
        self.assertEqual(spent[2] / timed[2], 1)
        self.assertNotEqual(spent[2] / completions[2], 1)

    def test_a_comparable_pair_resumes_after_reset_identity_and_absence(self):
        book = RateBook()
        self.assertEqual(disk_observations(book, [('sda', _disk(10, 0, 0, 0, 1, 0), 'wwid-a')], 10), ())
        self.assertEqual(disk_observations(book, [('sda', _disk(50, 0, 0, 0, 2, 0), 'wwid-a')], 10), ())
        resumed = _by_metric(disk_observations(book, [('sda', _disk(90, 0, 0, 0, 2, 0), 'wwid-a')], 14))
        self.assertEqual(resumed['disk.read_bytes_per_second'], 10)
        self.assertEqual(disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0), 'wwid-a')], 18), ())
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0), 'wwid-a')], 22)
        after_reset = _by_metric(disk_observations(
            book, [('sda', _disk(40, 0, 0, 0, 1, 0), 'wwid-a')], 26))
        self.assertEqual(after_reset['disk.read_bytes_per_second'], 10)

        replaced = disk_observations(book, [('sda', _disk(400, 0, 0, 0, 9, 0), 'wwid-b')], 30)
        self.assertNotIn('disk.read_bytes_per_second', _by_metric(replaced))
        disk_observations(book, [('sda', _disk(400, 0, 0, 0, 9, 0), 'wwid-b')], 34)
        continued = _by_metric(disk_observations(book, [('sda', _disk(440, 0, 0, 0, 9, 0), 'wwid-b')], 38))
        self.assertEqual(continued['disk.read_bytes_per_second'], 10)
        for point in disk_observations(book, [('sda', _disk(480, 0, 0, 0, 9, 0), 'wwid-b')], 42):
            self.assertNotIn('wwid-b', point.target_id)
            self.assertNotIn('wwid-b', point.display_path)
            self.assertNotIn('wwid-b', str(point.metadata))

        lost = disk_observations(book, [('sda', _disk(900, 0, 0, 0, 20, 0), None)], 46)
        self.assertNotIn('disk.read_bytes_per_second', _by_metric(lost))

        learned = RateBook()
        disk_observations(learned, [('sda', _disk(10, 0, 0, 0, 1, 0))], 0)
        gained = _by_metric(disk_observations(learned, [('sda', _disk(30, 0, 0, 0, 1, 0), 'wwid-a')], 5))
        self.assertEqual(gained['disk.read_bytes_per_second'], 4)

        restarted = RateBook()
        self.assertEqual(disk_observations(restarted, [('sda', _disk(440, 0, 0, 0, 9, 0), 'wwid-b')], 0), ())

        neighbour = RateBook()
        disk_observations(neighbour, [
            ('sda', _disk(10, 0, 0, 0, 1, 0), 'same'),
            ('sdb', _disk(10, 0, 0, 0, 1, 0), 'same'),
        ], 0)
        stayed = disk_observations(neighbour, [('sdb', _disk(30, 0, 0, 0, 1, 0), 'same')], 4)
        self.assertEqual({point.target_id for point in stayed}, {'disk:sdb'})
        returned = disk_observations(neighbour, [
            ('sda', _disk(1_000, 0, 0, 0, 50, 0), 'other'),
            ('sdb', _disk(30, 0, 0, 0, 1, 0), 'same'),
        ], 8)
        self.assertNotIn('disk:sda', {point.target_id for point in returned if point.metric.endswith('per_second')})
        later = _by_metric(disk_observations(neighbour, [
            ('sda', _disk(1_040, 0, 0, 0, 50, 0), 'other'),
            ('sdb', _disk(50, 0, 0, 0, 1, 0), 'same'),
        ], 12))
        self.assertEqual(later['disk.read_bytes_per_second'], 10)
        sdb = _by_metric(disk_observations(neighbour, [
            ('sda', _disk(1_040, 0, 0, 0, 50, 0), 'other'),
            ('sdb', _disk(70, 0, 0, 0, 1, 0), 'same'),
        ], 16), 'disk:sdb')
        self.assertEqual(sdb['disk.read_bytes_per_second'], 5)
        self.assertEqual(later['disk.read_bytes_per_second'], 10)

    def test_partitions_are_not_added_to_the_parent(self):
        book = RateBook()
        disk_observations(book, [
            ('sda', _disk(0, 0, 0, 0, 0, 0)),
            ('sda1', _disk(0, 0, 0, 0, 0, 0)),
        ], 0)
        points = disk_observations(book, [
            ('sda', _disk(800, 0, 1_000, 0, 8, 0)),
            ('sda1', _disk(100, 0, 100, 0, 1, 0)),
        ], 4)
        self.assertEqual({point.target_id for point in points}, {'disk:sda', 'disk:sda1'})
        self.assertEqual(_by_metric(points)['disk.read_completions'], 8)
        self.assertEqual(_by_metric(points, 'disk:sda1')['disk.read_completions'], 1)

    def test_inflight_is_a_sample_and_queue_can_exceed_one_busy_tick(self):
        book = RateBook()
        first = disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0, in_flight=5, io_time=0, weighted_time=0))], 0)
        self.assertEqual([(point.metric, point.value) for point in first], [('disk.in_flight', 5)])
        second = _by_metric(disk_observations(
            book, [('sda', _disk(0, 0, 0, 0, 0, 0, in_flight=1, io_time=3_000, weighted_time=500))], 2))
        self.assertEqual(second['disk.in_flight'], 1)
        self.assertEqual(second['disk.utilization'], 1.5)
        self.assertEqual(second['disk.io_time_seconds'], 3)
        self.assertEqual(second['disk.io_coverage_seconds'], 2)
        self.assertEqual(second['disk.average_queue'], 0.25)
        self.assertEqual(second['disk.weighted_time_seconds'], 0.5)
        self.assertEqual(second['disk.queue_coverage_seconds'], 2)
        self.assertNotIn('disk.discard_completions', second)
        self.assertNotIn('disk.flush_completions', second)

    def test_optional_reset_does_not_invent_zero_or_drop_bytes(self):
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0, weighted_time=100, flush_count=1, flush_time=10))], 0)
        broken = _by_metric(disk_observations(
            book, [('sda', _disk(80, 0, 0, 0, 1, 0, weighted_time=40, flush_count=1, flush_time=10))], 4))
        self.assertEqual(broken['disk.read_bytes_per_second'], 20)
        self.assertNotIn('disk.average_queue', broken)
        self.assertNotIn('disk.weighted_time_seconds', broken)
        restored = _by_metric(disk_observations(
            book, [('sda', _disk(80, 0, 0, 0, 1, 0, weighted_time=90, flush_count=4, flush_time=310))], 8))
        self.assertAlmostEqual(restored['disk.average_queue'], 0.0125)
        self.assertEqual(restored['disk.flush_completions'], 3)
        self.assertEqual(restored['disk.flush_time_seconds'], 0.3)
        self.assertEqual(restored['disk.flush_time_completions'], 3)

    def test_iops_average_is_not_the_coverage_weighted_rate(self):
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 0)
        busy = _by_metric(disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 8))], 4))
        idle = _by_metric(disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 8))], 5))
        self.assertEqual(busy['disk.write_operations_per_second'], 2)
        self.assertEqual(idle['disk.write_operations_per_second'], 0)
        completions = aggregate([
            _window(busy['disk.write_completions']), _window(idle['disk.write_completions'])])
        coverage = aggregate([
            _window(busy['disk.coverage_seconds']), _window(idle['disk.coverage_seconds'])])
        rates = aggregate([
            _window(busy['disk.write_operations_per_second']),
            _window(idle['disk.write_operations_per_second']),
        ])
        self.assertAlmostEqual(completions[2] / coverage[2], 1.6)
        self.assertEqual(rates[2] / rates[3], 1)

    def test_reader_keeps_v1_average_for_one_latency_sample(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        path = root / 'watch-dog-metrics.toml'
        path.write_text('[storage]\npath = "metrics.sqlite3"\n[disk]\ninterval_seconds = 5\n', encoding='utf-8')
        store = MetricsStore(load_metrics_config(path))
        self.addCleanup(store.close)
        book = RateBook()
        disk_observations(book, [('sda', _disk(0, 0, 0, 0, 0, 0))], 1_000)
        points = disk_observations(book, [('sda', _disk(0, 4096, 0, 2_000, 0, 8))], 1_004)
        store.commit_poll('disk', 1_005, 5, 1_004, points)
        history = read_history(store.config.storage.path, 'disk.write_latency_seconds', 'disk:sda')
        self.assertEqual(history[0]['average'], 0.25)
        self.assertEqual(history[0]['max'], 0.25)
        self.assertEqual(history[0]['count'], 1)
        completions = read_history(store.config.storage.path, 'disk.write_completions', 'disk:sda')
        self.assertEqual(completions[0]['sum'], 8)


class DiskstatsTests(unittest.TestCase):
    def test_parse_keeps_supported_fields_and_skips_bad_rows(self):
        text = '\n'.join((
            _diskstats('sda', reads=4, read_sectors=2, read_ms=5, inflight=1, io_ms=6, weighted_ms=7),
            '8 1 bad x 0 0 0 0 0 0 0 0 0 0',
            '8 2 short 1 2 3',
            _diskstats('sda', reads=9),
            _diskstats('nvme0n1', writes=3, write_sectors=4, write_ms=8, discard=(2, 11), flush=(6, 12)),
            'not-a-document',
        ))
        parsed = {name: counters for name, counters in parse_diskstats(text)}
        self.assertEqual(set(parsed), {'sda', 'nvme0n1'})
        self.assertEqual(parsed['sda']['read_count'], 4)
        self.assertEqual(parsed['sda']['read_bytes'], 1024)
        self.assertEqual(parsed['sda']['in_flight'], 1)
        self.assertNotIn('discard_count', parsed['sda'])
        self.assertEqual(parsed['nvme0n1']['discard_count'], 2)
        self.assertEqual(parsed['nvme0n1']['discard_time'], 11)
        self.assertEqual(parsed['nvme0n1']['flush_count'], 6)
        self.assertEqual(parsed['nvme0n1']['flush_time'], 12)
        self.assertEqual(parse_diskstats(''), [])
        self.assertIsNone(parse_diskstats(None))

    def test_linux_reads_diskstats_once_and_not_psutil(self):
        texts = [
            _diskstats('sda', inflight=2) + '\n' + _diskstats('sdb', writes=1),
            _diskstats('sda', writes=8, write_ms=2_000, write_sectors=8, inflight=0) + '\n'
            + _diskstats('sdb', writes=9),
        ]
        reads = []
        identity = []

        def read_stats():
            reads.append('diskstats')
            return texts[len(reads) - 1]

        def wwid(_root, name):
            identity.append(name)
            return 'naa.sda' if name == 'sda' else None

        def refuse_psutil(*_args, **_kwargs):
            raise AssertionError('psutil disk counters must not be read on Linux')

        config = SimpleNamespace(disk_include=('sda',))
        sources = ExtendedSources()
        import psutil
        with patch('watch_dog.metrics.extended.sys.platform', 'linux'), \
                patch('watch_dog.metrics.extended._read_proc_diskstats', read_stats), \
                patch('watch_dog.metrics.extended.read_disk_identity', wwid), \
                patch.object(psutil, 'disk_io_counters', refuse_psutil):
            first = sources.read('disk', config, 1_000)
            second = sources.read('disk', config, 1_004)
        self.assertEqual(reads, ['diskstats', 'diskstats'])
        self.assertEqual(identity, ['sda', 'sda'])
        self.assertEqual([point.metric for point in first], ['disk.in_flight'])
        values = _by_metric(second)
        self.assertEqual(values['disk.write_operations_per_second'], 2)
        self.assertEqual(values['disk.write_latency_seconds'], 0.25)
        self.assertNotIn('disk:sdb', {point.target_id for point in second})

    def test_failed_read_does_not_bridge_the_next_pair(self):
        lines = [
            _diskstats('sda'),
            _diskstats('sda', writes=8, write_ms=2_000),
            _diskstats('sda', writes=10, write_ms=2_200),
        ]
        calls = {'n': 0}

        def read_stats():
            calls['n'] += 1
            if calls['n'] == 2:
                raise OSError('diskstats unavailable')
            return lines[0] if calls['n'] == 1 else lines[calls['n'] - 2]

        config = SimpleNamespace(disk_include=None)
        sources = ExtendedSources()
        with patch('watch_dog.metrics.extended.sys.platform', 'linux'), \
                patch('watch_dog.metrics.extended._read_proc_diskstats', read_stats), \
                patch('watch_dog.metrics.extended.read_disk_identity', lambda _root, _name: None):
            first = sources.read('disk', config, 0)
            with self.assertRaises(OSError):
                sources.read('disk', config, 5)
            third = sources.read('disk', config, 10)
            fourth = _by_metric(sources.read('disk', config, 14))
        self.assertEqual([(point.metric, point.value) for point in first], [('disk.in_flight', 0)])
        self.assertFalse(any(point.metric == 'disk.write_operations_per_second' for point in third))
        self.assertEqual(fourth['disk.write_completions'], 2)
        self.assertEqual(fourth['disk.write_operations_per_second'], 0.5)
        self.assertEqual(fourth['disk.coverage_seconds'], 4)
        self.assertEqual(calls['n'], 4)

    def test_psutil_path_does_not_invent_diskstats_fields(self):
        item = SimpleNamespace(
            read_bytes=1, write_bytes=2, read_time=3, write_time=4, read_count=5, write_count=6,
            busy_time=0, read_merged_count=0, write_merged_count=0)
        import psutil
        with patch('watch_dog.metrics.extended.sys.platform', 'win32'), \
                patch.object(psutil, 'disk_io_counters', return_value={'C:': item}):
            devices = _disk_devices()
        self.assertEqual(devices, [('C:', {
            'read_bytes': 1, 'write_bytes': 2, 'read_time': 3, 'write_time': 4,
            'read_count': 5, 'write_count': 6,
        })])


class DiskIdentityTests(unittest.TestCase):
    def test_wwid_is_read_from_the_holder_and_serial_is_not(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        disk = root / 'sda'
        disk.mkdir()
        (disk / 'serial').write_text('SECRET-SERIAL', encoding='utf-8')
        (disk / 'wwid').write_text('  naa.disk  \n', encoding='utf-8')
        self.assertEqual(read_disk_identity(root, 'sda'), 'naa.disk')

        nested = root / 'nvme0n1' / 'device'
        nested.mkdir(parents=True)
        (nested / 'wwid').write_text('eui.nvme\n', encoding='utf-8')
        (nested / 'serial').write_text('SECRET-SERIAL', encoding='utf-8')
        self.assertEqual(read_disk_identity(root, 'nvme0n1'), 'eui.nvme')

        broken = root / 'vda'
        broken.mkdir()
        (broken / 'wwid').write_text('bad\nline', encoding='utf-8')
        (broken / 'device').mkdir()
        (broken / 'device' / 'wwid').write_text('naa.fallback\n', encoding='utf-8')
        self.assertEqual(read_disk_identity(root, 'vda'), 'naa.fallback')
        self.assertIsNone(read_disk_identity(root, 'missing'))

        holder = root / 'holder'
        holder.mkdir()
        (holder / 'wwid').write_text('naa.holder\n', encoding='utf-8')
        (holder / 'serial').write_text('SECRET-SERIAL', encoding='utf-8')
        part = root / 'sda1'
        part.mkdir()
        (part / 'partition').write_text('1', encoding='utf-8')
        (part / 'serial').write_text('SECRET-SERIAL', encoding='utf-8')
        real_resolve = Path.resolve

        def resolve(self, *args, **kwargs):
            if self == part:
                return holder / 'sda1'
            return real_resolve(self, *args, **kwargs)

        with patch.object(Path, 'resolve', resolve):
            self.assertEqual(read_disk_identity(root, 'sda1'), 'naa.holder')


if __name__ == '__main__':
    unittest.main()
