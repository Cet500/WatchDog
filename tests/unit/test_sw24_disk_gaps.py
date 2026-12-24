"""Gaps in the diskstats series stay holes, not zero-filled windows.

A missed poll stretches the next comparable pair. A failed document does not
bridge counters. Minute snapshots of the 37200 s night can still be complete
while the five-second series is short of 7440 slots.
"""
import unittest

from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats
from watch_dog.metrics.screen import history_gaps


NIGHT_SECONDS = 37_200
MINUTE_SNAPSHOTS = 621
EXPECTED_SLOTS = 7_440
OBSERVED_SLOTS = 7_422


def _diskstats(name, writes=0, write_sectors=0, write_ms=0):
    fields = [
        8, 0, name, 0, 0, 0, 0, writes, 0, write_sectors, write_ms,
        0, 0, 0, 0, 0, 0, 0, 0, 0,
    ]
    return ' '.join(str(item) for item in fields)


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _window(start, width, peak=1.0):
    return {
        'bucket_start': start,
        'bucket_end': start + width,
        'bucket_seconds': width,
        'max': peak,
    }


class Sw24DiskGapTests(unittest.TestCase):
    def test_minute_snapshots_of_the_night_have_no_history_gap(self):
        windows = [_window(index * 60, 60) for index in range(MINUTE_SNAPSHOTS - 1)]
        self.assertEqual(len(windows), 620)
        self.assertEqual(windows[0]['bucket_start'], 0)
        self.assertEqual(windows[-1]['bucket_end'], NIGHT_SECONDS)
        self.assertEqual(history_gaps(windows), [])

    def test_eighteen_missing_five_second_slots_are_visible_holes(self):
        windows = []
        missing = {100, 101, 102, 500, 501, 900, 901, 902, 903, 1_200, 2_000, 2_001,
                   3_333, 4_000, 5_000, 6_000, 7_000, 7_200}
        self.assertEqual(len(missing), EXPECTED_SLOTS - OBSERVED_SLOTS)
        for slot in range(EXPECTED_SLOTS):
            if slot in missing:
                continue
            windows.append(_window(slot * 5, 5))
        self.assertEqual(len(windows), OBSERVED_SLOTS)
        gaps = history_gaps(windows)
        self.assertGreaterEqual(len(gaps), 1)
        lost = sum(end - start for start, end in gaps)
        self.assertEqual(lost, 18 * 5)
        hole = history_gaps([_window(0, 5), _window(15, 5)])
        self.assertEqual(hole, [(5, 15)])

    def test_missed_polls_stretch_coverage_and_do_not_write_zero_rates(self):
        book = RateBook()
        first = disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        self.assertEqual([(point.metric, point.value) for point in first], [('disk.in_flight', 0)])
        after_gap = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=8, write_sectors=16, write_ms=12_125)), 26))
        self.assertEqual(after_gap['disk.coverage_seconds'], 26)
        self.assertEqual(after_gap['disk.write_completions'], 8)
        self.assertEqual(after_gap['disk.write_operations_per_second'], 8 / 26)
        self.assertEqual(after_gap['disk.write_latency_seconds'], 12.125 / 8)
        self.assertNotEqual(after_gap['disk.write_bytes_per_second'], 0)

    def test_unreadable_diskstats_document_does_not_invent_a_pair(self):
        self.assertIsNone(parse_diskstats(None))
        book = RateBook()
        first = parse_diskstats(_diskstats('sda', writes=1, write_sectors=2, write_ms=4))
        disk_observations(book, first, 0)
        self.assertIsNone(parse_diskstats(None))
        book.drop_absent('disk:', ())
        resumed = disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=3, write_sectors=6, write_ms=10)), 10)
        self.assertFalse(any(point.metric == 'disk.write_operations_per_second' for point in resumed))
        later = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=5, write_sectors=10, write_ms=16)), 15))
        self.assertEqual(later['disk.write_completions'], 2)
        self.assertEqual(later['disk.coverage_seconds'], 5)

    def test_empty_success_is_not_the_same_as_a_failed_document(self):
        self.assertEqual(parse_diskstats(''), [])
        book = RateBook()
        disk_observations(book, parse_diskstats(_diskstats('sda')), 0)
        gone = disk_observations(book, parse_diskstats(''), 5)
        self.assertEqual(gone, ())
        returned = disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=4, write_sectors=8, write_ms=20)), 10)
        self.assertFalse(any(point.metric == 'disk.write_operations_per_second' for point in returned))
        resumed = _by_metric(disk_observations(
            book, parse_diskstats(_diskstats('sda', writes=6, write_sectors=12, write_ms=30)), 15))
        self.assertEqual(resumed['disk.write_completions'], 2)
        self.assertEqual(resumed['disk.coverage_seconds'], 5)

    def test_idle_gap_keeps_zero_completions_and_omits_latency(self):
        book = RateBook()
        quiet = _diskstats('sda', writes=4, write_sectors=8, write_ms=20)
        disk_observations(book, parse_diskstats(quiet), 0)
        values = _by_metric(disk_observations(book, parse_diskstats(quiet), 43))
        names = set(values)
        self.assertEqual(values['disk.write_completions'], 0)
        self.assertEqual(values['disk.write_operations_per_second'], 0)
        self.assertEqual(values['disk.coverage_seconds'], 43)
        self.assertNotIn('disk.write_latency_seconds', names)


if __name__ == '__main__':
    unittest.main()
