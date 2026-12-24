"""Aggregation of diskstats-derived rates, latency and daily volume.

``metrics_history_v1.average`` stays the mean of stored interval samples.
Operation-weighted await is ``sum(write_time_seconds) / sum(write_time_completions)``.
Daily volume uses covered seconds, not a nominal poll period.
"""
import unittest

from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats
from watch_dog.metrics.retention import aggregate


NIGHT_SECONDS = 37_200
DAY_SECONDS = 86_400
GIB = 1024 ** 3
NIGHT_GIB_PER_DAY = 14.58
WINDOW_GIB_PER_DAY = (14.574, 14.588)
MINUTE_SNAPSHOTS = 621


def _diskstats(name, writes=0, write_sectors=0, write_ms=0, reads=0, read_sectors=0, read_ms=0):
    fields = [
        8, 0, name, reads, 0, read_sectors, read_ms, writes, 0, write_sectors, write_ms,
        0, 0, 0, 0, 0, 0, 0, 0, 0,
    ]
    return ' '.join(str(item) for item in fields)


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _window(value):
    return (value, value, value, 1)


def _gib_per_day(write_bytes, elapsed):
    return write_bytes / elapsed * DAY_SECONDS / GIB


class Sw24DiskAggregateTests(unittest.TestCase):
    def test_night_write_volume_matches_14_58_gib_per_day(self):
        write_bytes = NIGHT_GIB_PER_DAY * GIB * NIGHT_SECONDS / DAY_SECONDS
        self.assertAlmostEqual(_gib_per_day(write_bytes, NIGHT_SECONDS), 14.58, places=2)
        sectors = int(round(write_bytes / 512))
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        values = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=10_000, write_sectors=sectors, write_ms=50_000)),
            NIGHT_SECONDS))
        self.assertEqual(values['disk.coverage_seconds'], NIGHT_SECONDS)
        self.assertAlmostEqual(
            _gib_per_day(values['disk.write_bytes_per_second'] * NIGHT_SECONDS, NIGHT_SECONDS),
            14.58, places=2)

    def test_window_rates_inside_14_574_to_14_588_need_actual_coverage(self):
        low, high = WINDOW_GIB_PER_DAY
        elapsed = 60
        low_bytes = low * GIB * elapsed / DAY_SECONDS
        high_bytes = high * GIB * elapsed / DAY_SECONDS
        self.assertAlmostEqual(_gib_per_day(low_bytes, elapsed), 14.574, places=3)
        self.assertAlmostEqual(_gib_per_day(high_bytes, elapsed), 14.588, places=3)
        stretched = 26
        stretched_bytes = NIGHT_GIB_PER_DAY * GIB * stretched / DAY_SECONDS
        actual = _gib_per_day(stretched_bytes, stretched)
        nominal = _gib_per_day(stretched_bytes, 5)
        self.assertAlmostEqual(actual, 14.58, places=2)
        self.assertGreater(nominal, high)
        self.assertGreater(nominal, actual)

    def test_operation_weighted_latency_survives_two_rollup_stages(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        slow = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=1, write_sectors=8, write_ms=12_125)), 5))
        fast = _by_metric(disk_observations(
            book,
            parse_diskstats(_diskstats('sda', writes=1_000, write_sectors=8_000, write_ms=13_124)),
            10))
        self.assertEqual(slow['disk.write_latency_seconds'], 12.125)
        self.assertAlmostEqual(fast['disk.write_latency_seconds'], 0.001)
        parent_time = aggregate([
            _window(slow['disk.write_time_seconds']), _window(fast['disk.write_time_seconds'])])
        parent_count = aggregate([
            _window(slow['disk.write_time_completions']),
            _window(fast['disk.write_time_completions']),
        ])
        grand_time = aggregate([parent_time, _window(0)])
        grand_count = aggregate([parent_count, _window(0)])
        weighted = grand_time[2] / grand_count[2]
        self.assertAlmostEqual(weighted, 0.013124, places=6)
        latency = aggregate([
            _window(slow['disk.write_latency_seconds']),
            _window(fast['disk.write_latency_seconds']),
        ])
        sample_average = latency[2] / latency[3]
        self.assertAlmostEqual(sample_average, 6.063, places=6)
        self.assertEqual(latency[1], 12.125)
        self.assertEqual(aggregate([latency, _window(0.296)])[1], 12.125)

    def test_iops_and_bytes_use_sum_over_coverage_not_sample_average(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        busy = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=8, write_sectors=16, write_ms=40)), 4))
        idle = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=8, write_sectors=16, write_ms=40)), 5))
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

    def test_621_minute_snapshots_cover_the_37200_second_night(self):
        self.assertEqual(NIGHT_SECONDS % 60, 0)
        self.assertEqual(NIGHT_SECONDS // 60 + 1, MINUTE_SNAPSHOTS)
        self.assertEqual((MINUTE_SNAPSHOTS - 1) * 60, NIGHT_SECONDS)
        parents = []
        for index in range(MINUTE_SNAPSHOTS - 1):
            parents.append(_window(NIGHT_GIB_PER_DAY))
            self.assertEqual(index * 60 + 60, (index + 1) * 60)
        rolled = aggregate(parents)
        self.assertEqual(rolled[3], 620)
        self.assertEqual(rolled[1], NIGHT_GIB_PER_DAY)
        self.assertAlmostEqual(rolled[2] / rolled[3], NIGHT_GIB_PER_DAY)


if __name__ == '__main__':
    unittest.main()
