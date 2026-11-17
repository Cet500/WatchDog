"""Write each curses key code as it arrives. Quit with q."""
import os
import sys
import time
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / 'artifacts' / 'key-dump.txt'


def console_mode():
    if sys.platform != 'win32':
        return 'not-windows'
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    handle = kernel.GetStdHandle(-10)
    mode = ctypes.c_uint()
    if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
        return f'GetConsoleMode failed {ctypes.get_last_error()}'
    value = mode.value
    flags = []
    for bit, name in (
        (0x0001, 'processed'),
        (0x0002, 'line'),
        (0x0004, 'echo'),
        (0x0008, 'window'),
        (0x0010, 'mouse'),
        (0x0020, 'insert'),
        (0x0040, 'quick_edit'),
        (0x0080, 'extended'),
        (0x0100, 'auto_position'),
        (0x0200, 'virtual_terminal_input'),
    ):
        if value & bit:
            flags.append(name)
    return f'0x{value:04x} {" ".join(flags)}'


def main():
    try:
        import curses
    except ImportError:
        print('curses unavailable. Install the visual extra.', file=sys.stderr)
        return 2
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print('key dump needs a terminal', file=sys.stderr)
        return 2
    OUT.parent.mkdir(parents=True, exist_ok=True)
    header = [
        f'python={sys.version.split()[0]}',
        f'term={os.environ.get("TERM", "")}',
        f'msystem={os.environ.get("MSYSTEM", "")}',
        f'term_program={os.environ.get("TERM_PROGRAM", "")}',
        f'mode_before={console_mode()}',
    ]
    OUT.write_text('\n'.join(header) + '\n', encoding='utf-8')

    def run(window):
        window.keypad(True)
        window.timeout(-1)
        started = time.monotonic()
        with OUT.open('a', encoding='utf-8') as handle:
            handle.write(f'mode_inside={console_mode()}\n')
            handle.flush()
            window.erase()
            window.addstr(0, 0, 'Up Down Left Right  PgUp PgDn  Esc Enter Space  then q')
            window.addstr(1, 0, str(OUT))
            window.refresh()
            while True:
                key = window.getch()
                try:
                    name = curses.keyname(key).decode('ascii', 'replace')
                except Exception:
                    name = ''
                shown = chr(key) if 32 <= key <= 126 else ''
                handle.write(f'{time.monotonic() - started:8.3f}  {key:6d}  {name}  {shown}\n')
                handle.flush()
                window.move(3, 0)
                window.clrtoeol()
                window.addstr(3, 0, f'{key} {name} {shown}')
                window.refresh()
                if key in (ord('q'), ord('Q')):
                    break

    curses.wrapper(run)
    print(OUT)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
