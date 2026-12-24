"""Coverage seconds come from the actual gap between diskstats snapshots.

A delayed poll lengthens ``disk.coverage_seconds``. Completions, IOPS and
utilization divide by that elapsed time. The night plan is 7440 five-second
slots; 7422 recorded pairs leave 18 holes.
"""
import unittest

from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats
from watch_dog.metrics.retention import aggregate


NIGHT_SECONDS = 37_200
POLL_SECONDS = 5
EXPECTED_SLOTS = 7_440
OBSERVED_SLOTS = 7_422
STRETCHED = (26, 43, 32)


def _diskstats(name, writes=0, write_sectors=0, write_ms=0, inflight=0, io_ms=0, weighted_ms=0):
    fields = [
        8, 0, name, 0, 0, 0, 0, writes, 0, write_sectors, write_ms,
        inflight, io_ms, weighted_ms, 0, 0, 0, 0, 0, 0,
    ]
    return ' '.join(str(item) for item in fields)


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _window(value):
    return (value, value, value, 1)


class Sw24DiskCoverageTests(unittest.TestCase):
    def test_night_slot_plan_is_7440_and_7422_leaves_eighteen_holes(self):
        self.assertEqual(NIGHT_SECONDS // POLL_SECONDS, EXPECTED_SLOTS)
        self.assertEqual(EXPECTED_SLOTS - OBSERVED_SLOTS, 18)
        self.assertEqual(OBSERVED_SLOTS / EXPECTED_SLOTS, 7422 / 7440)

    def test_stretched_intervals_record_26_43_and_32_coverage_seconds(self):
        for elapsed, writes in zip(STRETCHED, (1, 2, 4)):
            with self.subTest(elapsed=elapsed):
                book = RateBook()
                disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
                write_ms = 12_125 if elapsed == 26 else 100 * writes
                values = _by_metric(disk_observations(
                    book,
                    parse_diskstats(_diskstats(
                        'sda', writes=writes, write_sectors=writes * 8, write_ms=write_ms,
                        io_ms=elapsed * 1_000, weighted_ms=elapsed * 500)),
                    elapsed))
                self.assertEqual(values['disk.coverage_seconds'], elapsed)
                self.assertEqual(values['disk.queue_coverage_seconds'], elapsed)
                self.assertEqual(values['disk.io_coverage_seconds'], elapsed)
                self.assertEqual(values['disk.write_operations_per_second'], writes / elapsed)
                self.assertNotEqual(values['disk.write_operations_per_second'], writes / POLL_SECONDS)
                self.assertEqual(values['disk.utilization'], 1)
                self.assertEqual(values['disk.average_queue'], 0.5)

    def test_coverage_sum_weights_iops_across_stretched_and_nominal_slots(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        stretched = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=26, write_sectors=26, write_ms=26)), 26))
        nominal = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=36, write_sectors=36, write_ms=36)), 31))
        completions = aggregate([
            _window(stretched['disk.write_completions']),
            _window(nominal['disk.write_completions']),
        ])
        coverage = aggregate([
            _window(stretched['disk.coverage_seconds']),
            _window(nominal['disk.coverage_seconds']),
        ])
        self.assertEqual(stretched['disk.coverage_seconds'], 26)
        self.assertEqual(nominal['disk.coverage_seconds'], 5)
        self.assertEqual(stretched['disk.write_operations_per_second'], 1)
        self.assertEqual(nominal['disk.write_operations_per_second'], 2)
        self.assertEqual(completions[2], 36)
        self.assertEqual(coverage[2], 31)
        self.assertAlmostEqual(completions[2] / coverage[2], 36 / 31)
        sample = aggregate([
            _window(stretched['disk.write_operations_per_second']),
            _window(nominal['disk.write_operations_per_second']),
        ])
        self.assertEqual(sample[2] / sample[3], 1.5)
        self.assertNotEqual(sample[2] / sample[3], completions[2] / coverage[2])

    def test_first_snapshot_has_no_coverage_and_inflight_is_instantaneous(self):
        book = RateBook()
        first = disk_observations(
            book, parse_diskstats(_diskstats('sda', inflight=3, io_ms=10, weighted_ms=20)), 0)
        self.assertEqual([(point.metric, point.value) for point in first], [('disk.in_flight', 3)])
        second = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', inflight=1, io_ms=15, weighted_ms=24)), 5))
        self.assertEqual(second['disk.coverage_seconds'], 5)
        self.assertEqual(second['disk.in_flight'], 1)
        self.assertNotIn('disk.coverage_seconds', {point.metric for point in first})

    def test_missing_slots_reduce_counted_coverage_below_the_night_length(self):
        observed_coverage = OBSERVED_SLOTS * POLL_SECONDS
        missing = EXPECTED_SLOTS - OBSERVED_SLOTS
        self.assertEqual(observed_coverage, 37_110)
        self.assertEqual(NIGHT_SECONDS - observed_coverage, missing * POLL_SECONDS)
        self.assertLess(observed_coverage, NIGHT_SECONDS)
        stretched_extra = sum(item - POLL_SECONDS for item in STRETCHED)
        self.assertEqual(stretched_extra, 21 + 38 + 27)
        self.assertEqual(missing * POLL_SECONDS, 90)
        self.assertNotEqual(stretched_extra, missing * POLL_SECONDS)


if __name__ == '__main__':
    unittest.main()
