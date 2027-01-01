"""Merged intervals must leave the result visible after a terminal resize."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.unit.test_visual import spec, write_rows
from watch_dog.visual import Board, clock_text


class HistoryWidthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        now = datetime(2026, 12, 31, 8, 30, tzinfo=timezone.utc)
        config = write_rows(Path(tmp.name) / 'demo.db', [('ok', 'file_present', '')],
                            checks=[spec('Готовность')], when=now)
        self.board = Board(config)
        self.board.refresh(now)
        self.board.opened = True
        self.board.history_done = True
        self.board.intervals = [
            dict(id=3, status='ok', reason_code='file_present',
                 first_checked_at='2026-12-31T08:30:00Z', last_checked_at='2026-12-31T08:30:00Z'),
            dict(id=2, status='fail', reason_code='timeout',
                 first_checked_at='2026-12-28T23:40:00Z', last_checked_at='2026-12-29T00:25:00Z'),
            dict(id=1, status='unknown', reason_code='execution_error',
                 first_checked_at='2025-07-19T18:00:00Z', last_checked_at='2025-07-19T20:00:00Z'),
        ]
        utc = patch('watch_dog.visual.display_time', lambda value, zone: value.astimezone(timezone.utc))
        utc.start()
        self.addCleanup(utc.stop)

    def test_long_dates_keep_results_and_selected_range(self):
        for width in (80, 60, 48, 40, 32, 80):
            with self.subTest(width=width):
                self.board.row = 2
                lines = self.board.lines(24, width)
                chosen = next(line for line in lines if line.startswith('> '))
                self.assertIn('unknown', chosen)
                self.assertIn('execution_error', chosen)
                screen = '\n'.join(lines)
                self.assertIn('19.07.2025 18:00', screen)
                self.assertIn('20:00', screen)
                self.assertIn('timeout', screen)
                self.assertIn('file_present', screen)
                self.board.handle('up')
                screen = '\n'.join(self.board.lines(24, width))
                self.assertIn('28.12 23:40', screen)
                self.assertIn('29.12 00:25', screen)
                self.assertNotIn('08:30:00-08:30:00', screen)

    def test_short_reason_stays_visible_beside_longer_reasons(self):
        self.board.row = 1
        lines = self.board.lines(24, 24)
        chosen = next(line for line in lines if line.startswith('> '))
        self.assertIn('fail', chosen)
        self.assertIn('timeout', chosen)
        self.assertIn('28.12 23:40-29.12 00:25', lines)

    def test_old_or_invalid_intervals_do_not_create_times(self):
        self.assertEqual(clock_text(None), '')
        for bad in (None, '', 'not-a-stamp', 0):
            self.board.intervals[2]['first_checked_at'] = bad
            text = '\n'.join(self.board.lines(24, 80))
            self.assertNotIn('18:00', text)
            self.assertIn('19.07.2025 20:00', text)
        del self.board.intervals[2]['last_checked_at']
        text = '\n'.join(self.board.lines(24, 80))
        self.assertNotIn('19.07.2025', text)
        self.assertIn('execution_error', text)
