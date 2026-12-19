import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from watch_dog.metrics.config import SERIES_BY_GROUP
from watch_dog.metrics.pressure import parse_pressure, read_pressure
from watch_dog.metrics.sources import Observation


def _line(mode, avg10=0, avg60=0, avg300=0, total=0, extra=''):
    return f'{mode} avg10={avg10} avg60={avg60} avg300={avg300} total={total}{extra}\n'


def _pair(avg10=0, avg60=0, avg300=0, total=0):
    return _line('some', avg10, avg60, avg300, total) + _line('full', avg10, avg60, avg300, total)


class PressureParseTests(unittest.TestCase):
    def test_io_units(self):
        from watch_dog.metrics.pressure import parse_pressure
        text = "some avg10=0.15 avg60=0.08 avg300=0.03 total=12345678\n"
        points = {p.metric: p for p in parse_pressure("io", text)}
        self.assertEqual(points["pressure.io.some.avg10"].value, 0.15)
        self.assertAlmostEqual(points["pressure.io.some.total_seconds"].value, 12.345678)
        self.assertIsNone(points["pressure.io.full.avg10"].value)
        self.assertEqual(points["pressure.io.full.avg10"].reason, "unavailable")

    def test_reordered_fields_unknown_keys_and_a_real_zero(self):
        text = 'some total=0 avg300=0 mystery avg60=0.0 avg10=0 extra=9\n' + _line('full')
        points = {point.metric: point for point in parse_pressure('io', text)}
        for metric in (
                'pressure.io.some.avg10', 'pressure.io.some.avg60', 'pressure.io.some.avg300',
                'pressure.io.some.total_seconds', 'pressure.io.full.avg10', 'pressure.io.full.total_seconds'):
            self.assertEqual(points[metric].value, 0.0)
            self.assertIsNone(points[metric].reason)
            self.assertEqual(points[metric].target_id, 'host')
        self.assertNotIn('pressure.io.some.extra', points)

    def test_cpu_full_is_not_a_series(self):
        with_full = _line('some', 1, 2, 3, 1_000_000) + 'full avg10=0 avg60=0 avg300=0 total=0\n'
        without_full = _line('some', 1, 2, 3, 1_000_000)
        for text in (with_full, without_full):
            points = parse_pressure('cpu', text)
            self.assertEqual(
                [point.metric for point in points],
                [name for name in SERIES_BY_GROUP['pressure'] if name.startswith('pressure.cpu.')])
            self.assertFalse(any('full' in point.metric for point in points))
            self.assertEqual(points[0].value, 1.0)
            self.assertAlmostEqual(points[-1].value, 1.0)

    def test_names_follow_the_registry(self):
        points = (
            parse_pressure('cpu', _line('some'))
            + parse_pressure('memory', _pair())
            + parse_pressure('io', _pair()))
        self.assertEqual(tuple(point.metric for point in points), SERIES_BY_GROUP['pressure'])
        self.assertEqual(len(points), 20)

    def test_a_damaged_field_does_not_blank_its_neighbours(self):
        text = (
            'some avg10=nan avg60=inf avg300=1 total=-5\n'
            'full avg10=101 avg60=0 avg300=-1 total=abc\n'
        )
        points = {point.metric: point for point in parse_pressure('memory', text)}
        damaged = (
            'pressure.memory.some.avg10', 'pressure.memory.some.avg60',
            'pressure.memory.some.total_seconds', 'pressure.memory.full.avg10',
            'pressure.memory.full.avg300', 'pressure.memory.full.total_seconds',
        )
        for metric in damaged:
            self.assertIsNone(points[metric].value)
            self.assertEqual(points[metric].reason, 'source_error')
        self.assertEqual(points['pressure.memory.some.avg300'].value, 1.0)
        self.assertIsNone(points['pressure.memory.some.avg300'].reason)
        self.assertEqual(points['pressure.memory.full.avg60'].value, 0.0)
        self.assertIsNone(points['pressure.memory.full.avg60'].reason)
        edges = parse_pressure('io', _line('some', 0, 100, '1e2', 0) + _line('full', avg10='100.0'))
        by_name = {point.metric: point for point in edges}
        self.assertEqual(by_name['pressure.io.some.avg10'].value, 0.0)
        self.assertEqual(by_name['pressure.io.some.avg60'].value, 100.0)
        self.assertEqual(by_name['pressure.io.some.avg300'].value, 100.0)

    def test_duplicate_field_and_duplicate_line(self):
        text = (
            'some avg10=1 avg10=2 avg60=3 avg300=4 total=1000000\n'
            'full avg10=5 avg60=6 avg300=7 total=8\n'
        )
        points = {point.metric: point for point in parse_pressure('io', text)}
        self.assertIsNone(points['pressure.io.some.avg10'].value)
        self.assertEqual(points['pressure.io.some.avg10'].reason, 'source_error')
        self.assertEqual(points['pressure.io.some.avg60'].value, 3.0)
        self.assertEqual(points['pressure.io.full.avg10'].value, 5.0)
        self.assertAlmostEqual(points['pressure.io.some.total_seconds'].value, 1.0)
        repeated = (
            'some avg10=1 avg60=1 avg300=1 total=1\n'
            'some avg10=2 avg60=2 avg300=2 total=2\n'
            'full avg10=9 avg60=9 avg300=9 total=9\n'
        )
        again = {point.metric: point for point in parse_pressure('io', repeated)}
        for field in ('avg10', 'avg60', 'avg300', 'total_seconds'):
            point = again[f'pressure.io.some.{field}']
            self.assertIsNone(point.value)
            self.assertEqual(point.reason, 'source_error')
            self.assertEqual(again[f'pressure.io.full.{field}'].reason, None)
        self.assertEqual(again['pressure.io.full.avg10'].value, 9.0)

    def test_missing_line_or_field_is_unavailable(self):
        points = {point.metric: point for point in parse_pressure('io', 'some avg10=1\n')}
        self.assertEqual(points['pressure.io.some.avg10'].value, 1.0)
        self.assertEqual(points['pressure.io.some.avg60'].reason, 'unavailable')
        self.assertEqual(points['pressure.io.full.total_seconds'].reason, 'unavailable')
        blank = parse_pressure('memory', '\n\n')
        self.assertTrue(all(point.reason == 'unavailable' and point.value is None for point in blank))


class PressureReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_unsupported_platform_does_not_read(self):
        cpu = self.root / 'cpu'
        cpu.write_text(_line('some', 1, 1, 1, 1), encoding='utf-8')
        with patch('watch_dog.metrics.pressure.sys.platform', 'win32'), \
                patch('watch_dog.metrics.pressure.Path.read_text', side_effect=AssertionError('read')):
            points = read_pressure(self.root)
        self.assertEqual(len(points), 20)
        self.assertEqual([point.metric for point in points], list(SERIES_BY_GROUP['pressure']))
        self.assertTrue(all(point.value is None and point.reason == 'unsupported' for point in points))
        self.assertTrue(all(point.target_id == 'host' for point in points))

    def test_linux_reads_each_file_once_and_ignores_cpu_full(self):
        self._write('cpu', _line('some', 1, 2, 3, 2_000_000) + 'full avg10=0 avg60=0 avg300=0 total=9\n')
        self._write('memory', _pair(4, 5, 6, 3_000_000))
        self._write('io', 'some total=4000000 avg300=8 avg10=7 avg60=0 extra=1\n' + _line('full', 0, 0, 0, 0))
        calls = []
        original = Path.read_text

        def wrapped(path, *args, **kwargs):
            calls.append(path.name)
            return original(path, *args, **kwargs)

        with patch('watch_dog.metrics.pressure.sys.platform', 'linux'), \
                patch('watch_dog.metrics.pressure.Path.read_text', wrapped):
            points = read_pressure(self.root)
        self.assertEqual(calls, ['cpu', 'memory', 'io'])
        by_name = {point.metric: point for point in points}
        self.assertEqual(tuple(by_name), tuple(SERIES_BY_GROUP['pressure']))
        self.assertEqual(by_name['pressure.cpu.some.avg10'].value, 1.0)
        self.assertAlmostEqual(by_name['pressure.cpu.some.total_seconds'].value, 2.0)
        self.assertNotIn('pressure.cpu.full.avg10', by_name)
        self.assertEqual(by_name['pressure.memory.full.avg10'].value, 4.0)
        self.assertEqual(by_name['pressure.io.some.avg10'].value, 7.0)
        self.assertEqual(by_name['pressure.io.full.total_seconds'].value, 0.0)

    def test_missing_permission_oserror_and_decode_stay_on_that_file(self):
        cases = (
            (FileNotFoundError(2, 'missing'), 'unavailable'),
            (PermissionError(13, 'denied'), 'permission_denied'),
            (OSError(5, 'io'), 'source_error'),
            (UnicodeError('bad'), 'source_error'),
        )
        for error, reason in cases:
            with self.subTest(reason=reason):
                def wrapped(path, *args, error=error, **kwargs):
                    if path.name == 'io':
                        raise error
                    if path.name == 'cpu':
                        return _line('some', 1, 1, 1, 1_000_000)
                    return _pair(2, 2, 2, 2_000_000)

                with patch('watch_dog.metrics.pressure.sys.platform', 'linux'), \
                        patch('watch_dog.metrics.pressure.Path.read_text', wrapped):
                    points = {point.metric: point for point in read_pressure(self.root)}
                self.assertEqual(points['pressure.cpu.some.avg10'].value, 1.0)
                self.assertEqual(points['pressure.memory.some.avg10'].value, 2.0)
                io_points = [point for name, point in points.items() if name.startswith('pressure.io.')]
                self.assertEqual(len(io_points), 8)
                self.assertTrue(all(point.value is None and point.reason == reason for point in io_points))

    def test_a_damaged_io_file_keeps_cpu_and_memory_and_recovery_returns_numbers(self):
        self._write('cpu', _line('some', 1, 1, 1, 1_000_000))
        self._write('memory', _pair(2, 2, 2, 2_000_000))
        self._write('io', 'some avg10=nope avg60=3 avg300=4 total=5000000\n')
        with patch('watch_dog.metrics.pressure.sys.platform', 'linux'):
            first = {point.metric: point for point in read_pressure(self.root)}
            self.assertEqual(first['pressure.cpu.some.avg10'].value, 1.0)
            self.assertEqual(first['pressure.memory.full.avg10'].value, 2.0)
            self.assertIsNone(first['pressure.io.some.avg10'].value)
            self.assertEqual(first['pressure.io.some.avg10'].reason, 'source_error')
            self.assertEqual(first['pressure.io.some.avg60'].value, 3.0)
            self.assertEqual(first['pressure.io.full.avg10'].reason, 'unavailable')
            self._write('io', _pair(6, 6, 6, 6_000_000))
            second = {point.metric: point for point in read_pressure(self.root)}
        self.assertEqual(second['pressure.io.some.avg10'].value, 6.0)
        self.assertIsNone(second['pressure.io.some.avg10'].reason)
        self.assertEqual(second['pressure.cpu.some.avg10'].value, 1.0)
        self.assertAlmostEqual(second['pressure.io.full.total_seconds'].value, 6.0)

    def test_extended_read_publishes_the_pressure_observations(self):
        from watch_dog.metrics.extended import ExtendedSources
        sample = (Observation('pressure.io.some.avg10', 1.25, None),)
        with patch('watch_dog.metrics.extended.read_pressure', return_value=sample) as read:
            points = ExtendedSources().read('pressure', None, 0)
        read.assert_called_once_with()
        self.assertEqual(points, sample)

    def _write(self, name, text):
        (self.root / name).write_text(text, encoding='utf-8')


if __name__ == '__main__':
    unittest.main()
