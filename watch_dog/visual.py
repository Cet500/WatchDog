"""Terminal viewer. A separate process; it only reads the public journal interface."""
import re
import signal
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime
from .model import parse_stamp, utc_now
from .reader import read_history, read_snapshot


PAGE = 40  # journal rows read at a time; the screen height is separate
REFRESH_SECONDS = 2.0
HINT_LIST = 'arrows move    Enter open    q quit'
HINT_DETAIL = 'arrows history    PgUp PgDn    Esc back    q quit'
COLUMNS = (
    ('check', 16), ('state', 12), ('status', 8), ('reason', 16), ('duration', 8), ('age', 6),
)
ANSI = re.compile(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
# Color is optional. The same words stay on screen when the terminal has none.
COLOR_OF = {
    'ok': 'green', 'fresh': 'green',
    'warn': 'yellow', 'stale': 'yellow', 'identity_mismatch': 'yellow',
    'fail': 'red', 'broken': 'red',
    'unknown': 'magenta', 'clock_invalid': 'magenta',
    'disabled': 'gray', 'missing': 'gray',
}
COLOR_WORD = re.compile(r'\b(' + '|'.join(sorted(COLOR_OF, key=len, reverse=True)) + r')\b')


def ms_text(value):
    """Human duration. The stored average stays exact; the screen stops at hundredths."""
    return f'{float(value):.2f}'.rstrip('0').rstrip('.')


def duration_text(milliseconds):
    value = float(milliseconds)
    if value > 1000:
        return f'{ms_text(value / 1000)} s'
    return f'{ms_text(value)} ms'


def sanitize(value):
    text = '' if value is None else str(value)
    text = ANSI.sub('', text)
    return ''.join(ch if ch.isprintable() else ' ' for ch in text)


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def display_width(text):
    return sum(char_width(ch) for ch in text)


def clip(value, width):
    text = sanitize(value)
    if width <= 0:
        return ''
    out = []
    used = 0
    for ch in text:
        needed = char_width(ch)
        if used + needed > width:
            break
        out.append(ch)
        used += needed
    else:
        return ''.join(out)
    trimmed = list(out)
    trimmed_used = used
    while trimmed and trimmed_used + 1 > width:
        trimmed_used -= char_width(trimmed[-1])
        trimmed.pop()
    if trimmed:
        return ''.join(trimmed) + '…'
    if out:
        return ''.join(out)
    return '…'


def cell(value, width):
    if width <= 0:
        return ''
    text = clip(value, width)
    return text + ' ' * max(0, width - display_width(text))


def columns_for(width):
    chosen = []
    used = 2
    for name, size in COLUMNS:
        need = size if not chosen else 2 + size
        if used + need > width:
            break
        chosen.append((name, size))
        used += need
    if not chosen:
        chosen = [('check', max(1, width - 2))]
    return chosen


def table_line(values, width, selected):
    parts = [cell(values.get(name, ''), size) for name, size in columns_for(width)]
    return ('> ' if selected else '  ') + '  '.join(parts)


def translate_key(curses, key):
    if key == -1:
        return None
    if key == getattr(curses, 'KEY_RESIZE', -2):
        return 'resize'
    # PowerShell reports arrows as KEY_UP. Git Bash (mintty) reports the keypad names.
    if key in (curses.KEY_UP, getattr(curses, 'KEY_A2', -1)):
        return 'up'
    if key in (curses.KEY_DOWN, getattr(curses, 'KEY_C2', -1)):
        return 'down'
    if key in (getattr(curses, 'KEY_ENTER', 10), 10, 13, ord(' ')):
        return 'enter'
    if key in (getattr(curses, 'KEY_BACKSPACE', 127), 127, getattr(curses, 'KEY_LEFT', -3), getattr(curses, 'KEY_B1', -1)):
        return 'back'
    if key in (curses.KEY_PPAGE, getattr(curses, 'KEY_A3', -1)):
        return 'pageup'
    if key in (curses.KEY_NPAGE, getattr(curses, 'KEY_C3', -1)):
        return 'pagedown'
    if key in (ord('q'), ord('Q')):
        return 'quit'
    if key in (ord('r'), ord('R')):
        return 'refresh'
    return None


def clock_text(value, now=None, zone=None):
    try:
        moment = parse_stamp(value)
    except (TypeError, ValueError):
        return ''
    zone = zone or datetime.now().astimezone().tzinfo
    local = moment.astimezone(zone)
    current = (now or moment).astimezone(zone)
    if local.date() == current.date():
        return local.strftime('%H:%M:%S')
    if local.year == current.year:
        return local.strftime('%d.%m %H:%M')
    return local.strftime('%d.%m.%Y %H:%M')


def pad_width(text, width):
    gap = width - display_width(text)
    if gap <= 0:
        return clip(text, width)
    return text + ' ' * gap


def format_history(rows, selected):
    time_width = max((display_width(moment) for moment, _status, _reason in rows), default=0)
    status_width = max((display_width(status) for _moment, status, _reason in rows), default=0)
    lines = []
    for index, (moment, status, reason) in enumerate(rows):
        mark = '* ' if index == selected else '  '
        lines.append(f'{mark}{pad_width(moment, time_width)}  {pad_width(status, status_width)}  {reason}')
    return lines


def age_text(seconds):
    if seconds is None:
        return '-'
    if seconds < 0:
        return 'future'
    whole = int(seconds)
    if whole < 60:
        return f'{whole}s'
    if whole < 3600:
        return f'{whole // 60}m'
    if whole < 86400:
        return f'{whole // 3600}h'
    return f'{whole // 86400}d'


def line_colors(line):
    return [(match.start(), match.end(), match.group(1)) for match in COLOR_WORD.finditer(line)]


def load_colors(curses):
    try:
        if not curses.has_colors():
            return {}
        curses.start_color()
    except Exception:
        return {}
    backgrounds = [0]
    try:
        curses.use_default_colors()
        backgrounds.insert(0, -1)
    except Exception:
        pass
    for background in backgrounds:
        try:
            return _color_pairs(curses, background)
        except Exception:
            continue
    return {}


def _color_pairs(curses, background):
    # The console's plain yellow and magenta are a dark brown and a dark purple.
    # PowerShell's blue background hides both. Bright entries are the visible ones.
    # There is no dim attribute here; gray is the bright-black console color.
    palette = (
        ('green', curses.COLOR_GREEN, False),
        ('yellow', curses.COLOR_YELLOW, True),
        ('red', curses.COLOR_RED, False),
        ('magenta', curses.COLOR_MAGENTA, True),
        ('gray', curses.COLOR_BLACK, True),
    )
    attrs = {}
    for number, (name, color, bright) in enumerate(palette, start=1):
        attrs[name] = _color_attr(curses, number, color, background, bright)
    return {token: attrs[name] for token, name in COLOR_OF.items()}


def _color_attr(curses, number, color, background, bright):
    count = getattr(curses, 'COLORS', 8) or 8
    foreground = color + 8 if bright and count >= 16 else color
    try:
        curses.init_pair(number, foreground, background)
    except Exception:
        if foreground == color:
            raise
        curses.init_pair(number, color, background)
        foreground = color
    attr = curses.color_pair(number)
    if bright and foreground == color:
        attr |= curses.A_BOLD
    return attr


def load_curses():
    import curses
    return curses


def content_room(rows):
    rows = max(0, int(rows))
    if rows <= 1:
        return 0
    footer = 2 if rows >= 6 else 1
    return rows - footer


def visible_slots(rows, header_len):
    return max(0, content_room(rows) - header_len)


def follow(scroll, selected, visible, count):
    if visible <= 0 or count <= 0:
        return 0
    selected = min(max(0, selected), count - 1)
    scroll = min(max(0, scroll), max(0, count - 1))
    if selected < scroll:
        scroll = selected
    elif selected >= scroll + visible:
        scroll = selected - visible + 1
    return min(scroll, max(0, count - visible))


def paint(header, items, scroll, hint, rows, cols):
    """Keep the header on screen. Only the rows under it move."""
    rows, cols = max(0, int(rows)), max(0, int(cols))
    hint = clip(hint, cols)
    if rows <= 0:
        return []
    if rows == 1:
        return [hint]
    footer = 2 if rows >= 6 else 1
    room = rows - footer
    header = [clip(line, cols) for line in header]
    if len(header) >= room:
        shown = header[:room]
    else:
        visible = room - len(header)
        start = min(max(0, scroll), max(0, len(items) - visible))
        window = [clip(line, cols) for line in items[start:start + visible]]
        shown = header + window
        shown.extend('' for _ in range(room - len(shown)))
    if footer == 2:
        shown.append('')
    shown.append(hint)
    return shown


class Board:
    def __init__(self, config, *, page=PAGE):
        self.config = config
        self.page = page if isinstance(page, int) and 1 <= page <= 10000 else PAGE
        self.selected = config.checks[0].id if config.checks else None
        self.row = 0
        self.scroll = 0
        self.list_scroll = 0
        self.opened = False
        self.snapshot = None
        self.intervals = []
        self.before_id = None
        self.history_done = False
        self.history_state = 'ready'
        self.omitted_newer = False
        self._keep_id = None
        self.screen_rows = 24
        self.screen_cols = 80

    def refresh(self, now=None):
        if self.intervals and 0 <= self.row < len(self.intervals):
            self._keep_id = self.intervals[self.row].get('id')
        moment = now or utc_now()
        try:
            self.snapshot = read_snapshot(self.config, moment)
        except (OSError, sqlite3.Error, ValueError):
            self.snapshot = self._closed('broken', moment)
        if self.snapshot.get('journal_state') != 'ready':
            self._reset_history()
            self.history_state = self.snapshot.get('journal_state')
            self.history_done = True
            return
        ids = [item['check_id'] for item in self.snapshot.get('checks', [])]
        if self.selected not in ids:
            self.selected = ids[0] if ids else None
            self._reset_history()
            return
        self._sync_history_head()
        self._trim_history()

    def handle(self, key):
        checks = [item['check_id'] for item in (self.snapshot or {}).get('checks', [])]
        if self.opened:
            if key == 'up':
                self._step(-1)
            elif key == 'down':
                self._step(1)
            elif key == 'back':
                self.opened = False
            elif key == 'pagedown':
                self._jump(1)
            elif key == 'pageup':
                self._jump(-1)
            return
        if key == 'up' and self.selected in checks:
            self.selected = checks[max(0, checks.index(self.selected) - 1)]
            self._reset_history()
        elif key == 'down' and self.selected in checks:
            self.selected = checks[min(len(checks) - 1, checks.index(self.selected) + 1)]
            self._reset_history()
        elif key == 'enter' and self.selected:
            self.opened = True
            self._reset_history()

    def lines(self, rows, cols):
        rows, cols = max(0, int(rows)), max(0, int(cols))
        self.screen_rows, self.screen_cols = rows, cols
        snap = self.snapshot or self._closed('unread')
        state = snap.get('journal_state', 'unread')
        if state != 'ready':
            body = [self._title(), '', 'No current observation.', '', state]
            return paint(body, [], 0, HINT_LIST, rows, cols)
        if self.opened:
            return self._opened_lines(rows)
        return self._list_lines(rows, cols)

    def _values(self, item):
        last = item.get('last_result') or {}
        duration = last.get('duration_ms')
        return {
            'check': item['check_id'],
            'state': item['observation_state'],
            'status': last.get('status') or '-',
            'reason': last.get('reason_code') or '-',
            'duration': '-' if duration is None else duration_text(duration),
            'age': self._age(item),
        }

    def _list_lines(self, rows, cols):
        names = [name for name, _size in columns_for(cols)]
        header = [self._title(), '', table_line({name: name for name in names}, cols, False), '']
        checks = (self.snapshot or {}).get('checks', [])
        items = []
        selected = 0
        for index, item in enumerate(checks):
            if item['check_id'] == self.selected:
                selected = index
            items.append(table_line(self._values(item), cols, item['check_id'] == self.selected))
        visible = visible_slots(rows, len(header))
        self.list_scroll = follow(self.list_scroll, selected, visible, len(items))
        return paint(header, items, self.list_scroll, HINT_LIST, rows, cols)

    def _opened_lines(self, rows):
        header = self._detail_header()
        visible = visible_slots(rows, len(header))
        if visible <= 0:
            return paint([self._title(), '', 'Window is too small'], [], 0, HINT_DETAIL, rows, self.screen_cols)
        self._fill_history(visible)
        if self.history_state != 'ready':
            header.append(f'history {self.history_state}')
        elif not self.intervals:
            header.append('no history')
        return paint(header, self._history_rows(), self.scroll, HINT_DETAIL, rows, self.screen_cols)

    def _detail_header(self):
        lines = [self._title(), '']
        selected = next((item for item in (self.snapshot or {}).get('checks', []) if item['check_id'] == self.selected), None)
        if not selected:
            lines.append('no history')
            return lines
        last = selected.get('last_result') or {}
        lines.append(selected['check_id'])
        lines.append(f"{selected.get('observation_state') or '-'}    {self._age(selected)}")
        lines.append('')
        if last:
            lines.append(f"{last.get('status') or '-'}    {last.get('reason_code') or '-'}")
            lines.append('')
            lines.append(last.get('detail') or '')
            lines.append(self._facts(last))
        else:
            lines.append('no history')
        lines.extend(['', 'history', ''])
        return lines

    def _history_rows(self):
        when = self._now()
        rows = [
            (clock_text(interval.get('last_checked_at'), when), interval.get('status') or '', interval.get('reason_code') or '')
            for interval in self.intervals
        ]
        return format_history(rows, self.row)

    def _fill_history(self, visible):
        self._restore()
        self._ensure_index(max(self.row, self.scroll + max(visible, 1) - 1))
        self._restore()
        self._trim_history()
        self._place(visible)

    def _step(self, direction):
        if direction < 0 and self.row <= 0 and self.omitted_newer:
            self._show_newest()
            return
        if direction > 0:
            self._ensure_index(self.row + 1)
        if not self.intervals:
            return
        last = len(self.intervals) - 1
        self.row = max(0, min(self.row + direction, last))
        self._trim_history()

    def _jump(self, direction):
        visible = visible_slots(self.screen_rows, len(self._detail_header()))
        step = visible if visible > 0 else 1
        if direction < 0 and self.omitted_newer and self.row - step <= 0:
            self._show_newest()
            return
        if direction > 0:
            self._ensure_index(self.row + step)
        if not self.intervals:
            return
        last = len(self.intervals) - 1
        self.row = max(0, min(self.row + direction * step, last))
        self.scroll = self.row
        self._trim_history()

    def _place(self, visible):
        count = len(self.intervals)
        if visible <= 0 or count == 0:
            self.scroll = 0
            return
        self.row = min(max(0, self.row), count - 1)
        if self.row < self.scroll:
            self.scroll = self.row
        elif self.row >= self.scroll + visible:
            self.scroll = self.row - visible + 1
        if self.history_done:
            self.scroll = min(self.scroll, max(0, count - visible))

    def _restore(self):
        if self._keep_id is None:
            return
        while True:
            for index, item in enumerate(self.intervals):
                if item.get('id') == self._keep_id:
                    self.row = index
                    self._keep_id = None
                    return
            if self.history_done:
                self.row = min(self.row, max(0, len(self.intervals) - 1))
                self._keep_id = None
                return
            self._fetch_more()

    def _ensure_index(self, index):
        while index >= len(self.intervals) and not self.history_done:
            loaded = len(self.intervals)
            self._fetch_more()
            if len(self.intervals) == loaded:
                self.history_done = True
                return

    def _fetch_more(self):
        if self.history_done or not self.selected or (self.snapshot or {}).get('journal_state') != 'ready':
            self.history_done = True
            return
        try:
            page = read_history(
                self.config.journal_path, self.selected, limit=self.page, before_id=self.before_id)
        except (OSError, sqlite3.Error, ValueError):
            self.intervals = []
            self.history_state = 'broken'
            self.history_done = True
            return
        if page.get('project_id') not in (None, self.config.project_id) or page.get('journal_state') != 'ready':
            self.intervals = []
            self.history_state = page.get('journal_state', 'broken')
            self.history_done = True
            return
        self.history_state = 'ready'
        self.intervals.extend(page.get('intervals') or [])
        self.before_id = page.get('next_before_id')
        if not self.before_id:
            self.history_done = True

    def _sync_history_head(self):
        # One page from the newest row. Do not walk back to the selected id.
        if not self.opened or not self.intervals or self.omitted_newer:
            return
        if (self.snapshot or {}).get('journal_state') != 'ready' or not self.selected:
            return
        try:
            page = read_history(self.config.journal_path, self.selected, limit=self.page, before_id=None)
        except (OSError, sqlite3.Error, ValueError):
            self._reset_history()
            self.history_state = 'broken'
            self.history_done = True
            return
        if page.get('project_id') not in (None, self.config.project_id) or page.get('journal_state') != 'ready':
            self._reset_history()
            self.history_state = page.get('journal_state', 'broken')
            self.history_done = True
            return
        rows = page.get('intervals') or []
        known = {item.get('id'): index for index, item in enumerate(self.intervals)}
        fresh = []
        for row in rows:
            index = known.get(row.get('id'))
            if index is not None:
                self.intervals[index] = row
                break
            fresh.append(row)
        else:
            return
        if fresh:
            self.intervals = fresh + self.intervals
            self.row += len(fresh)
            self.scroll += len(fresh)
        self._trim_history()

    def _trim_history(self):
        cap = max(self.page * 3, 1)
        count = len(self.intervals)
        if count <= cap:
            return
        center = min(max(self.row, 0), count - 1)
        start = max(0, center - cap // 2)
        end = min(count, start + cap)
        start = max(0, end - cap)
        if start > 0:
            self.omitted_newer = True
        if end < count:
            self.history_done = False
            self.before_id = self.intervals[end - 1].get('id')
        self.intervals = self.intervals[start:end]
        self.row -= start
        self.scroll = max(0, self.scroll - start)

    def _show_newest(self):
        self._reset_history()
        self._ensure_index(0)

    def _reset_history(self):
        self.intervals = []
        self.before_id = None
        self.history_done = False
        self.history_state = 'ready'
        self.omitted_newer = False
        self.row = 0
        self.scroll = 0
        self._keep_id = None

    def _title(self):
        snap = self.snapshot or self._closed('unread')
        return f"WatchDog  {snap.get('project_id', '')}    journal={snap.get('journal_state', 'unread')}"

    def _now(self):
        generated = (self.snapshot or {}).get('generated_at')
        try:
            return parse_stamp(generated)
        except (TypeError, ValueError):
            return utc_now()

    def _age(self, item):
        last = item.get('last_result') or {}
        stamp = last.get('last_checked_at')
        generated = (self.snapshot or {}).get('generated_at')
        if not stamp or not generated:
            return '-'
        try:
            return age_text((parse_stamp(generated) - parse_stamp(stamp)).total_seconds())
        except (TypeError, ValueError):
            return '-'

    def _facts(self, last):
        parts = [f"samples  {last.get('samples_count')}"]
        if last.get('duration_avg_ms') is not None:
            parts.append(f"avg  {duration_text(last['duration_avg_ms'])}")
        if last.get('max_gap_ms') is not None:
            parts.append(f"gap  {duration_text(last['max_gap_ms'])}")
        return '    '.join(parts)

    def _closed(self, state, moment=None):
        moment = moment or utc_now()
        from .model import stamp
        return {
            'project_id': self.config.project_id, 'journal_state': state, 'checks': [],
            'generated_at': stamp(moment),
        }


class VisualClosed(BaseException):
    """Stop the viewer and let curses restore the terminal."""


def run_visual(config, screen=None, *, refresh=REFRESH_SECONDS, page=PAGE):
    if not isinstance(refresh, (int, float)) or refresh < 1:
        refresh = REFRESH_SECONDS
    if screen is None:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print('visual: not a terminal; use status or history', file=sys.stderr)
            return 2
        try:
            load_curses()
        except ImportError:
            extra = ' Install the optional visual extra.' if sys.platform == 'win32' else ''
            print(f'visual: terminal interface is unavailable.{extra} Use status or history', file=sys.stderr)
            return 2
        return terminal_main(lambda window: _loop(
            config, CursesScreen(window, load_curses()), refresh, page,
        ))
    try:
        return _loop(config, screen, refresh, page)
    except KeyboardInterrupt:
        return 0


def terminal_main(func):
    previous = []
    def stop(_signum, _frame):
        raise VisualClosed
    for name in ('SIGTERM', 'SIGHUP'):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous.append((sig, signal.signal(sig, stop)))
        except (ValueError, OSError):
            continue
    try:
        curses = load_curses()
        try:
            return curses.wrapper(func)
        except (KeyboardInterrupt, VisualClosed):
            return 0
    finally:
        for sig, handler in previous:
            signal.signal(sig, handler)


def _loop(config, screen, refresh, page):
    board = Board(config, page=page)
    try:
        board.refresh()
        # A key resets the wait, not the deadline. Held arrows cannot postpone a read forever.
        deadline = time.monotonic() + refresh
        while True:
            rows, cols = screen.size()
            screen.draw(board.lines(rows, cols))
            remaining = deadline - time.monotonic()
            key = screen.get_key(remaining if remaining > 0 else 0)
            if key == 'quit':
                return 0
            if key is None or key == 'refresh' or time.monotonic() >= deadline:
                board.refresh()
                deadline = time.monotonic() + refresh
            if key and key != 'refresh':
                board.handle(key)
    finally:
        screen.close()


class CursesScreen:
    def __init__(self, window, curses):
        self.window = window
        self.curses = curses
        self.colors = load_colors(curses)
        window.keypad(True)

    def size(self):
        rows, cols = self.window.getmaxyx()
        return rows, cols

    def draw(self, lines):
        rows, cols = self.size()
        width = max(0, cols - 1)
        self.window.erase()
        for index, line in enumerate(lines[:max(0, rows)]):
            self._draw_line(index, clip(line, width))
        try:
            self.window.noutrefresh()
            self.curses.doupdate()
        except self.curses.error:
            pass

    def _draw_line(self, y, text):
        if not text:
            return
        if not self.colors:
            try:
                self.window.addnstr(y, 0, text, len(text))
            except self.curses.error:
                pass
            return
        column = 0
        cursor = 0
        pieces = []
        for start, end, token in line_colors(text):
            if start > cursor:
                piece = text[cursor:start]
                pieces.append((column, piece, 0))
                column += display_width(piece)
            piece = text[start:end]
            pieces.append((column, piece, self.colors.get(token, 0)))
            column += display_width(piece)
            cursor = end
        if cursor < len(text):
            pieces.append((column, text[cursor:], 0))
        for x, piece, attr in pieces:
            try:
                self.window.addnstr(y, x, piece, len(piece), attr)
            except self.curses.error:
                pass

    def get_key(self, timeout):
        self.window.timeout(int(timeout * 1000))
        key = self.window.getch()
        # Git Bash sends arrows and paging as Esc sequences. A lone Esc is Back.
        # A console scan code is 0 or 224 followed by a numeric code.
        if key == 27:
            return self._escape_sequence()
        if key in (0, 224):
            return self._scan_arrow()
        return translate_key(self.curses, key)

    def _soon(self, deadline):
        while time.monotonic() < deadline:
            started = time.monotonic()
            self.window.timeout(max(1, int((deadline - started) * 1000)))
            key = self.window.getch()
            if key != -1:
                return key
            # A console that ignores the timeout must not spin.
            if time.monotonic() - started < 0.005:
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))
        return -1

    def _escape_sequence(self):
        deadline = time.monotonic() + 0.25
        nxt = self._soon(deadline)
        if nxt not in (ord('['), ord('O')):
            return 'back'
        body = []
        final = -1
        for _ in range(12):
            final = self._soon(deadline)
            if final == -1:
                return 'back'
            if 0x40 <= final <= 0x7E:
                break
            body.append(chr(final))
        arrows = {ord('A'): 'up', ord('B'): 'down', ord('C'): 'right', ord('D'): 'back'}
        if final in arrows:
            return arrows[final]
        if final == ord('~'):
            code = ''.join(body).split(';')[0]
            if code == '5':
                return 'pageup'
            if code == '6':
                return 'pagedown'
        return 'back'

    def _scan_arrow(self):
        deadline = time.monotonic() + 0.25
        return {72: 'up', 80: 'down', 75: 'back', 77: 'right', 73: 'pageup', 81: 'pagedown'}.get(self._soon(deadline))

    def close(self):
        return None
