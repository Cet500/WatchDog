"""Dates in compact Core history must not cost neighbouring results."""
from datetime import datetime, timedelta, timezone
import unittest

from watch_dog.visual import _fit_history, clock_text, content_width, format_history


class MidnightHistoryTests(unittest.TestCase):
    def test_change_of_local_day_on_an_unselected_row(self):
        zone = timezone(timedelta(hours=10))
        now = datetime(2026, 12, 31, 14, 10, tzinfo=timezone.utc)
        first = '2026-12-31T13:40:00Z'
        last = '2026-12-31T14:05:00Z'
        rows = [('00:08:00', 'ok', 'file_present'),
                (clock_text(first, now, zone) + '-' + clock_text(last, now, zone), 'fail', 'timeout')]
        fitted, _ = _fit_history(rows, 0, content_width(40))
        self.assertIn('31.12', fitted[1][0])
        self.assertIn('00:05:00', fitted[1][0])
        self.assertIn('file_present', format_history(fitted, 0)[0])
        fitted, focus = _fit_history(rows, 1, content_width(40))
        self.assertEqual(focus, '31.12.2026 23:40-00:05:00')
        self.assertIn('timeout', format_history(fitted, 1)[1])
        self.assertEqual(_fit_history(rows, 0, content_width(80))[0], rows)

    def test_no_width_is_borrowed_from_status_or_reason(self):
        rows = [('00:08:00', 'unknown', 'execution_error'),
                ('30.12 23:40-00:05:00', 'fail', 'timeout')]
        for cols in range(20, 121):
            with self.subTest(cols=cols):
                width = content_width(cols)
                fitted, _ = _fit_history(rows, 0, width)
                current, overnight = format_history(fitted, 0)
                self.assertIn('unknown', current[:width])
                self.assertIn('fail', overnight[:width])
                if cols >= 21:
                    self.assertIn('timeout', overnight[:width])
                if cols >= 29:
                    self.assertIn('execution_error', current[:width])
                if cols >= 40:
                    self.assertIn('30.12', overnight)
                    self.assertIn('00:05', overnight)
