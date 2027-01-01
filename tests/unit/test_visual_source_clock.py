"""Core Visual clocks: UTC source/read times, full clock_invalid, past ok is not green."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import read_snapshot
from watch_dog.visual import (
    Board, CursesScreen, display_width, line_colors, source_clock_lines, utc_text,
)


UTC = timezone.utc
NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
OBSERVED = datetime(2026, 6, 15, 21, 59, 50, tzinfo=timezone(timedelta(hours=10)))
COLLECTED = NOW - timedelta(seconds=5)


def command_spec(name='adapter', max_age=30):
    return CheckSpec(
        name, 'command', True, 5, None, name + '-def',
        {'argv': ['python', '-c', 'pass'], 'cwd': '.', 'max_age_seconds': max_age},
    )


def disk_spec(name='disk'):
    return CheckSpec(name, 'disk', True, 5, None, name + '-def', {'path': '.'})


def config_for(path, checks):
    return Config('clockui', path, 60, 120, tuple(checks))


def write_command(path, *, observed, collected, status='ok', reason='ready', detail='live', gap=False):
    check = command_spec()
    cfg = config_for(path, (check,))
    journal = Journal(cfg)
    try:
        if gap:
            journal.record(
                check, ProbeResult(status, reason, detail, observed_at=stamp(observed)),
                collected - timedelta(seconds=8), 4,
            )
        journal.record(
            check, ProbeResult(status, reason, detail, observed_at=stamp(observed)),
            collected, 5,
        )
    finally:
        journal.close()
    return cfg


def write_disk(path, when, status='ok', reason='space_ok'):
    check = disk_spec()
    cfg = config_for(path, (check,))
    journal = Journal(cfg)
    try:
        journal.record(check, ProbeResult(status, reason, 'free'), when, 4)
        journal.record(check, ProbeResult(status, reason, 'free'), when + timedelta(seconds=6), 5)
    finally:
        journal.close()
    return cfg


def shown(board, rows, cols):
    return board.lines(rows, cols)


def text_of(lines):
    return '\n'.join(str(line) for line in lines)


def history_rows(lines):
    rows = []
    for line in lines:
        text = str(line)
        if text.startswith(('> ', '  ')) and ':' in text and any(
                token in text for token in ('ok', 'fail', 'warn', 'unknown')):
            if 'status' in text and 'reason' in text:
                continue
            rows.append(text)
    return rows


def draw_attrs(line):
    calls = []

    class Window:
        def keypad(self, _on):
            return None

        def addnstr(self, _y, _x, text, _n, attr=0):
            calls.append((text, attr))

    screen = CursesScreen(Window(), type('Curses', (), {'error': Exception})())
    screen.colors = {
        'ok': 7, 'fresh': 5, 'stale': 3, 'clock_invalid': 4, 'gray': 9, 'green': 7,
    }
    screen.bar = 0
    screen._draw_line(0, line)
    return calls


def token_attrs(calls, word):
    found = []
    for text, attr in calls:
        if word in text:
            found.append(attr)
    return found


class VisualSourceClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_detail_shows_utc_source_and_read_times_with_labels(self):
        path = self.root / 'fresh.sqlite3'
        cfg = write_command(path, observed=OBSERVED, collected=COLLECTED, gap=True)
        item = read_snapshot(cfg, NOW)['checks'][0]
        self.assertEqual(item['observation_state'], 'fresh')
        self.assertEqual(item['last_result']['observed_at'], stamp(OBSERVED))
        self.assertEqual(item['last_result']['collected_at'], item['last_result']['last_checked_at'])
        board = Board(cfg)
        board.refresh(NOW)
        board.opened = True
        lines = shown(board, 24, 80)
        text = text_of(lines)
        self.assertIn('observed_at 2026-06-15T11:59:50Z', text)
        self.assertIn('collected_at 2026-06-15T11:59:55Z', text)
        self.assertNotIn('+10:00', text)
        self.assertNotIn('21:59:50', text)
        self.assertIn('history', text)
        self.assertTrue(history_rows(lines))
        self.assertIn('gap', text)
        self.assertTrue(all(display_width(line) < 80 for line in lines))
        self.assertEqual(len(lines), 24)
        self.assertNotIn('\x1b', text)

    def test_clock_line_does_not_drop_history_rows_at_80x24(self):
        path = self.root / 'history.sqlite3'
        check = command_spec()
        cfg = config_for(path, (check,))
        journal = Journal(cfg)
        try:
            start = NOW - timedelta(seconds=40)
            for index in range(8):
                status = 'fail' if index == 3 else 'ok'
                reason = 'timeout' if index == 3 else 'ready'
                journal.record(
                    check,
                    ProbeResult(status, reason, 'live', observed_at=stamp(start + timedelta(seconds=index))),
                    start + timedelta(seconds=index),
                    4,
                )
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh(NOW)
        board.opened = True
        with_clock = shown(board, 24, 80)
        self.assertIn('observed_at', text_of(with_clock))
        clock_history = history_rows(with_clock)
        self.assertGreaterEqual(len(clock_history), 2)
        self.assertIn('timeout', text_of(with_clock))
        plain_path = self.root / 'plain.sqlite3'
        plain_check = CheckSpec(
            'adapter', 'command', True, 5, None, 'plain-def',
            {'argv': ['python', '-c', 'pass'], 'cwd': '.'},
        )
        plain_cfg = config_for(plain_path, (plain_check,))
        journal = Journal(plain_cfg)
        try:
            start = NOW - timedelta(seconds=40)
            for index in range(8):
                status = 'fail' if index == 3 else 'ok'
                reason = 'timeout' if index == 3 else 'ready'
                journal.record(plain_check, ProbeResult(status, reason, 'live'), start + timedelta(seconds=index), 4)
        finally:
            journal.close()
        plain = Board(plain_cfg)
        plain.refresh(NOW)
        plain.opened = True
        without = shown(plain, 24, 80)
        self.assertNotIn('observed_at', text_of(without))
        self.assertEqual(len(history_rows(without)), len(clock_history))

    def test_last_checked_at_is_the_read_label_when_collected_at_is_absent(self):
        lines = source_clock_lines({
            'observed_at': '2026-06-15T11:59:50Z',
            'last_checked_at': '2026-06-15T11:59:55Z',
        }, 79)
        text = '\n'.join(lines)
        self.assertIn('observed_at 2026-06-15T11:59:50Z', text)
        self.assertIn('last_checked_at 2026-06-15T11:59:55Z', text)
        self.assertNotIn('collected_at', text)

    def test_narrow_detail_keeps_both_utc_labels_and_current_state(self):
        path = self.root / 'narrow.sqlite3'
        cfg = write_command(
            path, observed=NOW - timedelta(seconds=90), collected=COLLECTED, gap=True)
        board = Board(cfg)
        board.refresh(NOW)
        board.opened = True
        lines = shown(board, 12, 40)
        text = text_of(lines)
        self.assertEqual(len(lines), 12)
        self.assertTrue(all(display_width(line) < 40 for line in lines))
        self.assertIn('stale', text)
        self.assertIn('ok', text)
        self.assertIn('observed_at', text)
        self.assertTrue('collected_at' in text or 'last_checked_at' in text)
        self.assertIn('2026-06-15T11:58:30Z', text)
        self.assertIn('duration', text)
        self.assertIn('now', text)
        self.assertNotIn('\x1b', text)
        self.assertTrue(lines[-1])

    def test_list_shows_full_clock_invalid_at_standard_size(self):
        path = self.root / 'future.sqlite3'
        cfg = write_disk(path, NOW + timedelta(minutes=10))
        item = read_snapshot(cfg, NOW)['checks'][0]
        self.assertEqual(item['observation_state'], 'clock_invalid')
        board = Board(cfg)
        board.refresh(NOW)
        lines = shown(board, 24, 80)
        listed = text_of(lines)
        self.assertIn('clock_invalid', listed)
        self.assertNotIn('clock_inval…', listed)
        self.assertNotIn('clock_inval...', listed)
        row = next(line for line in lines if 'disk' in str(line) and 'clock_invalid' in str(line))
        self.assertIn('clock_invalid', str(row))
        self.assertNotIn('…', str(row).split('clock_invalid')[0][-1:] + 'clock_invalid')
        board.opened = True
        detail = text_of(shown(board, 24, 80))
        self.assertIn('clock_invalid', detail)
        self.assertIn('ok', detail)

    def test_stale_and_clock_invalid_past_ok_are_not_green(self):
        stale_cfg = write_command(
            self.root / 'stale.sqlite3',
            observed=NOW - timedelta(seconds=90), collected=COLLECTED)
        stale = Board(stale_cfg)
        stale.refresh(NOW)
        listed = shown(stale, 24, 80)
        listed_text = text_of(listed)
        self.assertIn('stale', listed_text)
        self.assertIn('ok', listed_text)
        stale_row = next(line for line in listed if 'stale' in str(line) and 'ok' in str(line))
        self.assertNotIn('ok', [token for _s, _e, token in line_colors(stale_row)])
        self.assertIn('gray', [token for _s, _e, token in line_colors(stale_row)])
        colors = token_attrs(draw_attrs(stale_row), 'ok')
        self.assertTrue(colors)
        self.assertNotIn(7, colors)
        stale.opened = True
        detail = shown(stale, 24, 80)
        summary = next(line for line in detail if 'stale' in str(line))
        self.assertIn('ok', str(summary))
        self.assertNotIn(7, token_attrs(draw_attrs(summary), 'ok'))

        future_cfg = write_command(
            self.root / 'ahead.sqlite3',
            observed=NOW + timedelta(seconds=8), collected=NOW)
        future = Board(future_cfg)
        future.refresh(NOW)
        future_list = shown(future, 24, 80)
        self.assertIn('clock_invalid', text_of(future_list))
        invalid_row = next(
            line for line in future_list if 'clock_invalid' in str(line) and 'ok' in str(line))
        self.assertNotIn(7, token_attrs(draw_attrs(invalid_row), 'ok'))
        future.opened = True
        invalid_detail = shown(future, 24, 80)
        invalid_summary = next(line for line in invalid_detail if 'clock_invalid' in str(line))
        self.assertIn('ok', str(invalid_summary))
        self.assertNotIn(7, token_attrs(draw_attrs(invalid_summary), 'ok'))

    def test_fresh_ok_stays_green(self):
        cfg = write_command(
            self.root / 'live.sqlite3', observed=NOW - timedelta(seconds=8), collected=COLLECTED)
        board = Board(cfg)
        board.refresh(NOW)
        listed = shown(board, 24, 80)
        row = next(line for line in listed if 'fresh' in str(line) and 'ok' in str(line))
        self.assertIn('ok', [token for _s, _e, token in line_colors(row)])
        self.assertIn(7, token_attrs(draw_attrs(row), 'ok'))

    def test_name_does_not_decide_freshness(self):
        from watch_dog.visual import table_line
        row = table_line({'check': 'stale', 'state': 'fresh', 'status': 'ok'}, 80, False)
        self.assertIn('ok', [token for _, _, token in line_colors(row)])

    def test_panned_stale_ok_is_not_green_after_state_leaves_the_window(self):
        cfg = write_command(
            self.root / 'pan.sqlite3',
            observed=NOW - timedelta(seconds=90), collected=COLLECTED)
        board = Board(cfg)
        board.refresh(NOW)
        board.lines(24, 40)
        seen = None
        for _ in range(8):
            lines = shown(board, 24, 40)
            row = next((line for line in lines if str(line).startswith(('> ', '  adapter')) or 'ok' in str(line)), None)
            selected = next((line for line in lines if getattr(line, 'marked', False)), None)
            if selected is not None and 'ok' in str(selected) and 'stale' not in str(selected):
                seen = selected
                break
            board.handle('right')
        self.assertIsNotNone(seen)
        self.assertNotIn(7, token_attrs(draw_attrs(seen), 'ok'))

    def test_small_terminals_stay_safe_and_keep_work_state(self):
        cfg = write_command(
            self.root / 'small.sqlite3',
            observed=NOW - timedelta(seconds=90), collected=COLLECTED, gap=True)
        board = Board(cfg)
        board.refresh(NOW)
        for rows, cols, opened in ((24, 80, False), (24, 80, True), (12, 40, False), (12, 40, True)):
            with self.subTest(rows=rows, cols=cols, opened=opened):
                board.opened = opened
                lines = shown(board, rows, cols)
                text = text_of(lines)
                self.assertEqual(len(lines), rows)
                self.assertTrue(all(display_width(line) < cols for line in lines))
                self.assertNotIn('\x1b', text)
                self.assertNotIn('\n', ''.join(str(line) for line in lines))
                self.assertIn('stale', text)
                if opened:
                    self.assertIn('ok', text)
                    self.assertTrue('gap' in text or 'history' in text or 'Window is too small' in text)
                board.handle('down')
                board.handle('up')
                if not opened:
                    board.handle('right')
                    board.handle('left')

    def test_hostile_observed_at_is_sanitized_and_does_not_crash(self):
        self.assertEqual(utc_text('2026-06-15T11:58:00Z'), '2026-06-15T11:58:00Z')
        dirty = utc_text('not-a-stamp\x1b[31mred\nnext')
        self.assertNotIn('\x1b', dirty)
        self.assertNotIn('\n', dirty)
        self.assertIn('red', dirty)
        path = self.root / 'dirty.sqlite3'
        cfg = write_command(path, observed=OBSERVED, collected=COLLECTED)
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                'UPDATE intervals SET observed_at=? WHERE check_id=?',
                ('broken\x1b[31mclock\n', 'adapter'),
            )
            conn.commit()
        finally:
            conn.close()
        board = Board(cfg)
        board.refresh(NOW)
        board.opened = True
        text = text_of(shown(board, 24, 80))
        self.assertNotIn('\x1b', text)
        self.assertIn('clock_invalid', text)
        self.assertIn('ok', text)
        self.assertIn('observed_at', text)


if __name__ == '__main__':
    unittest.main()
