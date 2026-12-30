"""Render Windows frames and their cursor together through the terminal."""

import sys
import unicodedata
from itertools import groupby


_ENABLE_PROCESSED_OUTPUT = 0x0001
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_SELECTED = ';48;2;38;38;38'


def open_windows_output(window, curses, styles):
    if sys.platform != 'win32':
        return None

    # Finish PDCurses setup before enabling VT output on its active buffer.
    # Its first refresh can otherwise reset the console mode or repaint a frame.
    window.noutrefresh()
    curses.doupdate()

    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL('kernel32')
    kernel.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)

    # PDCurses can switch buffers. CONOUT$ refers to the currently active one.
    try:
        stream = open('CONOUT$', 'w', encoding='utf-8')
    except OSError:
        return None
    handle = msvcrt.get_osfhandle(stream.fileno())
    mode = wintypes.DWORD()
    if not kernel.GetConsoleMode(handle, ctypes.byref(mode)) or not kernel.SetConsoleMode(
        handle, mode.value | _ENABLE_PROCESSED_OUTPUT | _ENABLE_VIRTUAL_TERMINAL_PROCESSING,
    ):
        stream.close()
        return None
    return WindowsOutput(stream, lambda: kernel.SetConsoleMode(handle, mode.value), styles)


class WindowsOutput:
    def __init__(self, stream, restore_mode, styles):
        self.stream = stream
        self.restore_mode = restore_mode
        self.styles = styles

    def draw(self, lines, caret, rows, cols):
        # Mixing console-buffer writes with terminal commands lets ConPTY
        # replay the repaint after the cursor command. Send one frame instead.
        frame = ['\x1b[?25l']
        for row in range(rows):
            line = lines[row] if row < len(lines) else ''
            frame.extend((f'\x1b[{row + 1};1H', _render_line(line, max(0, cols - 1), self.styles)))
        if caret is not None:
            row, column = caret
            frame.append(f'\x1b[{row + 1};{column + 1}H\x1b[?25h')
        self._write(''.join(frame))

    def close(self, visible):
        try:
            self._write('\x1b[0m\x1b[?25h' if visible else '\x1b[0m\x1b[?25l')
        finally:
            self.restore_mode()
            self.stream.close()

    def _write(self, command):
        self.stream.write(command)
        self.stream.flush()


def _cell_width(ch):
    if not ch.isprintable() or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def input_window(text, caret, width, start):
    """Show at most width cells. The terminal reserves one more for the end cursor."""
    if width <= 0:
        return '', 0, 0
    caret = min(max(0, caret), len(text))
    start = min(max(0, start), caret)
    offsets = [0]
    for ch in text:
        offsets.append(offsets[-1] + _cell_width(ch))
    if offsets[-1] <= width:
        start = 0
    # In the middle, keep the full character under the caret visible as well.
    edge = offsets[min(caret + 1, len(text))]
    while start < caret and edge - offsets[start] > width:
        start += 1
    end = start
    while end < len(text) and offsets[end + 1] - offsets[start] <= width:
        end += 1
    shown = ''.join(ch for ch in text[start:end] if ch.isprintable())
    return shown, offsets[caret] - offsets[start], start


def _render_line(line, width, styles):
    used = 0
    end = 0
    for ch in line:
        used += _cell_width(ch)
        if used > width:
            break
        end += 1
    selected = _SELECTED if getattr(line, 'marked', False) else ''
    base = f'\x1b[0{selected}m'
    parts = [base, '\x1b[K']
    attributes = [''] * end
    for start, stop, name in getattr(line, 'spans', ()):
        style = styles.get(name)
        if style is not None:
            for index in range(max(0, start), min(stop, end)):
                attributes[index] = style
    current = ''
    for style, run in groupby(zip(line[:end], attributes), key=lambda item: item[1]):
        if style != current:
            parts.append(f'\x1b[0;{style}{selected}m' if style else base)
            current = style
        parts.append(''.join(ch for ch, _ in run))
    parts.append('\x1b[0m')
    return ''.join(parts)
