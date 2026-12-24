"""Real multi-second write stalls from diskstats deltas.

Interval average await is write-time milliseconds per completed write. A 12 s
mean is stored as-is: the 5 s poll period does not clip it. A later minute
window can still show a few hundred milliseconds of operation-weighted await
while the interval peak remains the stall.
"""
import unittest

from watch_dog.metrics.rates import RateBook, disk_observations, parse_diskstats
from watch_dog.metrics.retention import aggregate


STALLS = (
    (12.125, 26, 0.296),
    (12.168, 43, 0.805),
    (12.689, 32, 0.616),
)
APT_BYTES = 527 * 1024 * 1024


def _diskstats(name, reads=0, read_sectors=0, read_ms=0, writes=0, write_sectors=0, write_ms=0,
               inflight=0, io_ms=0, weighted_ms=0, discard=(0, 0), flush=(0, 0)):
    fields = [
        8, 0, name, reads, 0, read_sectors, read_ms, writes, 0, write_sectors, write_ms,
        inflight, io_ms, weighted_ms,
        discard[0], 0, 0, discard[1], flush[0], flush[1],
    ]
    return ' '.join(str(item) for item in fields)


def _devices(text):
    return parse_diskstats(text)


def _by_metric(points, target='disk:sda'):
    return {point.metric: point.value for point in points if point.target_id == target}


def _window(value):
    return (value, value, value, 1)


def _observe(book, text, at):
    return disk_observations(book, _devices(text), at)


class Sw24DiskStallTests(unittest.TestCase):
    def test_three_write_await_peaks_are_not_clipped_by_the_poll_period(self):
        for peak, coverage, _minute in STALLS:
            with self.subTest(peak=peak, coverage=coverage):
                book = RateBook()
                write_ms = int(round(peak * 1000))
                first = _observe(book, _diskstats('sda'), 1_000)
                self.assertEqual([(point.metric, point.value) for point in first], [('disk.in_flight', 0)])
                values = _by_metric(_observe(
                    book,
                    _diskstats('sda', writes=1, write_sectors=8, write_ms=write_ms, io_ms=write_ms,
                               weighted_ms=write_ms),
                    1_000 + coverage))
                self.assertEqual(values['disk.write_latency_seconds'], peak)
                self.assertGreater(values['disk.write_latency_seconds'], 5)
                self.assertEqual(values['disk.write_completions'], 1)
                self.assertEqual(values['disk.write_time_seconds'], peak)
                self.assertEqual(values['disk.coverage_seconds'], coverage)
                self.assertNotEqual(values['disk.write_latency_seconds'], write_ms / 1000.0 / coverage)

    def test_minute_weighted_await_can_stay_near_hundreds_of_milliseconds(self):
        for peak, coverage, minute_await in STALLS:
            with self.subTest(peak=peak, minute_await=minute_await):
                stall_ms = int(round(peak * 1000))
                rest_writes = 200
                rest_ms = int(round(minute_await * 1000 * (1 + rest_writes) - stall_ms))
                self.assertGreater(rest_ms, 0)
                book = RateBook()
                _observe(book, _diskstats('sda'), 0)
                stall = _by_metric(_observe(
                    book,
                    _diskstats('sda', writes=1, write_sectors=8, write_ms=stall_ms),
                    coverage))
                rest = _by_metric(_observe(
                    book,
                    _diskstats(
                        'sda', writes=1 + rest_writes, write_sectors=8 + rest_writes * 8,
                        write_ms=stall_ms + rest_ms),
                    coverage + 5))
                self.assertEqual(stall['disk.write_latency_seconds'], peak)
                spent = aggregate([
                    _window(stall['disk.write_time_seconds']),
                    _window(rest['disk.write_time_seconds']),
                ])
                timed = aggregate([
                    _window(stall['disk.write_time_completions']),
                    _window(rest['disk.write_time_completions']),
                ])
                weighted = spent[2] / timed[2]
                self.assertAlmostEqual(weighted, minute_await, places=3)
                peaks = aggregate([
                    _window(stall['disk.write_latency_seconds']),
                    _window(rest['disk.write_latency_seconds']),
                ])
                self.assertEqual(peaks[1], peak)
                sample_average = peaks[2] / peaks[3]
                self.assertGreater(sample_average, minute_await)
                self.assertGreater(abs(sample_average - weighted), 1)

    def test_apt_527_mib_with_5_ms_await_is_throughput_not_a_stall(self):
        book = RateBook()
        sectors = APT_BYTES // 512
        writes = 1_054
        _observe(book, _diskstats('sda'), 10)
        values = _by_metric(_observe(
            book,
            _diskstats('sda', writes=writes, write_sectors=sectors, write_ms=5 * writes,
                       io_ms=5, weighted_ms=5, discard=(8, 4), flush=(2, 1)),
            15))
        self.assertEqual(values['disk.write_bytes_per_second'], APT_BYTES / 5)
        self.assertAlmostEqual(values['disk.write_latency_seconds'], 0.005)
        self.assertLess(values['disk.write_latency_seconds'], 0.1)
        self.assertEqual(values['disk.coverage_seconds'], 5)
        self.assertEqual(values['disk.discard_completions'], 8)
        self.assertEqual(values['disk.flush_completions'], 2)


if __name__ == '__main__':
    unittest.main()
