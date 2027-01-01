"""Visual needs journal history: the list keeps only the latest Core snapshot.

Rare events covered here: hourly timeouts, a sleep or restart gap, a status
change right after sleep, a timezone shift, and a backwards clock step.
"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult
from watch_dog.reader import read_history, read_snapshot
from watch_dog.visual import Board, clock_text, duration_lines, duration_text


UTC = timezone.utc
HOUR = 3600
VLAT = timezone(timedelta(hours=10))
START = datetime(2026, 12, 30, 0, 0, tzinfo=UTC)


def hourly_spec():
    return CheckSpec(
        'hourly', 'disk', True, HOUR, None, 'hourly-def', {},
        interval_seconds=HOUR, interval_explicit=True,
    )


def hourly_config(path):
    return Config('demo', path, HOUR, HOUR * 2, (hourly_spec(),))


def write_journal(path, rows, cfg=None):
    cfg = cfg or hourly_config(path)
    journal = Journal(cfg)
    try:
        for at, status, reason, duration in rows:
            journal.record(cfg.checks[0], ProbeResult(status, reason, ''), at, duration)
    finally:
        journal.close()
    return cfg


def open_board(cfg, now):
    board = Board(cfg)
    board.refresh(now)
    board.opened = True
    return board


def screen_text(board, rows=24, cols=100):
    return '\n'.join(str(line) for line in board.lines(rows, cols))


class HistProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_list_hides_a_recovered_hourly_timeout_history_keeps_it(self):
        path = self.root / 'hourly.db'
        timeout_at = START + timedelta(hours=10)
        recovered = timeout_at + timedelta(hours=1)
        cfg = write_journal(path, [
            (START + timedelta(hours=8), 'ok', 'space_ok', 12),
            (START + timedelta(hours=9), 'ok', 'space_ok', 11),
            (timeout_at, 'fail', 'timeout', HOUR * 1000),
            (recovered, 'ok', 'space_ok', 15),
        ])
        now = recovered + timedelta(minutes=5)
        snap = read_snapshot(cfg, now)
        last = snap['checks'][0]['last_result']
        self.assertEqual(last['status'], 'ok')
        self.assertEqual(last['reason_code'], 'space_ok')

        board = Board(cfg)
        board.refresh(now)
        listed = screen_text(board)
        self.assertIn('hourly', listed)
        self.assertIn('ok', listed)
        self.assertNotIn('timeout', listed)
        self.assertNotIn('fail', listed)

        board.opened = True
        detail = screen_text(board)
        self.assertIn('history', detail)
        self.assertIn('timeout', detail)
        self.assertIn('fail', detail)
        history = read_history(path, 'hourly')['intervals']
        timeout_row = next(row for row in history if row['reason_code'] == 'timeout')
        self.assertEqual(timeout_row['duration_ms'], HOUR * 1000)
        self.assertEqual(duration_text(timeout_row['duration_ms']), '3600 s')
        self.assertIn(clock_text(timeout_row['last_checked_at'], now), detail)

    def test_hourly_timeouts_merge_and_history_keeps_the_fail_row(self):
        path = self.root / 'hourly-merge.db'
        first_fail = START + timedelta(hours=10)
        last_fail = first_fail + timedelta(hours=2)
        recovered = last_fail + timedelta(hours=1)
        cfg = write_journal(path, [
            (START + timedelta(hours=9), 'ok', 'space_ok', 10),
            (first_fail, 'fail', 'timeout', HOUR * 1000),
            (first_fail + timedelta(hours=1), 'fail', 'timeout', HOUR * 1000),
            (last_fail, 'fail', 'timeout', HOUR * 1000),
            (recovered, 'ok', 'space_ok', 14),
        ])
        history = read_history(path, 'hourly')['intervals']
        fails = [row for row in history if row['status'] == 'fail']
        self.assertEqual(len(fails), 1)
        self.assertEqual(fails[0]['samples_count'], 3)
        self.assertEqual(fails[0]['first_checked_at'][:13], '2026-12-30T10')
        self.assertEqual(fails[0]['last_checked_at'][:13], '2026-12-30T12')

        now = recovered + timedelta(minutes=1)
        board = open_board(cfg, now)
        detail = screen_text(board)
        self.assertIn('timeout', detail)
        self.assertIn('fail', detail)
        first_clock = clock_text(fails[0]['first_checked_at'], now)
        last_clock = clock_text(fails[0]['last_checked_at'], now)
        self.assertIn(first_clock, detail)
        self.assertIn(last_clock, detail)
        self.assertIn(f'{first_clock}-{last_clock}', detail)
        listed = Board(cfg)
        listed.refresh(now)
        self.assertNotIn('timeout', screen_text(listed))

        current = write_journal(self.root / 'hourly-now.db', [
            (START + timedelta(hours=9), 'ok', 'space_ok', 10),
            (first_fail, 'fail', 'timeout', HOUR * 1000),
            (first_fail + timedelta(hours=1), 'fail', 'timeout', HOUR * 1000),
            (last_fail, 'fail', 'timeout', HOUR * 1000),
        ])
        live = open_board(current, last_fail + timedelta(minutes=1))
        live_text = screen_text(live)
        self.assertIn('3 probes', live_text)
        self.assertIn('3600 s', live_text)
        self.assertIn(clock_text(first_fail.isoformat().replace('+00:00', 'Z'), last_fail + timedelta(minutes=1)), live_text)

    def test_sleep_and_restart_gap_stays_visible_on_the_opened_check(self):
        path = self.root / 'sleep.db'
        paused = START + timedelta(hours=2)
        woke = paused + timedelta(hours=3)
        cfg = write_journal(path, [
            (paused, 'ok', 'space_ok', 9),
            (woke, 'ok', 'space_ok', 11),
        ])
        history = read_history(path, 'hourly')['intervals']
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['max_gap_ms'], 3 * HOUR * 1000)

        now = woke + timedelta(minutes=2)
        board = open_board(cfg, now)
        detail = screen_text(board)
        self.assertIn('gap', detail)
        self.assertIn('10800 s', detail)
        self.assertIn(clock_text(paused.isoformat().replace('+00:00', 'Z'), now), detail)
        self.assertIn(clock_text(woke.isoformat().replace('+00:00', 'Z'), now), detail)

        journal = Journal(cfg)
        try:
            journal.record(cfg.checks[0], ProbeResult('ok', 'space_ok', ''), woke + timedelta(hours=1), 10)
        finally:
            journal.close()
        later = open_board(cfg, woke + timedelta(hours=1, minutes=2))
        after = screen_text(later)
        self.assertIn(clock_text(paused.isoformat().replace('+00:00', 'Z'), woke + timedelta(hours=1, minutes=2)), after)
        self.assertIn('gap', after)

    def test_status_change_right_after_sleep_keeps_fail_and_gap(self):
        path = self.root / 'sleep-fail.db'
        paused = START + timedelta(hours=1)
        woke = paused + timedelta(hours=3)
        cfg = write_journal(path, [
            (paused, 'ok', 'space_ok', 8),
            (woke, 'fail', 'timeout', HOUR * 1000),
        ])
        now = woke + timedelta(minutes=3)
        snap = read_snapshot(cfg, now)
        last = snap['checks'][0]['last_result']
        self.assertEqual(last['status'], 'fail')
        self.assertEqual(last['max_gap_ms'], 3 * HOUR * 1000)

        board = open_board(cfg, now)
        detail = screen_text(board)
        self.assertIn('fail', detail)
        self.assertIn('timeout', detail)
        self.assertIn('gap', detail)
        self.assertIn('10800 s', detail)
        self.assertIn('3600 s', detail)
        history_rows = [line for line in detail.splitlines() if 'timeout' in line or 'space_ok' in line]
        self.assertTrue(any('fail' in line and 'timeout' in line for line in history_rows))
        self.assertTrue(any('ok' in line and 'space_ok' in line for line in history_rows))

        journal = Journal(cfg)
        try:
            journal.record(cfg.checks[0], ProbeResult('ok', 'space_ok', ''), woke + timedelta(hours=1), 12)
        finally:
            journal.close()
        recovered_at = woke + timedelta(hours=1, minutes=2)
        recovered = screen_text(open_board(cfg, recovered_at))
        self.assertIn('timeout', recovered)
        self.assertIn('fail', recovered)
        self.assertIn(clock_text(paused.isoformat().replace('+00:00', 'Z'), recovered_at), recovered)
        self.assertIn(clock_text(woke.isoformat().replace('+00:00', 'Z'), recovered_at), recovered)
        self.assertIn('3600 s', recovered)

    def test_timezone_shift_changes_local_history_clocks(self):
        stamp = '2026-12-30T16:00:00.000000Z'
        now = datetime(2026, 12, 31, 4, 0, tzinfo=UTC)
        east = clock_text(stamp, now, VLAT)
        utc = clock_text(stamp, now, UTC)
        self.assertEqual(east, '02:00:00')
        self.assertEqual(utc, '30.12 16:00')
        self.assertNotEqual(east, utc)

        path = self.root / 'zone.db'
        observed = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)
        cfg = write_journal(path, [(observed, 'fail', 'timeout', HOUR * 1000)])
        board = open_board(cfg, now)

        def local_east(moment, _zone):
            return moment.astimezone(VLAT)

        def local_utc(moment, _zone):
            return moment.astimezone(UTC)

        with patch('watch_dog.visual.display_time', local_east):
            east_screen = screen_text(board)
        with patch('watch_dog.visual.display_time', local_utc):
            utc_screen = screen_text(board)
        self.assertIn('02:00:00', east_screen)
        self.assertIn('timeout', east_screen)
        self.assertIn('30.12 16:00', utc_screen)
        self.assertIn('timeout', utc_screen)
        self.assertNotIn('02:00:00', utc_screen)

    def test_dst_fold_keeps_both_hourly_rows_even_when_local_clocks_match(self):
        zone = ZoneInfo('America/New_York')
        first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
        second = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
        now = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
        self.assertEqual(clock_text(first.isoformat().replace('+00:00', 'Z'), now, zone), '01:30:00')
        self.assertEqual(clock_text(second.isoformat().replace('+00:00', 'Z'), now, zone), '01:30:00')

        path = self.root / 'fold.db'
        cfg = write_journal(path, [
            (first, 'ok', 'space_ok', 10),
            (second, 'fail', 'timeout', HOUR * 1000),
        ])
        board = open_board(cfg, now)

        def local_ny(moment, _zone):
            return moment.astimezone(zone)

        with patch('watch_dog.visual.display_time', local_ny):
            detail = screen_text(board)
        self.assertEqual(detail.count('01:30:00'), 2)
        self.assertIn('timeout', detail)
        self.assertIn('space_ok', detail)
        history = read_history(path, 'hourly')['intervals']
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['reason_code'], 'timeout')
        self.assertEqual(history[1]['reason_code'], 'space_ok')

    def test_clock_set_back_is_a_new_row_and_not_shown_as_a_gap(self):
        path = self.root / 'rewind.db'
        later = START + timedelta(hours=14)
        rewound = later - timedelta(minutes=30)
        cfg = write_journal(path, [
            (later, 'ok', 'space_ok', 10),
            (rewound, 'ok', 'space_ok', 11),
        ])
        history = read_history(path, 'hourly')['intervals']
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['clock_reversed'], 1)
        self.assertIsNone(history[0]['max_gap_ms'])
        self.assertIsNone(history[0]['gap_deviation'])

        now = rewound + timedelta(minutes=2)
        snap = read_snapshot(cfg, now)
        self.assertEqual(snap['checks'][0]['last_result']['clock_reversed'], 1)
        self.assertEqual(snap['checks'][0]['observation_state'], 'fresh')

        board = open_board(cfg, now)
        detail = screen_text(board)
        self.assertNotIn('gap', detail)
        self.assertIn(clock_text(later.isoformat().replace('+00:00', 'Z'), now), detail)
        self.assertIn(clock_text(rewound.isoformat().replace('+00:00', 'Z'), now), detail)
        self.assertIn('1 probe', detail)
        clocks = [clock_text(row['last_checked_at'], now) for row in history]
        self.assertEqual(clocks[0], clock_text(rewound.isoformat().replace('+00:00', 'Z'), now))
        self.assertEqual(clocks[1], clock_text(later.isoformat().replace('+00:00', 'Z'), now))
        self.assertLess(clocks[0], clocks[1])

        listed = Board(cfg)
        listed.refresh(now)
        shown = screen_text(listed)
        self.assertIn('fresh', shown)
        self.assertNotIn('clock_invalid', shown)

    def test_clock_set_back_then_status_change_keeps_the_fail_in_history(self):
        path = self.root / 'rewind-fail.db'
        later = START + timedelta(hours=16)
        rewound = later - timedelta(hours=1)
        recovered = rewound + timedelta(hours=1)
        cfg = write_journal(path, [
            (later, 'ok', 'space_ok', 10),
            (rewound, 'fail', 'timeout', HOUR * 1000),
            (recovered, 'ok', 'space_ok', 12),
        ])
        now = recovered + timedelta(minutes=1)
        history = read_history(path, 'hourly')['intervals']
        self.assertEqual([row['status'] for row in history], ['ok', 'fail', 'ok'])
        self.assertEqual(history[1]['clock_reversed'], 1)
        self.assertIsNone(history[1]['max_gap_ms'])

        listed = Board(cfg)
        listed.refresh(now)
        self.assertNotIn('timeout', screen_text(listed))

        detail = screen_text(open_board(cfg, now))
        self.assertIn('timeout', detail)
        self.assertIn('fail', detail)
        self.assertNotIn('gap', detail.split('history', 1)[-1])
        fail_gap = ' '.join(str(line) for line in duration_lines(history[1]))
        self.assertNotIn('gap', fail_gap)


if __name__ == '__main__':
    unittest.main()
