"""Render Windows frames and their cursor together through the terminal."""

import sys

from .model import _char_width


_ENABLE_PROCESSED_OUTPUT = 0x0001
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_STYLES = {
    'header': '1;96', 'key': '38;2;192;192;192', 'value': '92',
    'missing': '38;2;176;176;176', 'env': '95', 'changed': '1;97', 'white': '97',
    'warn': '93', 'error': '91', 'hint': '2;97',
    'add': '92', 'remove': '91', 'chosen': '1;30;46',
}
_SELECTED = ';48;2;38;38;38'


def open_windows_output():
    if sys.platform != 'win32':
        return None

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
    return WindowsOutput(stream, lambda: kernel.SetConsoleMode(handle, mode.value))


class WindowsOutput:
    def __init__(self, stream, restore_mode):
        self.stream = stream
        self.restore_mode = restore_mode

    def draw(self, lines, caret, rows, cols):
        # Mixing console-buffer writes with terminal commands lets ConPTY
        # replay the repaint after the cursor command. Send one frame instead.
        frame = ['\x1b[?25l']
        for row in range(rows):
            line = lines[row] if row < len(lines) else ''
            frame.extend((f'\x1b[{row + 1};1H', _render_line(line, max(0, cols - 1))))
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


def _render_line(line, width):
    used = 0
    end = 0
    for ch in line:
        used += _char_width(ch)
        if used > width:
            break
        end += 1
    selected = _SELECTED if getattr(line, 'marked', False) else ''
    base = f'\x1b[0{selected}m'
    parts = [base, '\x1b[K']
    offset = 0
    for start, stop, name in getattr(line, 'spans', ()):
        if start >= end:
            break
        parts.extend((line[offset:start], f'\x1b[0;{_STYLES.get(name, "39")}{selected}m',
                      line[start:min(stop, end)], base))
        offset = stop
    parts.extend((line[offset:end], '\x1b[0m'))
    return ''.join(parts)
