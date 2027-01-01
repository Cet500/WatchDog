"""Terminal viewer. A separate process; it only reads the public journal interface."""
import re
import signal
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime, timezone
from .model import parse_stamp, utc_now
from .reader import read_history, read_snapshot
from .terminal_output import open_windows_output


PAGE = 40  # journal rows read at a time; the screen height is separate
REFRESH_SECONDS = 2.0
HINT_LIST = 'up down  left right  Enter  m metrics  p processes  q'
HINT_DETAIL = 'up down history  Esc  q'
# check fits the longer installed ids. duration/min/max fit "999.99 ms".
# A narrow window scrolls this row; it does not drop columns.
COLUMNS = (
    ('check', 24), ('state', 13), ('status', 8), ('reason', 16),
    ('min', 10), ('duration', 10), ('max', 10), ('age', 6),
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
_WINDOWS_STYLES = {'green': '32', 'yellow': '93', 'red': '31', 'magenta': '95', 'gray': '90'}
_WINDOWS_STYLES.update({name: _WINDOWS_STYLES[color] for name, color in COLOR_OF.items()})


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
        return _with_spans(value, ''.join(out))
    trimmed = list(out)
    trimmed_used = used
    while trimmed and trimmed_used + 1 > width:
        trimmed_used -= char_width(trimmed[-1])
        trimmed.pop()
    if trimmed:
        return _with_spans(value, ''.join(trimmed) + '…', keep=len(trimmed))
    if out:
        return _with_spans(value, ''.join(out), keep=len(out))
    return '…'


class Painted(str):
    """Visible text plus color spans. It still behaves as that text."""

    def __new__(cls, text, spans=(), marked=False, *, past_ok=False):
        line = str.__new__(cls, text)
        line.spans = tuple(spans)
        line.marked = bool(marked)
        line.past_ok = past_ok
        return line


def _with_spans(source, text, keep=None):
    spans = getattr(source, 'spans', ())
    marked = bool(getattr(source, 'marked', False))
    past_ok = getattr(source, 'past_ok', False)
    if not spans and not marked and not past_ok:
        return text
    limit = len(text) if keep is None else keep
    kept = tuple((start, min(end, limit), token) for start, end, token in spans if start < limit)
    if keep is None and text == source and kept == spans:
        return source
    return Painted(text, kept, marked, past_ok=past_ok)


def cell(value, width):
    if width <= 0:
        return ''
    text = clip(value, width)
    return text + ' ' * max(0, width - display_width(text))


def slice_width(text, start, width):
    """Take a display-column window. A wide character is not split.

    The visible half of a cut character becomes a space, so later columns
    stay under an ASCII header.
    """
    if width <= 0:
        return ''
    chars = list(text)
    index = 0
    skipped = 0
    while index < len(chars) and skipped < start:
        skipped += char_width(chars[index])
        index += 1
    out = []
    used = 0
    overhang = skipped - start
    if overhang > 0:
        pad = min(overhang, width)
        out.append(' ' * pad)
        used += pad
    while index < len(chars):
        needed = char_width(chars[index])
        if used + needed > width:
            if needed > 1 and used < width:
                out.append(' ')
            break
        out.append(chars[index])
        used += needed
        index += 1
    return ''.join(out)


def table_body(values):
    return '  '.join(cell(values.get(name, ''), size) for name, size in COLUMNS)


def table_offsets():
    """Start of each column in the table body, and the body width."""
    offsets = []
    pos = 0
    last = len(COLUMNS) - 1
    for index, (_name, size) in enumerate(COLUMNS):
        offsets.append(pos)
        pos += size
        if index != last:
            pos += 2
    return offsets, pos


# Min and max are extra facts beside the last duration. Gray keeps them out of the way.
QUIET_COLUMNS = frozenset({'min', 'max'})


def visible_char_span(text, pan, room, start, end):
    """Character span inside a sliced window for original display columns [start, end)."""
    if room <= 0 or end <= start:
        return None
    chars = list(text)
    index = 0
    skipped = 0
    while index < len(chars) and skipped < pan:
        skipped += char_width(chars[index])
        index += 1
    visible = 0
    used = 0
    pos = skipped
    span_start = None
    span_end = None
    overhang = skipped - pan
    if overhang > 0:
        pad = min(overhang, room)
        for offset in range(pad):
            cell_pos = pan + offset
            if start <= cell_pos < end:
                if span_start is None:
                    span_start = visible
                span_end = visible + 1
            visible += 1
        used += pad
        pos = pan + pad
    while index < len(chars):
        needed = char_width(chars[index])
        if used + needed > room:
            if needed > 1 and used < room and start <= pos < end:
                if span_start is None:
                    span_start = visible
                span_end = visible + 1
            break
        if pos < end and pos + needed > start:
            if span_start is None:
                span_start = visible
            span_end = visible + 1
        visible += 1
        used += needed
        pos += needed
        index += 1
    if span_start is None:
        return None
    return span_start, span_end


def quiet_spans(body, pan, room, marker):
    offsets, _width = table_offsets()
    origin = len(marker)
    spans = []
    for (name, size), start in zip(COLUMNS, offsets):
        if name not in QUIET_COLUMNS:
            continue
        found = visible_char_span(body, pan, room, start, start + size)
        if found is None:
            continue
        first, last = found
        if last > first:
            spans.append((origin + first, origin + last, 'gray'))
    return spans


def table_line(values, width, selected, pan=0, *, header=False):
    marker = '> ' if selected else '  '
    body = table_body(values)
    room = max(0, width - display_width(marker))
    text = marker + slice_width(body, pan, room)
    if header:
        # The column names are a header, the same gray line as the other tables.
        return Painted(text, ((0, len(text), 'gray'),), False)
    # The selected list row keeps a dark gray bar. The marker stays.
    return Painted(text, quiet_spans(body, pan, room, marker), selected,
                   past_ok=values.get('state') in ('stale', 'clock_invalid'))


def translate_key(curses, key, mode=None):
    if key == -1:
        return None
    if key == getattr(curses, 'KEY_RESIZE', -2):
        return 'resize'
    finding = mode == 'find'
    # PowerShell reports arrows as KEY_UP. Git Bash (mintty) reports the keypad names.
    if key in (curses.KEY_UP, getattr(curses, 'KEY_A2', -1)):
        return 'up'
    if key in (curses.KEY_DOWN, getattr(curses, 'KEY_C2', -1)):
        return 'down'
    if key in (getattr(curses, 'KEY_LEFT', -3), getattr(curses, 'KEY_B1', -1)):
        return 'left'
    if key in (getattr(curses, 'KEY_RIGHT', -4), getattr(curses, 'KEY_B3', -1)):
        return 'right'
    if finding and key in (getattr(curses, 'KEY_HOME', -5), getattr(curses, 'KEY_A1', -1)):
        return 'home'
    if finding and key in (getattr(curses, 'KEY_END', -6), getattr(curses, 'KEY_C1', -1)):
        return 'end'
    if finding and key in (getattr(curses, 'KEY_DC', -7), getattr(curses, 'PADSTOP', -1)):
        return 'delete'
    # Left and right scroll the list. Backspace still leaves the open check.
    # Space confirms a row. In the find field it is text, and Enter only closes the field.
    if key in (getattr(curses, 'KEY_ENTER', 10), 10, 13) or (key == ord(' ') and not finding):
        return 'enter'
    if key in (getattr(curses, 'KEY_BACKSPACE', 127), 127, 8):
        return 'backspace' if finding else 'back'
    if key in (curses.KEY_PPAGE, getattr(curses, 'KEY_A3', -1)):
        return 'pageup'
    if key in (curses.KEY_NPAGE, getattr(curses, 'KEY_C3', -1)):
        return 'pagedown'
    if finding and isinstance(key, int) and 32 <= key <= 126:
        return ('text', chr(key))
    if key in (ord('q'), ord('Q')):
        return 'quit'
    if key in (ord('r'), ord('R')):
        return 'refresh'
    if key in (ord('m'), ord('M')):
        return 'metrics'
    if key in (ord('p'), ord('P')):
        return 'processes'
    if key in (ord('f'), ord('F')):
        return 'find'
    if key in (9, getattr(curses, 'KEY_TAB', -1)):
        return 'tab'
    if key in (ord('+'), ord('=')):
        return 'zoom-in'
    if key == ord('-'):
        return 'zoom-out'
    return None


def display_time(moment, zone):
    # Local time must follow the offset at the observation, including DST changes.
    try:
        return moment.astimezone(zone)
    except OSError:
        # Windows cannot query historical offsets before the epoch when panning.
        return moment.astimezone(datetime.now().astimezone().tzinfo)


def utc_text(value):
    """UTC clock for a stored stamp. Unreadable text stays sanitized, never local."""
    if not isinstance(value, str) or not value.strip():
        return ''
    try:
        moment = parse_stamp(value).astimezone(timezone.utc)
        return moment.strftime('%Y-%m-%dT%H:%M:%SZ')
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return sanitize(value)


def source_clock_lines(last, width):
    """Source time and Core read time. One line when it fits; two on a narrow window."""
    observed = utc_text((last or {}).get('observed_at'))
    if not observed:
        return []
    collected = (last or {}).get('collected_at')
    read_label = 'collected_at' if collected else 'last_checked_at'
    read = utc_text(collected or (last or {}).get('last_checked_at'))
    one = f'  observed_at {observed}'
    if read:
        one += f'  {read_label} {read}'
    if display_width(one) <= width:
        return [_gray(one)]
    lines = [_gray(f'  observed_at {observed}')]
    if read:
        lines.append(_gray(f'  {read_label} {read}'))
    return lines


def clock_text(value, now=None, zone=None):
    if not isinstance(value, str):
        return ''
    try:
        moment = parse_stamp(value)
        local = display_time(moment, zone)
        current = display_time(now or moment, zone)
        if local.date() == current.date():
            return local.strftime('%H:%M:%S')
        if local.year == current.year:
            return local.strftime('%d.%m %H:%M')
        return local.strftime('%d.%m.%Y %H:%M')
    except (TypeError, ValueError, OverflowError):
        return ''


def pad_width(text, width):
    gap = width - display_width(text)
    if gap <= 0:
        return clip(text, width)
    return text + ' ' * gap


def _gray(text):
    return Painted(text, ((0, len(text), 'gray'),), False)


def _history_widths(rows):
    time_w = max((display_width(moment) for moment, _status, _reason in rows), default=0)
    status_w = max(
        [display_width('status'), *(display_width(status) for _moment, status, _reason in rows)],
        default=0)
    reason_w = max(
        [display_width('reason'), *(display_width(reason) for _moment, _status, reason in rows)],
        default=0)
    return time_w, status_w, reason_w


def history_header(rows):
    """Gray column names. The clock has no name; status and reason are right-aligned."""
    time_w, status_w, reason_w = _history_widths(rows)
    head = ' ' * time_w + '  ' + f'{"status":>{status_w}}  {"reason":>{reason_w}}'
    return _gray('  ' + head)


def _fit_history(rows, selected, width):
    """Reserve status and reason. Move a long selected range above the table."""
    time_w, status_w, reason_w = _history_widths(rows)
    room = width - status_w - reason_w - 6  # marker and two column gaps
    if time_w <= room:
        return rows, ''
    fitted, focus = [], ''
    for index, (moment, status, reason) in enumerate(rows):
        first, _, last = moment.partition('-')
        # A repeated calendar date can be omitted, but never hide a day change.
        if last and first.rpartition(' ')[0] == last.rpartition(' ')[0]:
            moment = first + '-' + last.rpartition(' ')[2]
        if len(moment) > room:
            if index == selected:
                focus = moment
            end = last or first
            if last and ' ' in first and ' ' not in last:
                # The interval began on a different day and ends today. Keep
                # a range marker without taking space from status or reason.
                day = first.partition(' ')[0]
                choices = (f'{day}→{last}', f'{day[:5]}→{last}', f'{day[:5]}→{last[:5]}',
                           f'→{last}', f'→{last[:5]}')
                end = next((stamp for stamp in choices if len(stamp) <= room), '')
            moment = end if len(end) <= room else ''
        if room < 0:
            # One long reason must not push shorter ones beyond the right edge.
            reason = clip(reason, width - status_w - 6)
        fitted.append((moment, status, reason))
    return fitted, focus


def format_history(rows, selected):
    """One history table: a clock, then status and reason. The chosen row is marked."""
    time_w, status_w, reason_w = _history_widths(rows)
    lines = []
    for index, (moment, status, reason) in enumerate(rows):
        mark = '> ' if index == selected else '  '
        text = f'{mark}{pad_width(moment, time_w)}  {status:>{status_w}}  {reason:>{reason_w}}'
        lines.append(Painted(text, (), index == selected))
    return lines


def duration_lines(last):
    """now/min/max for the check, with avg and gap when the journal has them.

    The header is gray. now stays plain; the other numbers are quiet.
    The probe count is its own line: it is not a duration.
    """
    count = last.get('samples_count')
    if not isinstance(count, int) or count <= 0:
        return []
    cells = [('now', '-' if last.get('duration_ms') is None else duration_text(last['duration_ms']))]
    minimum, maximum = last.get('duration_min_ms'), last.get('duration_max_ms')
    if minimum is not None and maximum is not None:
        cells.append(('min', duration_text(minimum)))
        cells.append(('max', duration_text(maximum)))
    if last.get('duration_avg_ms') is not None:
        cells.append(('avg', duration_text(last['duration_avg_ms'])))
    if last.get('max_gap_ms') is not None:
        cells.append(('gap', duration_text(last['max_gap_ms'])))
    label = 'duration'
    widths = [max(len(name), display_width(value)) for name, value in cells]
    row = f'  {label:<{len(label)}} '
    header = ' ' * len(row)
    spans = []
    for index, ((name, value), width) in enumerate(zip(cells, widths)):
        if index:
            row += '  '
            header += '  '
        shown = f'{value:>{width}}'
        if name != 'now':
            spans.append((len(row), len(row) + len(shown), 'gray'))
        row += shown
        header += f'{name:>{width}}'
    probe = f'{count} probe' if count == 1 else f'{count} probes'
    return [_gray(header), Painted(row, tuple(spans), False), f'  {probe}']


def byte_text(value):
    """Disk space for a person. 1024-based, so the number matches the drive.

    A value that does not fit in a float is left unformatted. The caller keeps
    the stored text instead of closing the screen.
    """
    size = int(value)
    try:
        number = float(size)
    except OverflowError:
        return None
    if number < 0 or number == float('inf'):
        return None
    units = ('B', 'KB', 'MB', 'GB', 'TB', 'PB')
    unit = 0
    while number >= 1024 and unit < len(units) - 1:
        number /= 1024
        unit += 1
    if unit == 0:
        return f'{size} B'
    if number >= 10:
        shown = f'{number:.0f}'
    else:
        shown = f'{number:.1f}'.rstrip('0').rstrip('.')
    return f'{shown} {units[unit]}'


def human_detail(detail):
    """Turn a stored machine detail into a line a person can read. Leave the rest alone."""
    text = '' if detail is None else str(detail).strip()
    match = re.fullmatch(r'free_bytes=(\d+);\s*free_pct=(\d+(?:\.\d+)?)', text)
    if match:
        shown = byte_text(match.group(1))
        if shown is None:
            return text
        percent = match.group(2)
        if '.' in percent:
            percent = percent.rstrip('0').rstrip('.')
        return f'{shown} free, {percent}%'
    match = re.fullmatch(r'age_seconds=(-?\d+)', text)
    if match:
        return f'heartbeat {age_text(int(match.group(1)))}'
    match = re.fullmatch(r'cluster=([A-Za-z]+);\s*indexed=(\d+)', text)
    if match:
        return f'cluster {match.group(1)}, {int(match.group(2))} indexed'
    match = re.fullmatch(r'indexed=(\d+);\s*expected=(\d+)', text)
    if match:
        return f'{int(match.group(1))} indexed, {int(match.group(2))} expected'
    match = re.fullmatch(
        r'path=([^;]+);volume=([^;]+)(?:;mode=(rw|ro))?'
        r'(?:;free_inodes=([0-9]+))?(?:;ext4_base=([0-9]+)\|([^;]+))?', text)
    if match:
        path, volume, mode, free, baseline, source = match.groups()
        if source and source != volume:
            return text
        fields = [mode] if mode else []
        if free:
            fields.append('1 free inode' if free == '1' else f'{free} free inodes')
        if baseline:
            fields.append(f'ext4 baseline {baseline}')
        return '  '.join([*fields, path, volume])
    return text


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


def fit_tail(left, tail, width):
    """Keep the tail on a short line. Clip the left side, not the tail."""
    if width <= 0:
        return ''
    gap = '    '
    if not left:
        return clip(tail, width)
    full = f'{left}{gap}{tail}'
    if display_width(full) <= width:
        return full
    if display_width(tail) >= width:
        return clip(tail, width)
    room = width - display_width(gap) - display_width(tail)
    if room <= 0:
        return clip(tail, width)
    return f'{clip(left, room)}{gap}{tail}'


def line_colors(line):
    # Keep the observation state even when panning hides its column. A check
    # name or detail containing the word "stale" is not a freshness indicator.
    historical = getattr(line, 'past_ok', False)
    return [(m.start(), m.end(), 'gray' if historical and m.group(1) == 'ok' else m.group(1))
            for m in COLOR_WORD.finditer(line)]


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
    mapped = {token: attrs[name] for token, name in COLOR_OF.items()}
    mapped.update(attrs)
    return mapped


def load_bar(curses):
    """Selected-row background: dark gray, with the same light text as the other rows.

    Color 235 is #262626, darker than the teal and neutral so the status colors stay
    as they are on black. A 16-color terminal only has the brighter gray at 8.
    """
    count = getattr(curses, 'COLORS', 0) or 0
    if count >= 256:
        background = 235
    elif count >= 16:
        background = 8
    else:
        background = getattr(curses, 'COLOR_BLUE', None)
    if background is None:
        return 0, {}
    plain = _plain_foreground(curses)
    white = getattr(curses, 'COLOR_WHITE', 7)
    palette = (
        ('green', curses.COLOR_GREEN, False),
        ('yellow', curses.COLOR_YELLOW, True),
        ('red', curses.COLOR_RED, False),
        ('magenta', curses.COLOR_MAGENTA, True),
        ('gray', curses.COLOR_BLACK, True),
    )
    try:
        try:
            bar = _color_attr(curses, 10, plain, background, False)
        except Exception:
            bar = _color_attr(curses, 10, white, background, False)
        attrs = {}
        for number, (name, color, bright) in enumerate(palette, start=11):
            attrs[name] = _color_attr(curses, number, color, background, bright)
    except Exception:
        return 0, {}
    mapped = {token: attrs[name] for token, name in COLOR_OF.items()}
    mapped.update(attrs)
    return bar, mapped


def _plain_foreground(curses):
    try:
        curses.use_default_colors()
        return -1
    except Exception:
        return getattr(curses, 'COLOR_WHITE', 7)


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


def content_width(cols):
    """Usable columns. The terminal keeps the last column for the cursor."""
    return max(0, int(cols) - 1)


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
    width = content_width(cols)
    if hint == HINT_LIST and len(HINT_LIST) > width:
        hint = 'Enter  m metrics  p processes  q' if width >= 32 else 'Enter  m  p  q'
    elif hint == HINT_DETAIL and len(HINT_DETAIL) > width:
        hint = 'Esc  q'
    hint = clip(hint, width)
    if rows <= 0:
        return []
    if rows == 1:
        return [hint]
    footer = 2 if rows >= 6 else 1
    room = rows - footer
    header = [clip(line, width) for line in header]
    if len(header) >= room:
        shown = header[:room]
    else:
        visible = room - len(header)
        start = min(max(0, scroll), max(0, len(items) - visible))
        window = [clip(line, width) for line in items[start:start + visible]]
        shown = header + window
        shown.extend('' for _ in range(room - len(shown)))
    if footer == 2:
        shown.append('')
    shown.append(hint)
    return shown


class Board:
    def __init__(self, config, *, page=PAGE, metrics_path=None, processes_path=None):
        self.config = config
        self.page = page if isinstance(page, int) and 1 <= page <= 10000 else PAGE
        from .metrics.screen import MetricsScreen
        from .processes.screen import ProcessesScreen
        self.metrics = MetricsScreen(metrics_path)
        self.processes = ProcessesScreen(processes_path)
        self.mode = 'checks'
        self.selected = config.checks[0].id if config.checks else None
        self.row = 0
        self.scroll = 0
        self.list_scroll = 0
        self.list_pan = 0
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
        self.caret = None

    def key_mode(self):
        if self.mode == 'processes' and self.processes.finding and not self.processes.opened:
            return 'find'
        return None

    def refresh(self, now=None):
        if self.intervals and 0 <= self.row < len(self.intervals):
            self._keep_id = self.intervals[self.row].get('id')
        moment = now or utc_now()
        try:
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
        finally:
            if self.mode == 'metrics':
                self.metrics.cols = content_width(self.screen_cols)
                self.metrics.refresh(moment)
            elif self.mode == 'processes':
                self.processes.refresh(moment)

    def handle(self, key):
        checks = [item['check_id'] for item in (self.snapshot or {}).get('checks', [])]
        if self.mode == 'metrics':
            if key == 'back':
                self.mode = 'checks'
                return
            if key == 'processes':
                self._open_processes()
                return
            self.metrics.handle(key)
            return
        if self.mode == 'processes':
            if key == 'back' and self.processes.handle_back():
                return
            if key == 'back' and self.processes.close_detail():
                return
            if key == 'back':
                self.mode = 'checks'
                return
            if key == 'metrics' and not self.processes.finding:
                self._open_metrics()
                return
            self.processes.handle(key)
            return
        if key == 'metrics':
            self._open_metrics()
            return
        if key == 'processes':
            self._open_processes()
            return
        if self.opened:
            if key == 'up':
                self._step(-1)
            elif key == 'down':
                self._step(1)
            elif key in ('back', 'left'):
                self.opened = False
            elif key == 'pagedown':
                self._jump(1)
            elif key == 'pageup':
                self._jump(-1)
            return
        if key in ('left', 'right') and (self.snapshot or {}).get('journal_state') == 'ready':
            self._pan(-1 if key == 'left' else 1)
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
        self.caret = None
        if self.mode == 'metrics':
            header, items, scroll, hint = self.metrics.view(rows, cols, self.config.project_id)
            return paint(header, items, scroll, hint, rows, cols)
        if self.mode == 'processes':
            header, items, scroll, hint = self.processes.view(rows, cols, self.config.project_id)
            shown = paint(header, items, scroll, hint, rows, cols)
            column = self.processes.find_column
            if self.processes.finding and not self.processes.opened and shown and cols > 0:
                self.caret = (len(shown) - 1, min(max(0, column), cols - 1))
            return shown
        snap = self.snapshot or self._closed('unread')
        state = snap.get('journal_state', 'unread')
        if state != 'ready':
            body = [self._title(), '', 'No current observation.', '', state]
            if state == 'missing':
                if self.config.checks:
                    body.append('Run watch-dog once with the same --config.')
                if self.metrics.path is not None:
                    body.append('Press m to view metrics.')
                if self.processes.path is not None:
                    body.append('Press p to view processes.')
            return paint(body, [], 0, HINT_LIST, rows, cols)
        if self.opened:
            return self._opened_lines(rows)
        return self._list_lines(rows, cols)

    def _open_metrics(self):
        self.mode = 'metrics'
        self.metrics.cols = content_width(self.screen_cols)
        self.metrics.refresh(utc_now())

    def _open_processes(self):
        self.mode = 'processes'
        self.processes.refresh(utc_now())

    def _values(self, item):
        last = item.get('last_result') or {}
        return {
            'check': item['check_id'],
            'state': item['observation_state'],
            'status': last.get('status') or '-',
            'reason': last.get('reason_code') or '-',
            'duration': self._duration(last.get('duration_ms')),
            'min': self._duration(last.get('duration_min_ms')),
            'max': self._duration(last.get('duration_max_ms')),
            'age': self._age(item),
        }

    def _duration(self, value):
        return '-' if value is None else duration_text(value)

    def _pan(self, direction):
        offsets, width = table_offsets()
        visible = max(0, content_width(self.screen_cols) - 2)
        limit = max(0, width - visible)
        pan = min(self.list_pan, limit)
        if direction > 0:
            nxt = next((offset for offset in offsets if offset > pan), limit)
            pan = limit if nxt > limit else nxt
        else:
            pan = next((offset for offset in reversed(offsets) if offset < pan), 0)
        self.list_pan = pan

    def _list_lines(self, rows, cols):
        _offsets, width = table_offsets()
        draw = content_width(cols)
        visible = max(0, draw - 2)
        self.list_pan = min(self.list_pan, max(0, width - visible))
        names = {name: name for name, _size in COLUMNS}
        header = [self._title(), '', table_line(names, draw, False, self.list_pan, header=True), '']
        checks = (self.snapshot or {}).get('checks', [])
        items = []
        selected = 0
        for index, item in enumerate(checks):
            if item['check_id'] == self.selected:
                selected = index
            items.append(table_line(self._values(item), draw, item['check_id'] == self.selected, self.list_pan))
        visible = visible_slots(rows, len(header))
        self.list_scroll = follow(self.list_scroll, selected, visible, len(items))
        return paint(header, items, self.list_scroll, HINT_LIST, rows, cols)

    def _opened_lines(self, rows):
        header = self._detail_header()
        visible = visible_slots(rows, len(header))
        if visible <= 0:
            # Drop the history section first. Keep the current result during a resize.
            observation = self._detail_header(history=False)
            packed = [line for line in observation if str(line).strip()]
            budget = max(0, content_room(rows) - 1)
            if budget == 1 and len(packed) > 1:
                packed = packed[1:]
            return paint(packed[:budget] + ['Window is too small'], [], 0,
                         HINT_DETAIL, rows, self.screen_cols)
        self._fill_history(visible)
        pairs = self._history_pairs()
        if self.history_state != 'ready':
            header[-1] = f'  {self.history_state}'
            items = []
        elif not pairs:
            header[-1] = '  no history'
            items = []
        else:
            width = content_width(self.screen_cols)
            pairs, focus = _fit_history(pairs, self.row, width)
            if focus and len(focus) <= width:
                title = 'history  ' + focus
                if len(title) <= width:
                    header[-2] = _gray(title)
                else:
                    header[-3:-1] = [_gray('history'), _gray(focus)]
            header[-1] = history_header(pairs)
            items = format_history(pairs, self.row)
        return paint(header, items, self.scroll, HINT_DETAIL, rows, self.screen_cols)

    def _detail_header(self, *, history=True):
        lines = [self._title(), '']
        selected = next((item for item in (self.snapshot or {}).get('checks', []) if item['check_id'] == self.selected), None)
        if not selected:
            lines.append('no history')
            return lines
        last = selected.get('last_result') or {}
        summary = self._summary_line(selected, last, content_width(self.screen_cols))
        lines.append(Painted(summary, past_ok=selected.get('observation_state') in ('stale', 'clock_invalid')))
        if last:
            raw = str(last.get('detail') or '').strip()
            detail = human_detail(raw)
            if detail:
                lines.append(detail)
            durations = duration_lines(last)
            # Extra raw context may not displace the last visible history row.
            if (history and detail != raw and raw.startswith('path=')
                    and display_width(raw) <= content_width(self.screen_cols)
                    and visible_slots(self.screen_rows, len(lines) + 1 + len(durations) + 3)):
                lines.append(_gray(raw))
            lines.extend(durations)
        clock = source_clock_lines(last, content_width(self.screen_cols))
        # Reuse the blank above history for the two clocks on a normal terminal.
        lines.extend(clock)
        if history:
            if not clock:
                lines.append('')
            lines.extend([_gray('history'), ''])
        return lines

    def _summary_line(self, selected, last, width):
        state = selected.get('observation_state') or '-'
        age = self._age(selected)
        if age in ('-', ''):
            freshness = state
        elif age == 'future':
            freshness = f'{state}, future'
        else:
            freshness = f'{age} ago' if state == (last or {}).get('status') else f'{state}, {age} ago'
        name = selected['check_id']
        status = (last or {}).get('status') or ''
        reason = (last or {}).get('reason_code') or ''
        bits = [part for part in (status, reason) if part and part != state]
        options = []
        if bits:
            options.append(f'{name}    {"  ".join(bits)}')
        if len(bits) > 1:
            options.append(f'{name}    {bits[0]}')
        options.append(name)
        for left in options:
            line = f'{left}    {freshness}'
            if display_width(line) <= width:
                return line
        return fit_tail(name, freshness, width)

    def _history_pairs(self):
        when = self._now()
        pairs = []
        for interval in self.intervals:
            last = clock_text(interval.get('last_checked_at'), when)
            first = clock_text(interval.get('first_checked_at'), when)
            # A merged hourly interval keeps one row; the first stamp is the start of the event.
            moment = f'{first}-{last}' if first and last and first != last else (last or first)
            pairs.append((moment, interval.get('status') or '', interval.get('reason_code') or ''))
        return pairs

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
        return f"WatchDog  {snap.get('project_id', '')}    checks (local)"

    def _now(self):
        generated = (self.snapshot or {}).get('generated_at')
        if not isinstance(generated, str):
            return utc_now()
        try:
            return parse_stamp(generated)
        except (TypeError, ValueError, OverflowError):
            return utc_now()

    def _age(self, item):
        last = item.get('last_result') or {}
        stamp = last.get('last_checked_at')
        generated = (self.snapshot or {}).get('generated_at')
        if not stamp or not generated:
            return '-'
        try:
            return age_text((parse_stamp(generated) - parse_stamp(stamp)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return '-'

    def _closed(self, state, moment=None):
        moment = moment or utc_now()
        from .model import stamp
        return {
            'project_id': self.config.project_id, 'journal_state': state, 'checks': [],
            'generated_at': stamp(moment),
        }


class VisualClosed(BaseException):
    """Stop the viewer and let curses restore the terminal."""


def run_visual(config, screen=None, *, refresh=REFRESH_SECONDS, page=PAGE, metrics_path=None, processes_path=None):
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
        def run_in_terminal(window):
            curses = load_curses()
            screen = CursesScreen(window, curses)
            screen.windows_output = open_windows_output(window, curses, _WINDOWS_STYLES)
            return _loop(config, screen, refresh, page, metrics_path, processes_path)

        return terminal_main(run_in_terminal)
    try:
        return _loop(config, screen, refresh, page, metrics_path, processes_path)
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


def _loop(config, screen, refresh, page, metrics_path=None, processes_path=None):
    board = Board(config, page=page, metrics_path=metrics_path, processes_path=processes_path)
    try:
        board.refresh()
        # A key resets the wait, not the deadline. Held arrows cannot postpone a read forever.
        deadline = time.monotonic() + refresh
        while True:
            rows, cols = screen.size()
            screen.draw(board.lines(rows, cols), board.caret)
            remaining = deadline - time.monotonic()
            key = screen.get_key(remaining if remaining > 0 else 0, board.key_mode())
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
        self.bar, self.bar_colors = load_bar(curses) if self.colors else (0, {})
        self.cursor_visible = False
        self.previous_cursor = None
        self.windows_output = None
        self._key_mode = None
        window.keypad(True)
        try:
            self.previous_cursor = curses.curs_set(0)
        except Exception:
            pass

    def size(self):
        rows, cols = self.window.getmaxyx()
        return rows, cols

    def draw(self, lines, caret=None):
        rows, cols = self.size()
        width = max(0, cols - 1)
        if self.windows_output is not None:
            frame = []
            for line in lines[:rows]:
                shown = clip(line, width)
                spans = (*getattr(shown, 'spans', ()), *line_colors(shown))
                frame.append(Painted(shown, spans, getattr(shown, 'marked', False)))
            self.windows_output.draw(frame, caret, rows, cols)
            return
        self.window.erase()
        for index, line in enumerate(lines[:max(0, rows)]):
            shown = clip(line, width)
            if getattr(shown, 'marked', False) and self.bar:
                gap = width - display_width(shown)
                if gap > 0:
                    shown = Painted(shown + ' ' * gap, getattr(shown, 'spans', ()), True,
                                    past_ok=getattr(shown, 'past_ok', False))
            self._draw_line(index, shown)
        try:
            self._place_cursor(caret, rows, cols)
            self.window.noutrefresh()
            self.curses.doupdate()
        except self.curses.error:
            pass

    def _place_cursor(self, caret, rows, cols):
        visible = caret is not None and rows > 0 and cols > 0
        leaveok = getattr(self.window, 'leaveok', None)
        if leaveok is not None:
            try:
                leaveok(not visible)
            except self.curses.error:
                pass
        if visible:
            y = min(max(0, int(caret[0])), rows - 1)
            x = min(max(0, int(caret[1])), max(0, cols - 1))
            try:
                self.window.move(y, x)
            except self.curses.error:
                pass
        if visible != self.cursor_visible:
            self.cursor_visible = visible
            curs_set = getattr(self.curses, 'curs_set', None)
            if curs_set is not None:
                try:
                    curs_set(1 if visible else 0)
                except self.curses.error:
                    pass

    def _draw_line(self, y, text):
        if not text:
            return
        marked = bool(getattr(text, 'marked', False)) and self.bar
        colors = self.bar_colors if marked else self.colors
        base = self.bar if marked else 0
        if not colors and not base:
            try:
                self.window.addnstr(y, 0, text, len(text))
            except self.curses.error:
                pass
            return
        marks = [base] * len(text)
        for start, end, token in getattr(text, 'spans', ()) or ():
            self._mark(marks, text, start, end, token, colors)
        # A state word keeps its own color even inside a quiet column.
        for start, end, token in line_colors(text):
            self._mark(marks, text, start, end, token, colors)
        column = 0
        cursor = 0
        while cursor < len(text):
            attr = marks[cursor]
            end = cursor + 1
            while end < len(text) and marks[end] == attr:
                end += 1
            piece = text[cursor:end]
            try:
                self.window.addnstr(y, column, piece, len(piece), attr)
            except self.curses.error:
                pass
            column += display_width(piece)
            cursor = end

    def _mark(self, marks, text, start, end, token, colors):
        attr = colors.get(token, 0)
        if not attr:
            return
        for index in range(max(0, start), min(len(text), end)):
            marks[index] = attr

    def get_key(self, timeout, mode=None):
        self.window.timeout(int(timeout * 1000))
        self._key_mode = mode
        read_wide = getattr(self.window, 'get_wch', None) if mode == 'find' else None
        if read_wide is None:
            key = self.window.getch()
        else:
            try:
                key = read_wide()
            except self.curses.error:  # Unlike getch, get_wch raises on timeout.
                return None
            if isinstance(key, str):
                # Printable code points can overlap numeric KEY_* and scan codes.
                if key.isprintable():
                    return ('text', key)
                key = ord(key)
        # Git Bash sends arrows and paging as Esc sequences. A lone Esc is Back.
        # A console scan code is 0 or 224 followed by a numeric code.
        if key == 27:
            return self._escape_sequence()
        if key in (0, 224):
            return self._scan_arrow()
        return translate_key(self.curses, key, mode)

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
        arrows = {ord('A'): 'up', ord('B'): 'down', ord('C'): 'right', ord('D'): 'left'}
        if final in arrows:
            return arrows[final]
        if final == ord('~'):
            code = ''.join(body).split(';')[0]
            if code == '5':
                return 'pageup'
            if code == '6':
                return 'pagedown'
            if self._key_mode == 'find' and code in {'1', '3', '4', '7', '8'}:
                return {'1': 'home', '3': 'delete', '4': 'end', '7': 'home', '8': 'end'}[code]
        if self._key_mode == 'find' and final == ord('H'):
            return 'home'
        if self._key_mode == 'find' and final == ord('F'):
            return 'end'
        if self._key_mode == 'find':
            return None
        return 'back'

    def _scan_arrow(self):
        deadline = time.monotonic() + 0.25
        found = {72: 'up', 80: 'down', 75: 'left', 77: 'right', 73: 'pageup', 81: 'pagedown'}
        if self._key_mode == 'find':
            found.update({71: 'home', 79: 'end', 83: 'delete'})
        return found.get(self._soon(deadline))

    def close(self):
        try:
            if self.windows_output is not None:
                self.windows_output.close(self.previous_cursor != 0)
        finally:
            if self.previous_cursor is not None:
                try:
                    self.curses.curs_set(self.previous_cursor)
                except Exception:
                    pass
