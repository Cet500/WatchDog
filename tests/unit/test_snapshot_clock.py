"""Boundary timestamps that overflow datetime conversion stay clock_invalid.

A substituted last_checked_at at the edge of the calendar must not crash
read_snapshot or Visual. A neighbouring check with a normal stamp stays valid.
"""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult
from watch_dog.reader import read_snapshot
from watch_dog.visual import Board, clock_text


UTC = timezone.utc
EAST = timezone(timedelta(hours=10))
WEST = timezone(timedelta(hours=-5))
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
EDGE_STAMPS = (
    '0001-01-01T00:00:00+10:00',
    '9999-12-31T23:59:59-05:00',
)
UTC_EDGE_STAMPS = (
    '0001-01-01T00:00:00Z',
    '9999-12-31T23:59:59Z',
)


def spec(name):
    return CheckSpec(name, 'disk', True, 5, None, name + '-def', {'path': '.'})


def write_pair(path):
    checks = (spec('edge'), spec('good'))
    cfg = Config('demo', path, 300, 600, checks)
    journal = Journal(cfg)
    try:
        for item in checks:
            journal.record(item, ProbeResult('ok', 'space_ok', 'free'), NOW, 4)
    finally:
        journal.close()
    return cfg


def substitute_last_checked(path, check_id, stamp):
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            'UPDATE intervals SET last_checked_at=? WHERE check_id=?',
            (stamp, check_id),
        )
        conn.commit()
    finally:
        conn.close()


class BoundaryClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def journal_with_edge(self, stamp):
        safe = stamp.replace(':', '').replace('+', 'p').replace('-', 'm')
        path = self.root / f'history-{safe}.sqlite3'
        cfg = write_pair(path)
        substitute_last_checked(path, 'edge', stamp)
        return cfg

    def test_offset_edge_marks_only_that_check_clock_invalid(self):
        for stamp in EDGE_STAMPS:
            with self.subTest(stamp=stamp):
                cfg = self.journal_with_edge(stamp)
                snapshot = read_snapshot(cfg, NOW)
                found = {item['check_id']: item for item in snapshot['checks']}
                self.assertEqual(snapshot['journal_state'], 'ready')
                self.assertEqual(found['edge']['observation_state'], 'clock_invalid')
                self.assertEqual(found['edge']['last_result']['last_checked_at'], stamp)
                self.assertEqual(found['good']['observation_state'], 'fresh')
                self.assertEqual(found['good']['last_result']['status'], 'ok')

    def test_visual_survives_edge_stamps_local_zones_and_none_dates(self):
        now = NOW
        for stamp in EDGE_STAMPS:
            with self.subTest(stamp=stamp):
                self.assertEqual(clock_text(stamp, now, EAST), '')
                self.assertEqual(clock_text(stamp, now, WEST), '')
                self.assertEqual(clock_text(stamp, now, None), '')
                cfg = self.journal_with_edge(stamp)
                board = Board(cfg)
                board.refresh(now)
                listed = '\n'.join(board.lines(24, 80))
                self.assertIn('clock_inval', listed)
                self.assertIn('fresh', listed)
                board.opened = True
                detail = '\n'.join(board.lines(24, 80))
                self.assertIn('clock_invalid', detail)
                self.assertIn('ok', detail)
        for stamp in UTC_EDGE_STAMPS:
            with self.subTest(utc=stamp):
                for zone in (EAST, WEST, None):
                    shown = clock_text(stamp, now, zone)
                    self.assertIsInstance(shown, str)
        self.assertEqual(clock_text(None, now, EAST), '')
        self.assertEqual(clock_text(None, now, None), '')

    def test_missing_snapshot_clock_keeps_stale_history_visible(self):
        cfg = write_pair(self.root / 'old.sqlite3')
        for value in (None, '', 'not-a-stamp', EDGE_STAMPS[0]):
            with self.subTest(generated=value):
                board = Board(cfg)
                board.refresh(NOW + timedelta(hours=4))
                board.snapshot['generated_at'] = value
                for opened in (True, False):
                    board.opened = opened
                    text = '\n'.join(board.lines(24, 80))
                    self.assertIn('stale', text)
                    self.assertNotIn('fresh', text)


if __name__ == '__main__':
    unittest.main()
