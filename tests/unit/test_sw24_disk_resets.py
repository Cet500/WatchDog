"""Counter resets, identity changes and a monotonic night without a SATA reset.

A decreased required counter drops the pair. The snapshot that broke the pair
becomes the next baseline. Optional discard or flush moving backwards must not
erase byte and completion deltas. A night of growing diskstats counters keeps
one continuous series.
"""
import unittest

from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats


NIGHT_SECONDS = 37_200
POLL_SECONDS = 5


def _diskstats(name, writes=0, write_sectors=0, write_ms=0, reads=0, read_sectors=0, read_ms=0,
               discard=(0, 0), flush=(0, 0), weighted_ms=0):
    fields = [
        8, 0, name, reads, 0, read_sectors, read_ms, writes, 0, write_sectors, write_ms,
        0, 0, weighted_ms, discard[0], 0, 0, discard[1], flush[0], flush[1],
    ]
    return ' '.join(str(item) for item in fields)


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _labeled(text, identity):
    return [(name, counters, identity) for name, counters in parse_diskstats(text)]


class Sw24DiskResetTests(unittest.TestCase):
    def test_monotonic_night_counters_keep_one_pair_without_a_reset(self):
        book = RateBook()
        writes = 0
        sectors = 0
        write_ms = 0
        disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        pairs = 0
        for step in range(1, 13):
            writes += 2
            sectors += 16
            write_ms += 10
            values = _by_metric(disk_observations(
                book,
                parse_diskstats(_diskstats(
                    'sda', writes=writes, write_sectors=sectors, write_ms=write_ms)),
                step * POLL_SECONDS))
            self.assertEqual(values['disk.write_completions'], 2)
            self.assertEqual(values['disk.coverage_seconds'], POLL_SECONDS)
            self.assertEqual(values['disk.write_bytes_per_second'], 16 * 512 / POLL_SECONDS)
            pairs += 1
        self.assertEqual(pairs, 12)
        later = _by_metric(disk_observations(
            book,
            parse_diskstats(_diskstats(
                'sda', writes=writes + 4, write_sectors=sectors + 32, write_ms=write_ms + 20)),
            NIGHT_SECONDS))
        self.assertEqual(later['disk.coverage_seconds'], NIGHT_SECONDS - 12 * POLL_SECONDS)
        self.assertEqual(later['disk.write_completions'], 4)

    def test_required_counter_reset_emits_nothing_then_resumes(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=100, write_sectors=800, write_ms=400)), 0)
        reset = disk_observations(book, parse_diskstats(_diskstats('sda')), 5)
        self.assertFalse(any(point.metric.endswith('per_second') for point in reset))
        resumed = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=4, write_sectors=8, write_ms=20)), 10))
        self.assertEqual(resumed['disk.write_completions'], 4)
        self.assertEqual(resumed['disk.write_bytes_per_second'], 8 * 512 / 5)
        self.assertEqual(resumed['disk.coverage_seconds'], 5)

    def test_write_time_going_backwards_breaks_the_stall_pair(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=10, write_sectors=80, write_ms=12_125)), 0)
        broken = disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=11, write_sectors=88, write_ms=100)), 26)
        self.assertFalse(any(point.metric == 'disk.write_latency_seconds' for point in broken))
        resumed = _by_metric(disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=12, write_sectors=96, write_ms=12_225)), 31))
        self.assertEqual(resumed['disk.write_latency_seconds'], 12.125)
        self.assertEqual(resumed['disk.coverage_seconds'], 5)

    def test_identity_change_does_not_subtract_foreign_counters(self):
        book = RateBook()
        disk_observations(book, _labeled(_diskstats(
            'sda', writes=10, write_sectors=80, write_ms=40), 'wwid-a'), 0)
        continued = _by_metric(disk_observations(book, _labeled(_diskstats(
            'sda', writes=14, write_sectors=112, write_ms=60), 'wwid-a'), 5))
        self.assertEqual(continued['disk.write_completions'], 4)
        replaced = disk_observations(book, _labeled(_diskstats(
            'sda', writes=400, write_sectors=3_200, write_ms=900), 'wwid-b'), 10)
        self.assertNotIn('disk.write_bytes_per_second', _by_metric(replaced))
        after = _by_metric(disk_observations(book, _labeled(_diskstats(
            'sda', writes=404, write_sectors=3_232, write_ms=920), 'wwid-b'), 15))
        self.assertEqual(after['disk.write_completions'], 4)
        for point in disk_observations(book, _labeled(_diskstats(
                'sda', writes=406, write_sectors=3_248, write_ms=930), 'wwid-b'), 20):
            self.assertNotIn('wwid-b', point.target_id)
            self.assertNotIn('wwid-b', str(point.metadata))

    def test_optional_discard_reset_keeps_byte_deltas(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=2, write_sectors=16, write_ms=8, discard=(9, 30), flush=(3, 12),
            weighted_ms=40)), 0)
        broken_optional = _by_metric(disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=6, write_sectors=48, write_ms=28, discard=(1, 4), flush=(3, 12),
            weighted_ms=10)), 5))
        self.assertEqual(broken_optional['disk.write_completions'], 4)
        self.assertEqual(broken_optional['disk.write_bytes_per_second'], 32 * 512 / 5)
        self.assertNotIn('disk.discard_completions', broken_optional)
        self.assertNotIn('disk.average_queue', broken_optional)
        restored = _by_metric(disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=6, write_sectors=48, write_ms=28, discard=(5, 14), flush=(5, 22),
            weighted_ms=20)), 10))
        self.assertEqual(restored['disk.discard_completions'], 4)
        self.assertEqual(restored['disk.flush_completions'], 2)
        self.assertAlmostEqual(restored['disk.average_queue'], 0.002)

    def test_one_reset_disk_does_not_drop_the_neighbor(self):
        book = RateBook()
        first = '\n'.join((
            _diskstats('sda', writes=10, write_sectors=80, write_ms=40),
            _diskstats('sdb', writes=10, write_sectors=80, write_ms=40),
        ))
        disk_observations(book, parse_diskstats(first), 0)
        second = '\n'.join((
            _diskstats('sda'),
            _diskstats('sdb', writes=14, write_sectors=112, write_ms=60),
        ))
        points = disk_observations(book, parse_diskstats(second), 5)
        sda_rates = [
            point.metric for point in points
            if point.target_id == 'disk:sda' and point.metric.endswith('per_second')]
        self.assertEqual(sda_rates, [])
        self.assertIn('disk:sdb', {point.target_id for point in points})
        values = _by_metric(points, 'disk:sdb')
        self.assertEqual(values['disk.write_completions'], 4)
        self.assertEqual(values['disk.coverage_seconds'], 5)

    def test_clock_rollback_starts_the_pair_over(self):
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=4, write_sectors=8, write_ms=10)), 100)
        rolled = disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=8, write_sectors=16, write_ms=20)), 90)
        self.assertFalse(any(point.metric.endswith('per_second') for point in rolled))
        values = _by_metric(disk_observations(book, parse_diskstats(_diskstats(
            'sda', writes=10, write_sectors=24, write_ms=30)), 95))
        self.assertEqual(values['disk.write_completions'], 2)
        self.assertEqual(values['disk.coverage_seconds'], 5)


if __name__ == '__main__':
    unittest.main()
