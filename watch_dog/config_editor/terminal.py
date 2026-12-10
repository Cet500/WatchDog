"""Curses front end. The model decides what the keys mean."""

import signal
import sys
import time

from ..terminal_output import open_windows_output
from .model import EditorModel


_WINDOWS_STYLES = {
    'header': '1;96', 'key': '38;2;192;192;192', 'value': '92',
    'missing': '38;2;176;176;176', 'env': '95', 'changed': '1;97', 'white': '97',
    'warn': '93', 'error': '91', 'hint': '2;97',
    'add': '92', 'remove': '91', 'chosen': '1;30;46',
}


class EditorClosed(BaseException):
    """Leave the wrapper so curses can restore the terminal."""


def load_curses():
    import curses
    return curses


def run_editor(session, screen=None):
    model = EditorModel(session)
    if screen is None:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print(f'config-edit: not a terminal: {session.path}', file=sys.stderr)
            return 2
        try:
            load_curses()
        except ImportError:
            extra = ' Install the optional config-editor extra.' if sys.platform == 'win32' else ''
            print(f'config-edit: terminal interface is unavailable.{extra}', file=sys.stderr)
            return 2
        return terminal_main(lambda window: _run_in_terminal(model, window))
    try:
        return _loop(model, screen)
    except KeyboardInterrupt:
        return 0


def terminal_main(func):
    previous = []

    def stop(_signum, _frame):
        raise EditorClosed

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
        except (KeyboardInterrupt, EditorClosed):
            return 0
    finally:
        for sig, handler in previous:
            signal.signal(sig, handler)


def _run_in_terminal(model, window):
    curses = load_curses()
    screen = CursesScreen(window, curses)
    screen.windows_output = open_windows_output(window, curses, _WINDOWS_STYLES)
    return _loop(model, screen)


def _loop(model, screen):
    try:
        while not model.done:
            lines = model.lines(*screen.size())
            screen.draw(lines, model.caret_at)
            model.handle(screen.get_event(model.mode))
        return model.exit_code
    finally:
        screen.close()


class CursesScreen:
    def __init__(self, window, curses):
        self.window = window
        self.curses = curses
        self.windows_output = None
        self.closed = False
        self.previous_cursor = None
        self.cursor_visible = False
        self.colors, self.bar, self.bar_colors = _load_colors(curses)
        window.keypad(True)
        try:
            self.previous_cursor = curses.curs_set(0)
        except curses.error:
            pass
        try:
            window.leaveok(True)
        except curses.error:
            pass

    def size(self):
        rows, cols = self.window.getmaxyx()
        return rows, cols

    def draw(self, lines, caret=None):
        rows, cols = self.size()
        if self.windows_output is not None:
            self.windows_output.draw(lines, caret, rows, cols)
            return
        width = max(0, cols - 1)
        self.window.erase()
        for index, line in enumerate(lines[:max(0, rows)]):
            self._clear_line(index)
            self._draw_line(index, line, width)
        try:
            self._stage_cursor(caret)
            self.window.noutrefresh()
            self.curses.doupdate()
        except self.curses.error:
            pass

    def _stage_cursor(self, caret):
        self.window.leaveok(caret is None)
        if caret is not None:
            self.window.move(*caret)
        visible = caret is not None
        if visible != self.cursor_visible:
            self.cursor_visible = visible
            try:
                self.curses.curs_set(int(visible))
            except self.curses.error:
                pass

    def get_event(self, mode):
        self.window.timeout(-1)
        try:
            key = self.window.get_wch()
        except self.curses.error:
            return None
        return self._event(key, mode)

    def close(self):
        self.closed = True
        try:
            if self.windows_output is not None:
                self.windows_output.close(self.previous_cursor != 0)
        finally:
            if self.previous_cursor is not None:
                try:
                    self.curses.curs_set(self.previous_cursor)
                except self.curses.error:
                    pass

    def _clear_line(self, y):
        try:
            self.window.move(y, 0)
            self.window.clrtoeol()
        except self.curses.error:
            pass

    def _draw_line(self, y, line, width):
        if width <= 0:
            return
        text = str(line)[:width]
        marked = bool(getattr(line, 'marked', False))
        spans = getattr(line, 'spans', ())
        if marked and self.bar:
            shown = text.ljust(width)
            palette = self.bar_colors
            base = self.bar
        elif marked:
            self._write(y, 0, text.ljust(width), width, self.curses.A_REVERSE)
            return
        else:
            shown = text
            palette = self.colors
            base = 0
        if not spans:
            self._write(y, 0, shown, width, base)
            return
        cuts = {0, len(shown)}
        for start, end, _name in spans:
            cuts.add(max(0, min(len(text), start)))
            cuts.add(max(0, min(len(text), end)))
        points = sorted(cuts)
        for start, end in zip(points, points[1:]):
            attr = base
            for span_start, span_end, name in spans:
                if span_start <= start and end <= span_end:
                    attr = palette.get(name, base)
                    break
            self._write(y, start, shown[start:end], width, attr)

    def _write(self, y, x, text, width, attr):
        if x >= width or not text:
            return
        piece = text[:width - x]
        try:
            self.window.addnstr(y, x, piece, len(piece), attr)
        except self.curses.error:
            pass

    def _event(self, key, mode):
        curses = self.curses
        if key == getattr(curses, 'KEY_RESIZE', 'KEY_RESIZE'):
            return 'resize'
        if isinstance(key, str):
            if key == '\x1b':
                return self._escape(mode)
            if key in ('\n', '\r'):
                return 'enter'
            if key in ('\b', '\x7f'):
                return 'backspace' if mode in ('edit', 'add_text') else 'back'
            if mode in ('edit', 'add_text') and key.isprintable():
                return ('text', key)
            return _command(key)
        if key in (curses.KEY_UP, getattr(curses, 'KEY_A2', -1)):
            return 'up'
        if key in (curses.KEY_DOWN, getattr(curses, 'KEY_C2', -1)):
            return 'down'
        if key in (curses.KEY_LEFT, getattr(curses, 'KEY_B1', -1)):
            return 'left'
        if key in (curses.KEY_RIGHT, getattr(curses, 'KEY_B3', -1)):
            return 'right'
        if mode in ('edit', 'add_text'):
            # PDCurses reports keypad variants for non-enhanced Windows keys.
            if key in (getattr(curses, 'KEY_HOME', -1), getattr(curses, 'KEY_A1', -1)):
                return 'home'
            if key in (getattr(curses, 'KEY_END', -1), getattr(curses, 'KEY_C1', -1)):
                return 'end'
            if key in (getattr(curses, 'KEY_DC', -1), getattr(curses, 'PADSTOP', -1)):
                return 'delete'
        if key in (getattr(curses, 'KEY_ENTER', 10), 10, 13):
            return 'enter'
        if key in (getattr(curses, 'KEY_BACKSPACE', 127), 127, 8):
            return 'backspace' if mode in ('edit', 'add_text') else 'back'
        if key == 27:
            return self._escape(mode)
        return None

    def _escape(self, mode):
        deadline = time.monotonic() + 0.05
        nxt = self._soon(deadline)
        if nxt in (None, -1):
            return 'back'
        if isinstance(nxt, str) and nxt in ('[', 'O'):
            final = self._soon(deadline)
            arrows = {'A': 'up', 'B': 'down', 'C': 'right', 'D': 'left'}
            if isinstance(final, str) and final in arrows:
                return arrows[final]
            if mode in ('edit', 'add_text'):
                if final == 'H':
                    return 'home'
                if final == 'F':
                    return 'end'
                if nxt == '[' and final in ('1', '3', '4', '7', '8') and self._soon(deadline) == '~':
                    return {'1': 'home', '3': 'delete', '4': 'end', '7': 'home', '8': 'end'}[final]
        return 'back' if mode not in ('edit', 'add_text') else None

    def _soon(self, deadline):
        while time.monotonic() < deadline:
            self.window.timeout(max(1, int((deadline - time.monotonic()) * 1000)))
            try:
                return self.window.get_wch()
            except self.curses.error:
                return None
        return None


def _command(key):
    mapped = {
        'q': 'quit', 's': 'save', 'a': 'add', 'd': 'delete',
        'y': 'yes', 'n': 'no', 'r': 'reload', 'l': 'lang', 'u': 'undo',
    }
    return mapped.get(key.lower())


def _load_colors(curses):
    try:
        if not curses.has_colors():
            return {}, 0, {}
        curses.start_color()
    except curses.error:
        return {}, 0, {}
    background = curses.COLOR_BLACK
    try:
        curses.use_default_colors()
        background = -1
    except curses.error:
        background = curses.COLOR_BLACK
    property_color = 250 if getattr(curses, 'COLORS', 0) >= 256 else curses.COLOR_WHITE
    pairs = (
        ('header', curses.COLOR_CYAN, background, curses.A_BOLD),
        ('key', property_color, background, 0),
        ('value', curses.COLOR_GREEN, background, 0),
        ('missing', 252 if getattr(curses, 'COLORS', 0) >= 256 else curses.COLOR_WHITE, background, curses.A_DIM),
        ('env', curses.COLOR_MAGENTA, background, curses.A_BOLD),
        ('changed', curses.COLOR_WHITE, background, curses.A_BOLD),
        ('white', curses.COLOR_WHITE, background, 0),
        ('warn', curses.COLOR_YELLOW, background, 0),
        ('error', curses.COLOR_RED, background, 0),
        ('hint', curses.COLOR_WHITE, background, curses.A_DIM),
        ('add', curses.COLOR_GREEN, background, 0),
        ('remove', curses.COLOR_RED, background, 0),
        ('chosen', curses.COLOR_BLACK, curses.COLOR_CYAN, curses.A_BOLD),
    )
    colors = {}
    bar_colors = {}
    try:
        for index, (name, foreground, pair_background, extra) in enumerate(pairs, 1):
            curses.init_pair(index, foreground, pair_background)
            colors[name] = curses.color_pair(index) | extra
        plain = -1 if background == -1 else curses.COLOR_WHITE
        gray = _selection_background(curses)
        curses.init_pair(len(pairs) + 1, plain, gray)
        bar = curses.color_pair(len(pairs) + 1)
        colors['bar'] = bar
        for offset, (name, foreground, _pair_background, extra) in enumerate(pairs, len(pairs) + 2):
            if name == 'chosen':
                continue
            curses.init_pair(offset, foreground, gray)
            bar_colors[name] = curses.color_pair(offset) | extra
    except curses.error:
        return {}, 0, {}
    return colors, bar, bar_colors


def _selection_background(curses):
    """Same dark gray bar as Visual: #262626, or the 16-color gray."""
    count = getattr(curses, 'COLORS', 0) or 0
    if count >= 256:
        return 235
    if count >= 16:
        return 8
    return getattr(curses, 'COLOR_BLUE', curses.COLOR_BLACK)
