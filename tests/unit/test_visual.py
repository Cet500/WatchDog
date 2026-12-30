"""Visual reads the public journal and never becomes a second observer."""
import io
import os
import re
import signal
import sys
import threading
import time
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest

from watch_dog.config import CheckSpec, Config, load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, utc_now
from watch_dog.reader import read_history, read_snapshot
from watch_dog.terminal_output import WindowsOutput
from watch_dog.visual import (
    Board, CursesScreen, COLUMNS, Painted, byte_text, clip, clock_text, display_width, duration_text, format_history, history_header, human_detail, line_colors, load_bar, load_colors, ms_text, slice_width, table_line, table_offsets,
    run_visual, terminal_main, translate_key,
)


class ScriptedScreen:
    def __init__(self, keys, rows=24, cols=80, on_key=None):
        self.keys = list(keys)
        self.rows = rows
        self.cols = cols
        self.on_key = on_key
        self.frames = []
        self.timeouts = []
        self.closed = False

    def size(self):
        return self.rows, self.cols

    def draw(self, lines, caret=None):
        self.frames.append(list(lines))

    def get_key(self, timeout, mode=None):
        self.timeouts.append(timeout)
        if self.on_key:
            self.on_key(self)
        if not self.keys:
            return 'quit'
        return self.keys.pop(0)

    def close(self):
        self.closed = True

    def text(self, index=-1):
        return '\n'.join(self.frames[index])


def spec(name='web'):
    return CheckSpec(name, 'http', True, 5, None, name + '-def', {})


def config_for(path, checks):
    return Config('demo', path, 300, 600, tuple(checks))


def write_rows(path, rows, checks=None, when=None):
    checks = checks or (spec(),)
    cfg = config_for(path, checks)
    journal = Journal(cfg)
    try:
        start = when or (utc_now() - timedelta(seconds=len(rows) + 5))
        for index, (status, reason, detail) in enumerate(rows):
            target = checks[0] if len(checks) == 1 else checks[index % len(checks)]
            journal.record(target, ProbeResult(status, reason, detail), start + timedelta(seconds=index), 10 + index)
    finally:
        journal.close()
    return cfg


class KeyTests(unittest.TestCase):
    def test_arrows_enter_and_escape_are_the_controls(self):
        curses = type('Curses', (), {
            'KEY_UP': 259, 'KEY_DOWN': 258, 'KEY_LEFT': 260, 'KEY_RIGHT': 261, 'KEY_ENTER': 343,
            'KEY_BACKSPACE': 263, 'KEY_PPAGE': 339, 'KEY_NPAGE': 338, 'KEY_RESIZE': 410,
            'KEY_A2': 450, 'KEY_C2': 456, 'KEY_B1': 452, 'KEY_B3': 454, 'KEY_A3': 451, 'KEY_C3': 457,
        })
        self.assertEqual(translate_key(curses, curses.KEY_UP), 'up')
        self.assertEqual(translate_key(curses, curses.KEY_DOWN), 'down')
        self.assertEqual(translate_key(curses, curses.KEY_A2), 'up')
        self.assertEqual(translate_key(curses, curses.KEY_C2), 'down')
        self.assertEqual(translate_key(curses, curses.KEY_B1), 'left')
        self.assertEqual(translate_key(curses, curses.KEY_B3), 'right')
        self.assertEqual(translate_key(curses, curses.KEY_A3), 'pageup')
        self.assertEqual(translate_key(curses, curses.KEY_C3), 'pagedown')
        self.assertIsNone(translate_key(curses, 1081))
        self.assertEqual(translate_key(curses, curses.KEY_ENTER), 'enter')
        self.assertEqual(translate_key(curses, ord(' ')), 'enter')
        self.assertEqual(translate_key(curses, 10), 'enter')
        self.assertEqual(translate_key(curses, curses.KEY_LEFT), 'left')
        self.assertEqual(translate_key(curses, curses.KEY_RIGHT), 'right')
        self.assertEqual(translate_key(curses, curses.KEY_BACKSPACE), 'back')
        self.assertEqual(translate_key(curses, ord('q')), 'quit')
        self.assertEqual(translate_key(curses, ord('m')), 'metrics')
        self.assertEqual(translate_key(curses, ord('M')), 'metrics')
        self.assertEqual(translate_key(curses, ord('p')), 'processes')
        self.assertEqual(translate_key(curses, ord('P')), 'processes')
        self.assertEqual(translate_key(curses, 9), 'tab')
        self.assertEqual(translate_key(curses, ord('+')), 'zoom-in')
        self.assertEqual(translate_key(curses, ord('-')), 'zoom-out')
        self.assertEqual(translate_key(curses, ord('f')), 'find')
        self.assertEqual(translate_key(curses, ord('F')), 'find')
        self.assertEqual(translate_key(curses, ord('q'), 'find'), ('text', 'q'))
        self.assertEqual(translate_key(curses, ord('m'), 'find'), ('text', 'm'))
        self.assertEqual(translate_key(curses, ord('p'), 'find'), ('text', 'p'))
        self.assertEqual(translate_key(curses, ord('f'), 'find'), ('text', 'f'))
        self.assertEqual(translate_key(curses, ord(' '), 'find'), ('text', ' '))
        self.assertEqual(translate_key(curses, 10, 'find'), 'enter')
        self.assertEqual(translate_key(curses, 127, 'find'), 'backspace')
        self.assertEqual(translate_key(curses, 8, 'find'), 'backspace')
        self.assertEqual(translate_key(curses, 8), 'back')
        self.assertIsNone(translate_key(curses, ord('j')))
        self.assertIsNone(translate_key(curses, ord('k')))
        self.assertEqual(self.screen(curses, [ord('q')]).get_key(2, 'find'), ('text', 'q'))
        self.assertEqual(self.screen(curses, [ord('m')]).get_key(2, 'find'), ('text', 'm'))
        self.assertEqual(self.screen(curses, [ord('p')]).get_key(2, 'find'), ('text', 'p'))
        self.assertEqual(self.screen(curses, [ord('f')]).get_key(2, 'find'), ('text', 'f'))
        self.assertEqual(self.screen(curses, [27]).get_key(2, 'find'), 'back')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('H')]).get_key(2, 'find'), 'home')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('F')]).get_key(2, 'find'), 'end')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('3'), ord('~')]).get_key(2, 'find'), 'delete')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('1'), ord('~')]).get_key(2, 'find'), 'home')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('4'), ord('~')]).get_key(2, 'find'), 'end')
        self.assertEqual(self.screen(curses, [224, 71]).get_key(2, 'find'), 'home')
        self.assertEqual(self.screen(curses, [224, 79]).get_key(2, 'find'), 'end')
        self.assertEqual(self.screen(curses, [0, 83]).get_key(2, 'find'), 'delete')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('A')]).get_key(2, 'find'), 'up')
        self.assertIsNone(self.screen(curses, [224, 71]).get_key(2))
        self.assertEqual(self.screen(curses, [27, ord('['), ord('A')]).get_key(2), 'up')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('B')]).get_key(2), 'down')
        self.assertEqual(self.screen(curses, [27, -1, -1, ord('['), ord('A')]).get_key(2), 'up')
        self.assertEqual(self.screen(curses, [27, ord('O'), ord('D')]).get_key(2), 'left')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('C')]).get_key(2), 'right')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('D')]).get_key(2), 'left')
        self.assertEqual(self.screen(curses, [27]).get_key(2), 'back')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('5'), ord('~')]).get_key(2), 'pageup')
        self.assertEqual(self.screen(curses, [27, ord('['), ord('6'), ord('~')]).get_key(2), 'pagedown')
        self.assertEqual(self.screen(curses, [224, 72]).get_key(2), 'up')
        self.assertEqual(self.screen(curses, [0, 80]).get_key(2), 'down')
        self.assertEqual(self.screen(curses, [224, 73]).get_key(2), 'pageup')
        self.assertEqual(self.screen(curses, [224, 75]).get_key(2), 'left')
        self.assertEqual(self.screen(curses, [224, 77]).get_key(2), 'right')

    def test_find_field_places_the_terminal_cursor(self):
        moved = []
        shown = []

        class Window:
            def keypad(self, _on):
                return None

            def getmaxyx(self):
                return 8, 40

            def erase(self):
                return None

            def addnstr(self, y, x, text, n, attr=0):
                shown.append((y, x, text[:n]))

            def noutrefresh(self):
                return None

            def move(self, y, x):
                moved.append((y, x))

            def leaveok(self, _flag):
                return None

        class Curses:
            error = Exception

            def curs_set(self, value):
                shown.append(('cursor', value))
                return 0

            def doupdate(self):
                return None

            def has_colors(self):
                return False

        screen = CursesScreen(Window(), Curses())
        screen.draw(['Find: da'], (7, 8))
        self.assertEqual(moved, [(7, 8)])
        self.assertTrue(screen.cursor_visible)
        self.assertIn(('cursor', 1), shown)
        screen.draw(['list'], None)
        self.assertFalse(screen.cursor_visible)
        screen.close()

    def test_windows_find_repaints_text_before_positioning_the_cursor(self):
        screen = self.screen(type('Curses', (), {'error': Exception}), [])
        screen.size = lambda: (2, 40)
        stream = io.StringIO()
        screen.windows_output = WindowsOutput(stream, lambda: None, {})
        screen.draw(['processes', 'Find: da'], (1, 7))
        frame = stream.getvalue()
        self.assertIn('Find: da', frame)
        self.assertTrue(frame.endswith('\x1b[2;8H\x1b[?25h'))
        screen.draw(['processes', 'Find: d'], (1, 6))
        after_delete = stream.getvalue()[len(frame):]
        self.assertIn('Find: d', after_delete)
        self.assertTrue(after_delete.endswith('\x1b[2;7H\x1b[?25h'))

    def screen(self, curses, keys):
        class Keys:
            def __init__(self, pending):
                self.pending = list(pending)
            def timeout(self, _ms):
                return None
            def getch(self):
                if not self.pending:
                    return -1
                return self.pending.pop(0)
            def keypad(self, _on):
                return None
        return CursesScreen(Keys(keys), curses)


class ClockTests(unittest.TestCase):
    def test_clock_is_local_and_drops_the_machine_stamp(self):
        zone = timezone(timedelta(hours=10))
        now = datetime(2026, 11, 17, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(clock_text('2026-11-17T04:13:05.123456Z', now, zone), '14:13:05')
        self.assertEqual(clock_text('2026-11-16T10:05:00.000000Z', now, zone), '16.11 20:05')
        self.assertEqual(clock_text('2025-11-17T04:13:05.000000Z', now, zone), '17.11.2025 14:13')
        self.assertEqual(clock_text('not-a-time', now, zone), '')

    def test_average_duration_stops_at_hundredths(self):
        self.assertEqual(ms_text(2600 / 3), '866.67')
        self.assertEqual(ms_text(20), '20')
        self.assertEqual(ms_text(20.5), '20.5')

    def test_disk_space_is_shown_in_units_a_person_can_read(self):
        self.assertEqual(byte_text(500), '500 B')
        self.assertEqual(byte_text(5 * 1024 * 1024), '5 MB')
        self.assertEqual(byte_text(int(1.5 * 1024 ** 3)), '1.5 GB')
        self.assertEqual(byte_text(412 * 1024 ** 3), '412 GB')
        self.assertEqual(human_detail('free_bytes=442381631488; free_pct=41.0'), '412 GB free, 41%')
        self.assertEqual(human_detail('age_seconds=9000'), 'heartbeat 2h')
        self.assertEqual(human_detail('config file is present'), 'config file is present')
        self.assertNotIn('free_bytes', human_detail('free_bytes=442381631488; free_pct=41.2'))
        raw = 'free_bytes=' + ('9' * 310) + '; free_pct=1'
        self.assertEqual(human_detail(raw), raw)
        self.assertIsNone(byte_text('9' * 310))

    def test_long_gap_is_shown_in_seconds(self):
        self.assertEqual(duration_text(500000), '500 s')
        self.assertEqual(duration_text(1500), '1.5 s')
        self.assertEqual(duration_text(1000), '1000 ms')
        self.assertEqual(duration_text(40), '40 ms')

    def test_history_columns_keep_one_start(self):
        rows = [
            ('14:21:05', 'ok', 'up'),
            ('16.11 20:05', 'unknown', 'execution_error'),
            ('17.11.2025 14:13', 'fail', 'timeout'),
        ]
        lines = format_history(rows, 1)
        header = history_header(rows)
        statuses = ('ok', 'unknown', 'fail')
        reasons = ('up', 'execution_error', 'timeout')

        def end(line, word):
            return line.index(word) + len(word)

        self.assertEqual({end(line, status) for line, status in zip(lines, statuses)}, {end(header, 'status')})
        self.assertEqual({end(line, reason) for line, reason in zip(lines, reasons)}, {end(header, 'reason')})
        self.assertTrue(lines[1].startswith('> '))
        self.assertTrue(lines[1].marked)
        self.assertFalse(lines[0].marked)
        self.assertFalse(header.marked)
        self.assertEqual([token for _start, _end, token in header.spans], ['gray'])


class ColorTests(unittest.TestCase):
    def test_status_words_can_be_colored_and_color_can_be_absent(self):
        spans = line_colors('> web    fresh     fail      timeout')
        self.assertEqual([name for _start, _end, name in spans], ['fresh', 'fail'])
        self.assertEqual(line_colors('bookmark failure token'), [])
        self.assertEqual(line_colors('clock_invalid'), [(0, len('clock_invalid'), 'clock_invalid')])
        self.assertEqual(load_colors(object()), {})

    def test_bright_console_colors_are_used_for_yellow_magenta_and_gray(self):
        calls = []

        class Fake:
            COLORS = 16
            COLOR_GREEN, COLOR_YELLOW, COLOR_RED = 2, 3, 1
            COLOR_MAGENTA, COLOR_BLACK, A_BOLD = 5, 0, 1

            def has_colors(self):
                return True

            def start_color(self):
                return None

            def use_default_colors(self):
                return None

            def init_pair(self, number, foreground, background):
                calls.append((number, foreground, background))

            def color_pair(self, number):
                return number << 8

        colors = load_colors(Fake())
        self.assertEqual(calls, [
            (1, 2, -1), (2, 11, -1), (3, 1, -1), (4, 13, -1), (5, 8, -1),
        ])
        self.assertEqual(colors['warn'], 2 << 8)
        self.assertEqual(colors['unknown'], 4 << 8)
        self.assertEqual(colors['disabled'], 5 << 8)
        self.assertEqual(colors['missing'], colors['disabled'])
        self.assertEqual(colors['gray'], colors['disabled'])

    def test_eight_colors_brighten_yellow_with_bold(self):
        calls = []

        class Fake:
            COLORS = 8
            COLOR_GREEN, COLOR_YELLOW, COLOR_RED = 2, 3, 1
            COLOR_MAGENTA, COLOR_BLACK, A_BOLD = 5, 0, 32

            def has_colors(self):
                return True

            def start_color(self):
                return None

            def use_default_colors(self):
                raise RuntimeError('no default background')

            def init_pair(self, number, foreground, background):
                calls.append((number, foreground, background))

            def color_pair(self, number):
                return number << 8

        colors = load_colors(Fake())
        self.assertEqual([foreground for _number, foreground, _background in calls], [2, 3, 1, 5, 0])
        self.assertEqual(colors['warn'], (2 << 8) | 32)
        self.assertEqual(colors['disabled'], (5 << 8) | 32)
        self.assertEqual(colors['ok'], 1 << 8)
        self.assertEqual(colors['gray'], colors['disabled'])

    def test_selection_bar_is_dark_gray_with_the_normal_text(self):
        calls = []

        class Fake:
            COLORS = 256
            COLOR_BLACK, COLOR_WHITE = 0, 7
            COLOR_GREEN, COLOR_YELLOW, COLOR_RED = 2, 3, 1
            COLOR_MAGENTA, COLOR_BLUE, A_BOLD = 5, 4, 1

            def use_default_colors(self):
                return None

            def init_pair(self, number, foreground, background):
                calls.append((number, foreground, background))

            def color_pair(self, number):
                return number << 8

        bar, colors = load_bar(Fake())
        self.assertEqual(calls[0], (10, -1, 235))
        self.assertTrue(all(background == 235 for _number, _foreground, background in calls))
        self.assertEqual(bar, 10 << 8)
        self.assertEqual(colors['ok'], 11 << 8)
        self.assertEqual(colors['gray'], 15 << 8)

    def test_min_and_max_columns_are_gray_and_status_keeps_its_color(self):
        values = {
            'check': 'observer-config-file', 'state': 'fresh', 'status': 'ok', 'reason': 'up',
            'duration': '900 ms', 'min': '40 ms', 'max': '900 ms', 'age': '1s',
        }
        line = table_line(values, 160, False, 0)
        gray = ''.join(line[start:end] for start, end, token in line.spans if token == 'gray')
        self.assertIn('40 ms', gray)
        last = line.rindex('900 ms')
        self.assertTrue(any(start <= last < end for start, end, _token in line.spans))
        header = table_line({name: name for name, _size in COLUMNS}, 160, False, 0, header=True)
        self.assertEqual(header.spans, ((0, len(header), 'gray'),))
        self.assertIn('min', header)
        self.assertIn('duration', header)
        self.assertFalse(header.marked)
        self.assertLess(header.index('min'), header.index('duration'))
        self.assertLess(header.index('duration'), header.index('max'))
        duration_at = line.index('900 ms')
        self.assertTrue(all(not start <= duration_at < end for start, end, _token in line.spans))
        offsets, _width = table_offsets()
        min_at = offsets[[name for name, _size in COLUMNS].index('min')]
        panned = table_line(values, 24, True, min_at)
        self.assertTrue(panned.startswith('> '))
        self.assertIn('40 ms', panned)
        self.assertNotIn('observer-config-file', panned)
        self.assertTrue(panned.spans)
        start, end, token = panned.spans[0]
        self.assertEqual(token, 'gray')
        self.assertTrue(start <= panned.index('40 ms') < end)

        calls = []

        class Window:
            def keypad(self, _on):
                return None

            def addnstr(self, _y, _x, text, _n, attr=0):
                calls.append((text, attr))

        screen = CursesScreen(Window(), type('Curses', (), {'error': Exception})())
        screen.colors = {'ok': 7, 'fresh': 5, 'gray': 3}
        screen.bar = 100
        screen.bar_colors = {'ok': 107, 'fresh': 105, 'gray': 103}
        screen._draw_line(0, line)
        self.assertFalse(line.marked)
        self.assertIn('40 ms', ''.join(text for text, attr in calls if attr == 3))
        self.assertIn('900 ms', ''.join(text for text, attr in calls if attr == 0))
        self.assertIn('ok', ''.join(text for text, attr in calls if attr == 7))
        self.assertIn('fresh', ''.join(text for text, attr in calls if attr == 5))
        chosen = table_line(values, 160, True, 0)
        self.assertTrue(chosen.marked)
        calls.clear()
        screen._draw_line(1, chosen)
        self.assertIn('40 ms', ''.join(text for text, attr in calls if attr == 103))
        self.assertIn('900 ms', ''.join(text for text, attr in calls if attr == 100))
        self.assertIn('ok', ''.join(text for text, attr in calls if attr == 107))
        self.assertNotIn(0, [attr for _text, attr in calls])
        calls.clear()
        screen.window.getmaxyx = lambda: (3, 8)
        screen.window.erase = lambda: None
        screen.window.noutrefresh = lambda: None
        screen.curses.doupdate = lambda: None
        screen.draw([Painted('ab', (), True)])
        self.assertEqual(''.join(text for text, _attr in calls), 'ab     ')
        self.assertTrue(all(attr == 100 for _text, attr in calls))

    def test_split_wide_character_keeps_the_following_column(self):
        values = {name: '' for name, _size in COLUMNS}
        values['check'] = '界host'
        values['state'] = 'stale'
        names = {name: name for name, _size in COLUMNS}
        body = table_line(values, 40, False, 1)
        header = table_line(names, 40, False, 1)
        self.assertEqual(body.index('stale'), header.index('state'))
        self.assertEqual(slice_width('界host', 1, 5), ' host')
        self.assertEqual(slice_width('xx界yy', 0, 3), 'xx ')


class VisualBoardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_open_detail_rounds_the_average(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec(),))
        journal = Journal(cfg)
        try:
            start = utc_now() - timedelta(seconds=10)
            for index, duration in enumerate((800, 900, 900)):
                journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start + timedelta(seconds=index), duration)
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh()
        board.opened = True
        text = '\n'.join(board.lines(24, 80))
        self.assertIn('866.67 ms', text)
        self.assertIn('avg', text)
        self.assertNotIn('866.666', text)

    def test_open_detail_shows_a_long_gap_in_seconds(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec(),))
        journal = Journal(cfg)
        try:
            start = datetime(2026, 11, 17, 4, 0, tzinfo=timezone.utc)
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start, 10)
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start + timedelta(seconds=500), 10)
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh()
        board.opened = True
        text = '\n'.join(board.lines(24, 80))
        self.assertIn('500 s', text)
        self.assertIn('gap', text)
        self.assertNotIn('500000', text)

    def test_history_header_reads_as_lines_and_hides_raw_disk_bytes(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec('root-disk'),))
        journal = Journal(cfg)
        try:
            start = utc_now() - timedelta(seconds=10)
            detail = 'free_bytes=442381631488; free_pct=41.2'
            journal.record(cfg.checks[0], ProbeResult('ok', 'space_ok', detail), start, 4)
            journal.record(cfg.checks[0], ProbeResult('ok', 'space_ok', detail), start + timedelta(seconds=1), 9)
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh()
        board.opened = True
        text = '\n'.join(board.lines(24, 100))
        self.assertIn('412 GB free, 41.2%', text)
        self.assertNotIn('free_bytes', text)
        self.assertIn('root-disk', text)
        self.assertIn('space_ok', text)
        self.assertIn('2 probes', text)
        self.assertNotIn('samples', text)
        self.assertRegex(text, r'root-disk    ok  space_ok    fresh, .+ ago')

    def test_duration_column_uses_seconds_past_one_second(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec(),))
        journal = Journal(cfg)
        try:
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), utc_now(), 500000)
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh()
        text = '\n'.join(board.lines(24, 120))
        self.assertIn('500 s', text)
        self.assertNotIn('500000', text)

    def test_list_shows_a_long_name_and_min_max(self):
        path = self.root / 'journal.db'
        name = 'observer-config-file'
        cfg = config_for(path, (spec(name),))
        journal = Journal(cfg)
        try:
            start = utc_now() - timedelta(seconds=10)
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start, 40)
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start + timedelta(seconds=1), 900)
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh()
        text = '\n'.join(board.lines(24, 120))
        self.assertIn(name, text)
        self.assertNotIn(name[:15] + '…', text)
        self.assertIn('40 ms', text)
        self.assertIn('900 ms', text)
        header = next(line for line in text.splitlines() if 'duration' in line and 'min' in line)
        self.assertLess(header.index('min'), header.index('duration'))
        self.assertLess(header.index('duration'), header.index('max'))

    def test_left_and_right_scroll_the_list_and_left_closes_detail(self):
        path = self.root / 'journal.db'
        name = 'observer-config-file'
        cfg = config_for(path, (spec(name),))
        journal = Journal(cfg)
        try:
            start = utc_now() - timedelta(seconds=10)
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start, 40)
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start + timedelta(seconds=1), 900)
        finally:
            journal.close()
        board = Board(cfg)
        board.refresh()
        narrow = '\n'.join(board.lines(24, 40))
        self.assertIn(name, narrow)
        self.assertNotIn('40 ms', narrow)
        shown = narrow
        for _ in range(8):
            board.handle('right')
            shown = '\n'.join(board.lines(24, 40))
            if '40 ms' in shown and '900 ms' in shown:
                break
        else:
            self.fail(shown)
        self.assertNotIn(name, shown)
        for _ in range(8):
            board.handle('left')
            shown = '\n'.join(board.lines(24, 40))
            if name in shown:
                break
        else:
            self.fail(shown)
        board.handle('right')
        moved = '\n'.join(board.lines(24, 40))
        self.assertNotIn(name, moved)
        board.handle('enter')
        self.assertTrue(board.opened)
        board.handle('left')
        self.assertFalse(board.opened)
        self.assertEqual('\n'.join(board.lines(24, 40)), moved)

    def test_history_shows_status_reason_and_intervals(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'up', 'disk ok'), ('warn', 'slow_response', 'slow'), ('fail', 'timeout', 'down')])
        board = Board(cfg)
        board.refresh()
        screen = ScriptedScreen(['enter', 'quit'])
        self.assertEqual(run_visual(cfg, screen), 0)
        text = screen.text(0)
        self.assertIn('checks (local)', text)
        self.assertIn('> web', text)
        self.assertIn('fail', text)
        self.assertIn('timeout', text)
        self.assertIn('m metrics', text)
        opened = screen.text(1)
        self.assertRegex(opened, r'\d{2}:\d{2}:\d{2}')
        self.assertNotRegex(opened, r'\d{4}-\d{2}-\d{2}T')
        self.assertIn('warn', opened)
        self.assertIn('slow_response', opened)
        self.assertIn('up', opened)
        self.assertIn('up down history', opened)
        self.assertNotIn('\x1b', text)
        self.assertTrue(screen.closed)
        self.assertGreaterEqual(screen.timeouts[0], 1)

    def test_viewer_only_shows_shortcuts_without_recommending_an_empty_core_run(self):
        board = Board(config_for(self.root / 'absent.db', ()),
                      metrics_path=self.root / 'metrics.db', processes_path=self.root / 'processes.db')
        board.refresh()
        text = '\n'.join(board.lines(16, 50))
        self.assertIn('Press m', text)
        self.assertIn('Press p', text)
        self.assertNotIn('watch-dog once', text)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_stale_and_broken_are_distinct_and_drop_previous_result(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec(),))
        board = Board(cfg)
        board.refresh()
        self.assertIn('missing', '\n'.join(board.lines(24, 80)))
        self.assertIn('No current observation.', '\n'.join(board.lines(24, 80)))
        self.assertIn('watch-dog once', '\n'.join(board.lines(24, 80)))
        self.assertIn('m  p  q', board.lines(10, 24)[-1])
        self.assertFalse(path.exists())
        write_rows(path, [('ok', 'fresh_ok', 'good')], when=utc_now() - timedelta(hours=5))
        board.refresh()
        shown = '\n'.join(board.lines(24, 80))
        self.assertIn('stale', shown)
        self.assertIn('fresh_ok', shown)
        path.write_bytes(b'not a database')
        board.refresh()
        shown = '\n'.join(board.lines(24, 80))
        self.assertIn('broken', shown)
        self.assertNotIn('watch-dog once', shown)
        self.assertNotIn('fresh_ok', shown)
        self.assertNotIn('\x1b', shown)

    def test_identity_mismatch_is_not_shown_as_a_current_result(self):
        path = self.root / 'owned.db'
        write_rows(path, [('ok', 'secret_ok', 'good')])
        other = Board(Config('other', path, 300, 600, (spec(),)))
        other.refresh()
        foreign = '\n'.join(other.lines(24, 80))
        self.assertIn('identity_mismatch', foreign)
        self.assertIn('No current observation.', foreign)
        self.assertNotIn('secret_ok', foreign)

    def test_selection_and_history_page_survive_refresh(self):
        path = self.root / 'journal.db'
        checks = (spec('web'), spec('disk'))
        cfg = config_for(path, checks)
        journal = Journal(cfg)
        try:
            start = utc_now() - timedelta(seconds=30)
            journal.record(checks[0], ProbeResult('ok', 'web_ok', ''), start, 5)
            journal.record(checks[1], ProbeResult('fail', 'disk_fail', ''), start + timedelta(seconds=1), 6)
            for index in range(12):
                journal.record(checks[0], ProbeResult('fail', f'r{index:02d}', ''), start + timedelta(seconds=2 + index), 7)
        finally:
            journal.close()
        def grow(screen):
            if len(screen.frames) == 5:
                extra = Journal(cfg)
                try:
                    extra.record(checks[1], ProbeResult('fail', 'brand_new', ''), utc_now(), 8)
                finally:
                    extra.close()

        screen = ScriptedScreen(['down', 'up', 'enter', 'pagedown', None, 'back', 'quit'], rows=14, on_key=grow)
        limits = []
        real = read_history

        def limited(*args, **kwargs):
            limits.append(kwargs.get('limit'))
            return real(*args, **kwargs)

        with patch('watch_dog.visual.read_history', limited):
            self.assertEqual(run_visual(cfg, screen, page=5), 0)
        self.assertIn('> disk', '\n'.join(screen.frames[1]))
        self.assertIn('> web', '\n'.join(screen.frames[2]))
        self.assertIn('r11', '\n'.join(screen.frames[2]))
        def history_lines(frame):
            return [line for line in frame if re.match(r'(?:> |  )\d{2}:', line)]

        older = history_lines(screen.frames[4])
        self.assertTrue(older)
        self.assertFalse(any('r11' in line for line in older))
        held = screen.frames[5]
        listed = '\n'.join(screen.frames[6])
        self.assertTrue(any(line.startswith('web') for line in held))
        self.assertIn('> web', listed)
        self.assertIn('brand_new', listed)
        held_history = history_lines(held)
        self.assertEqual([line.split()[-1] for line in held_history], [line.split()[-1] for line in older])
        self.assertFalse(any('r11' in line for line in held_history))
        self.assertTrue(limits)
        self.assertTrue(all(limit == 5 for limit in limits))

    def test_history_keeps_the_header_and_scrolls_by_visible_rows(self):
        path = self.root / 'journal.db'
        rows = [('fail', f'r{index:02d}', '') for index in range(20)]
        cfg = write_rows(path, rows)
        board = Board(cfg, page=5)
        board.refresh()
        board.opened = True
        shown = board.lines(12, 80)
        history = self.history_lines(shown)
        self.assertTrue(shown[0].startswith('WatchDog'))
        self.assertTrue(any(line.startswith('web') for line in shown))
        self.assertIn('history', shown)
        self.assertTrue(any(str(line) != 'history' and 'status' in str(line) and 'reason' in str(line) for line in shown))
        self.assertTrue(history)
        self.assertTrue(history[0].startswith('> '))
        self.assertTrue(history[0].marked)
        self.assertIn('r19', history[0])
        visible = len(history)

        board.handle('down')
        stepped = board.lines(12, 80)
        history = self.history_lines(stepped)
        self.assertTrue(stepped[0].startswith('WatchDog'))
        self.assertIn('history', stepped)
        self.assertEqual(len(history), visible)
        chosen = next(line for line in history if line.marked)
        self.assertTrue(chosen.startswith('> '))
        self.assertIn('r18', chosen)

        board.handle('pagedown')
        jumped = board.lines(12, 80)
        history = self.history_lines(jumped)
        self.assertTrue(jumped[0].startswith('WatchDog'))
        self.assertIn('history', jumped)
        selected = 19 - (1 + visible)
        self.assertTrue(history[0].startswith('> '))
        self.assertIn(f'r{selected:02d}', history[0])

        board.handle('pageup')
        back = board.lines(12, 80)
        history = self.history_lines(back)
        self.assertTrue(history[0].startswith('> '))
        self.assertIn('r18', history[0])
        self.assertTrue(back[0].startswith('WatchDog'))

    def history_lines(self, lines):
        return [line for line in lines if re.match(r'(?:> |  )\d{2}:', line)]

    def reason(self, line):
        return line.split()[-1]

    def test_narrow_resize_and_control_text_stay_safe(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('fail', 'timeout', 'hello\x1b[31mred\x1b[0m\nnext')])

        def shrink(screen):
            if len(screen.frames) == 2:
                screen.rows, screen.cols = 4, 12

        screen = ScriptedScreen(['enter', 'resize', 'down', 'quit'], rows=20, cols=72, on_key=shrink)
        self.assertEqual(run_visual(cfg, screen), 0)
        self.assertEqual(len(screen.frames[0]), 20)
        self.assertEqual(len(screen.frames[-1]), 4)
        for line in screen.frames[0]:
            self.assertNotIn('\x1b', line)
            self.assertLessEqual(len(line), 72)
        for line in screen.frames[-1]:
            self.assertNotIn('\x1b', line)
            self.assertNotIn('\n', line)
            self.assertLessEqual(len(line), 12)
        self.assertIn('red', '\n'.join(screen.frames[1]))
        self.assertIn('p processes  q', '\n'.join(screen.frames[0]))
        self.assertTrue(screen.frames[-1][-1])

    def test_detail_keeps_stale_and_clock_invalid_next_to_the_old_status(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'still_ok', 'good')], when=utc_now() - timedelta(hours=4))
        board = Board(cfg)
        board.refresh()
        board.opened = True
        shown = '\n'.join(board.lines(24, 80))
        self.assertIn('stale', shown)
        self.assertIn('4h', shown)
        self.assertIn('ok', shown)
        self.assertIn('still_ok', shown)
        future = self.root / 'future.db'
        later = write_rows(future, [('ok', 'ahead', '')], when=utc_now() + timedelta(minutes=10))
        opened = Board(later)
        opened.refresh()
        opened.opened = True
        text = '\n'.join(opened.lines(24, 80))
        self.assertIn('clock_invalid', text)
        self.assertIn('ok', text)

    def test_narrow_detail_keeps_freshness_when_the_name_is_long(self):
        path = self.root / 'journal.db'
        cfg = write_rows(
            path, [('ok', 'reachable', 'pong')], checks=(spec('lab-redis-roundtrip'),),
            when=utc_now() - timedelta(hours=3),
        )
        board = Board(cfg)
        board.refresh()
        board.opened = True
        narrow = board.lines(24, 40)
        summary = next(line for line in narrow if 'stale' in line)
        self.assertIn('stale, 3h ago', summary)
        self.assertNotIn('reachable', summary)
        self.assertLessEqual(display_width(summary), 40)
        wide = '\n'.join(board.lines(24, 60))
        self.assertIn('reachable', wide)
        self.assertIn('stale, 3h ago', wide)

    def test_open_detail_becomes_stale_when_time_passes(self):
        path = self.root / 'journal.db'
        start = utc_now()
        cfg = write_rows(path, [('ok', 'still_ok', '')], when=start)
        board = Board(cfg)
        moments = iter((start, start + timedelta(hours=4)))
        with patch('watch_dog.visual.utc_now', side_effect=lambda: next(moments)):
            board.refresh()
            board.opened = True
            first = '\n'.join(board.lines(24, 80))
            board.refresh()
            second = '\n'.join(board.lines(24, 80))
        self.assertIn('fresh', first)
        self.assertIn('stale', second)
        self.assertIn('ok', second)

    def test_low_window_keeps_current_status_reason_age_and_filesystem_details(self):
        detail = 'path=/var/data;volume=fs:demo;mode=ro;free_inodes=0;ext4_base=5|fs:demo'
        cfg = write_rows(self.root / 'journal.db', [('fail', 'read_only', detail)])
        board = Board(cfg)
        board.refresh()
        board.handle('enter')
        for height, width in ((24, 120), (9, 60), (7, 45), (24, 80)):
            with self.subTest(height=height, width=width):
                lines = board.lines(height, width)
                text = '\n'.join(lines)
                self.assertIn('fail', text)
                self.assertIn('read_only', text)
                self.assertIn('ago', text)
                self.assertIn('ro  0 free inodes', text)
                self.assertTrue(all(display_width(line) < width for line in lines))
        self.assertIn('read_only', '\n'.join(board.lines(3, 80)))
        self.assertIn('ext4 baseline 5', human_detail(detail))
        for unknown in (detail + ';new_field=5', 'path=/a;volume=fs:b;free_inodes=-1',
                        'path=/a;volume=fs:b;ext4_base=7|fs:c'):
            self.assertEqual(human_detail(unknown), unknown)

    def test_small_window_explains_itself_and_keeps_the_place(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('fail', f'r{index:02d}', '') for index in range(8)])
        board = Board(cfg)
        board.refresh()
        board.opened = True
        board.lines(24, 80)
        board.handle('down')
        board.handle('down')
        small = '\n'.join(board.lines(8, 80))
        self.assertIn('Window is too small', small)
        self.assertNotRegex(small, r'\d{2}:\d{2}:\d{2}')
        restored = board.lines(24, 80)
        self.assertTrue(any(line.startswith('> ') and 'r05' in line for line in restored))
        self.assertTrue(restored[0].startswith('WatchDog'))

    def test_refresh_does_not_reread_a_deep_history(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'up', '')])
        moment = utc_now().isoformat()
        rows = [
            {'id': ident, 'status': 'ok', 'reason_code': f'r{ident}', 'last_checked_at': moment}
            for ident in range(400, 0, -1)
        ]
        calls = []

        def fake(_path, _check_id=None, limit=40, before_id=None, **_kwargs):
            calls.append(limit)
            data = [row for row in rows if before_id is None or row['id'] < before_id]
            page = data[:limit]
            return {
                'project_id': 'demo', 'journal_state': 'ready', 'intervals': page,
                'next_before_id': page[-1]['id'] if len(page) == limit else None,
            }

        board = Board(cfg, page=40)
        with patch('watch_dog.visual.read_history', fake):
            board.refresh()
            board.opened = True
            board.lines(24, 80)
            board._ensure_index(300)
            board.row = 300
            board.scroll = 300
            selected = board.intervals[300]['id']
            calls.clear()
            board.refresh()
            board.lines(24, 80)
        self.assertLessEqual(len(calls), 1)
        self.assertEqual(board.intervals[board.row]['id'], selected)
        self.assertLessEqual(len(board.intervals), 120)

    def test_later_navigation_stays_inside_the_history_cap(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'up', '')])
        moment = utc_now().isoformat()
        rows = [
            {'id': ident, 'status': 'ok', 'reason_code': f'r{ident}', 'last_checked_at': moment}
            for ident in range(2000, 0, -1)
        ]
        calls = []

        def fake(_path, _check_id=None, limit=40, before_id=None, **_kwargs):
            calls.append(before_id)
            data = [row for row in rows if before_id is None or row['id'] < before_id]
            page = data[:limit]
            return {
                'project_id': 'demo', 'journal_state': 'ready', 'intervals': page,
                'next_before_id': page[-1]['id'] if len(page) == limit else None,
            }

        def walk(board, steps):
            for _ in range(steps):
                board.handle('down')
                board.lines(24, 80)
                self.assertLessEqual(len(board.intervals), 120)

        board = Board(cfg, page=40)
        with patch('watch_dog.visual.read_history', fake):
            board.refresh()
            board.opened = True
            board.lines(24, 80)
            walk(board, 300)
            selected = board.intervals[board.row]['id']
            self.assertEqual(selected, 1700)
            self.assertTrue(board.omitted_newer)
            calls.clear()
            board.refresh()
            shown = '\n'.join(board.lines(24, 80))
            self.assertEqual(calls, [])
            self.assertEqual(board.intervals[board.row]['id'], selected)
            self.assertLessEqual(len(board.intervals), 120)
            self.assertIn('r1700', shown)
            walk(board, 300)
            selected = board.intervals[board.row]['id']
            self.assertEqual(selected, 1400)
            calls.clear()
            board.refresh()
            board.lines(24, 80)
            self.assertEqual(calls, [])
            self.assertEqual(board.intervals[board.row]['id'], selected)
            self.assertLessEqual(len(board.intervals), 120)
            board.handle('down')
            self.assertEqual(board.intervals[board.row]['id'], selected - 1)
            self.assertLessEqual(len(board.intervals), 120)

    def test_keys_do_not_reread_history_before_the_refresh(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('fail', f'r{index:02d}', '') for index in range(15)])
        calls = []
        real = read_history

        def fake(*args, **kwargs):
            calls.append(kwargs.get('limit'))
            return real(*args, **kwargs)

        screen = ScriptedScreen(['enter', 'down', 'down', 'down', None, 'quit'])
        with patch('watch_dog.visual.read_history', fake):
            self.assertEqual(run_visual(cfg, screen, page=40), 0)
        self.assertLessEqual(len(calls), 2)
        self.assertTrue(all(limit == 40 for limit in calls))

    def test_held_keys_still_refresh_on_the_period(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'up', '')])
        clock = {'now': 1000.0}
        snaps = []
        real = read_snapshot

        def fake(config, now=None):
            snaps.append(clock['now'])
            return real(config, now)

        def on_key(screen):
            clock['now'] += 0.5
            if clock['now'] == 1002.0:
                extra = Journal(cfg)
                try:
                    extra.record(cfg.checks[0], ProbeResult('fail', 'while_holding', ''), utc_now(), 4)
                finally:
                    extra.close()

        screen = ScriptedScreen(['down'] * 10 + ['quit'], on_key=on_key)
        with patch('watch_dog.visual.time.monotonic', lambda: clock['now']), patch('watch_dog.visual.read_snapshot', fake):
            self.assertEqual(run_visual(cfg, screen, refresh=2), 0)
        self.assertGreaterEqual(len(snaps), 3)
        self.assertLessEqual(len(snaps), 4)
        self.assertIn('while_holding', screen.text())

    def test_manual_refresh_reads_without_waiting_for_the_period(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'up', '')])
        snaps = []
        real = read_snapshot

        def fake(config, now=None):
            snaps.append(1)
            return real(config, now)

        def on_key(screen):
            if screen.keys and screen.keys[0] == 'refresh':
                extra = Journal(cfg)
                try:
                    extra.record(cfg.checks[0], ProbeResult('fail', 'manual', ''), utc_now(), 4)
                finally:
                    extra.close()

        screen = ScriptedScreen(['refresh', 'quit'], on_key=on_key)
        with patch('watch_dog.visual.read_snapshot', fake):
            self.assertEqual(run_visual(cfg, screen, refresh=30), 0)
        self.assertEqual(len(snaps), 2)
        self.assertIn('manual', screen.text())

    def test_refresh_does_not_stop_a_writer(self):
        path = self.root / 'journal.db'
        cfg = write_rows(path, [('ok', 'up', '')])
        board = Board(cfg)
        board.refresh()
        board.opened = True
        board.lines(24, 80)
        extra = Journal(cfg)
        try:
            extra.record(cfg.checks[0], ProbeResult('fail', 'during_refresh', ''), utc_now(), 3)
        finally:
            extra.close()
        board.refresh()
        self.assertEqual(read_history(path, 'web')['intervals'][0]['reason_code'], 'during_refresh')

    def test_wide_text_uses_display_cells(self):
        self.assertEqual(display_width('界界'), 4)
        self.assertEqual(display_width('e\u0301'), 1)
        self.assertEqual(clip('界界', 2), '界')
        self.assertLessEqual(display_width(clip('界界界', 3)), 3)
        self.assertEqual(display_width(clip('e\u0301X', 1)), 1)

    def test_sigterm_closes_through_the_terminal_wrapper(self):
        ended = []
        previous = signal.getsignal(signal.SIGTERM)

        class Fake:
            def wrapper(self, func):
                try:
                    func(None)
                finally:
                    ended.append('closed')

        def body(_window):
            signal.raise_signal(signal.SIGTERM)

        try:
            with patch('watch_dog.visual.load_curses', return_value=Fake()):
                code = terminal_main(body)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(code, 0)
        self.assertEqual(ended, ['closed'])
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_sigterm_restores_a_linux_terminal(self):
        if os.name != 'posix':
            return
        import pty
        import subprocess
        import termios
        master, slave = pty.openpty()
        before = termios.tcgetattr(master)
        code = (
            'import time\n'
            'from watch_dog.visual import terminal_main\n'
            'terminal_main(lambda window: time.sleep(30))\n'
        )
        proc = subprocess.Popen(
            [sys.executable, '-c', code],
            stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
            env=os.environ | {'TERM': 'xterm-256color'},
        )
        os.close(slave)
        try:
            deadline = time.time() + 5
            changed = False
            while time.time() < deadline:
                if not termios.tcgetattr(master)[3] & termios.ECHO:
                    changed = True
                    break
                time.sleep(0.05)
            self.assertTrue(changed)
            os.kill(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
            after = termios.tcgetattr(master)
        finally:
            if proc.poll() is None:
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            os.close(master)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(before[3] & termios.ECHO)
        self.assertTrue(after[3] & termios.ECHO)
        self.assertTrue(after[3] & termios.ICANON)

    def test_reader_error_and_missing_driver_do_not_probe_or_write(self):
        path = self.root / 'journal.db'
        toml = self.root / 'watch-dog.toml'
        toml.write_text(
            'project_id="demo"\njournal_path="journal.db"\nlog_path="logs/visual.log"\n'
            '[[checks]]\nid="db"\nkind="mysql"\nhost="127.0.0.1"\nuser="u"\ndatabase="d"\npassword_env="VISUAL_TEST_SECRET"\n',
            encoding='utf-8')
        cfg = load_config(toml, require_runtime=False)
        write_rows(path, [('ok', 'up', '')], checks=(CheckSpec('db', 'mysql', True, 5, None, 'db-def', {}),))
        # The seeded definition may not match load_config. Use the loaded spec for the row.
        journal = Journal(cfg)
        try:
            journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), utc_now(), 4)
        finally:
            journal.close()
        before = read_history(path)['intervals'][0]['samples_count']
        with patch('watch_dog.runner.run_check', side_effect=AssertionError('visual must not probe')):
            screen = ScriptedScreen(['quit'])
            self.assertEqual(run_visual(cfg, screen), 0)
        self.assertEqual(read_history(path)['intervals'][0]['samples_count'], before)
        self.assertFalse((self.root / 'logs').exists())
        self.assertFalse(Path(str(path) + '.lock').exists())
        self.assertIn('> db', screen.text())

    def test_visual_failure_does_not_stop_a_writer(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec(),))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        start = utc_now()
        journal.record(cfg.checks[0], ProbeResult('ok', 'up', ''), start, 3)
        stop = threading.Event()
        errors = []

        def write():
            own = Journal(cfg)
            try:
                while not stop.is_set():
                    own.record(cfg.checks[0], ProbeResult('ok', 'up', ''), utc_now(), 3)
                    time.sleep(0.02)
            except Exception as exc:
                errors.append(exc)
            finally:
                own.close()

        thread = threading.Thread(target=write)
        thread.start()
        screen = ScriptedScreen([None])

        def explode(timeout, mode=None):
            screen.timeouts.append(timeout)
            raise RuntimeError('visual display failed')

        screen.get_key = explode
        with self.assertRaises(RuntimeError):
            run_visual(cfg, screen)
        self.assertTrue(screen.closed)
        time.sleep(0.08)
        stop.set()
        thread.join(2)
        self.assertEqual(errors, [])
        self.assertGreater(read_history(path)['intervals'][0]['samples_count'], 1)

    def test_missing_curses_is_a_clean_configuration_error(self):
        path = self.root / 'journal.db'
        cfg = config_for(path, (spec(),))
        err = io.StringIO()
        terminal = type('TTY', (), {'isatty': lambda self: True})()
        with patch('watch_dog.visual.load_curses', side_effect=ImportError('no curses')), \
                patch('watch_dog.visual.sys.stdin', terminal), patch('watch_dog.visual.sys.stdout', terminal), \
                redirect_stderr(err):
            code = run_visual(cfg)
        self.assertEqual(code, 2)
        self.assertIn('terminal interface is unavailable', err.getvalue())
        self.assertNotIn('Traceback', err.getvalue())
        self.assertNotIn('\x1b', err.getvalue())
