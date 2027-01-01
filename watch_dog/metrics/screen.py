"""Metrics screen for Visual. It only reads the public metrics contract."""
from datetime import datetime, timezone
import re

from ..model import parse_stamp, utc_now
from .storage import MetricsStorageError


HINT_METRICS = 'up down  left right  + - scale  Esc  q'
MIN_CHART_ROWS = 19
LABEL_WIDTH = 8
NAME_WIDTH = 28
HISTORY_PAGE = 10000
# Enough pages for a year of rolled-up samples. Past this the caption says the range was cut.
HISTORY_PAGES = 40
# A panned window stops at the default retention, so the chart cannot walk forever.
SPAN_LIMIT = 366 * 86400
HOST_ORDER = (
    ('cpu.utilization', 'CPU total'),
    ('memory.used', 'memory used'),
    ('memory.available', 'memory available'),
    ('swap.used', 'swap'),
    ('swap.in_bytes_per_second', 'swap in'),
    ('swap.out_bytes_per_second', 'swap out'),
)
HOST_NAMES = dict(HOST_ORDER)
FAMILIES = (
    ('disk.', 'disks'),
    ('net.', 'network'),
    ('cpu.core.', 'cores'),
    ('temperature.', 'temperature'),
    ('smart.', 'smart'),
)
FAMILY_NAMES = {
    'disk.read_bytes_per_second': 'read',
    'disk.write_bytes_per_second': 'write',
    'disk.read_latency_seconds': 'read wait',
    'disk.write_latency_seconds': 'write wait',
    'net.group.rx_bytes_per_second': 'RX',
    'net.group.tx_bytes_per_second': 'TX',
    'net.rx_bytes_per_second': 'in',
    'net.tx_bytes_per_second': 'out',
    'net.rx_errors_per_second': 'in errors',
    'net.tx_errors_per_second': 'out errors',
    'cpu.core.utilization': '',
    'temperature.celsius': '',
    'smart.passed': 'health',
    'smart.reallocated': 'reallocated',
    'smart.pending': 'pending',
    'smart.media_errors': 'media errors',
}
_SUMMARY_ORDER = {
    'net-group:external': 0,
    'net-group:docker': 1,
}
_REASON_NAMES = {
    'no_sources': 'no sources configured or detected',
    'overlapping_sources': 'overlapping sources',
    'unverified_bridge': 'bridge type unavailable',
    'permission_denied': 'permission denied',
}
_NUMERIC_NAME = re.compile(r'([0-9]+)')
REASON_COLOR = {
    'permission_denied': 'yellow',
    'partial': 'yellow',
    'unavailable': 'yellow',
    'overlapping_sources': 'yellow',
    'unverified_bridge': 'yellow',
    'unreadable': 'yellow',
    'source_error': 'yellow',
    'invalid_reading': 'yellow',
    'enumeration_failed': 'yellow',
    'missing': 'red',
}


def _empty_chart(width, height, message):
    """The usual chart frame, with the reason in the middle instead of bars."""
    from ..visual import Painted, clip, display_width
    width, height = int(width), int(height)
    if height < 2:
        return []
    gutter = LABEL_WIDTH
    plot_width = width - gutter - 1
    if plot_width < 4:
        return []
    note = clip((message or 'no history').strip() or 'no history', plot_width)
    mid = height // 2
    lines = []
    for index in range(height):
        if index == mid:
            spare = max(0, plot_width - display_width(note))
            left = spare // 2
            body = f'{" " * left}{note}{" " * (spare - left)}'
            text = f'{" " * gutter}|{body}'
            start = gutter + 1 + left
            lines.append(Painted(text, ((start, start + len(note), 'gray'),)))
        else:
            lines.append(f'{" " * gutter}|{" " * plot_width}')
    lines.append(' ' * (gutter + 1))
    return lines


def column_chart(
        windows, width, height, unit='percent', scale=None, now=None, column_seconds=None,
        *, zone=timezone.utc, today=None, aligned=False, latest_available=True):
    """Vertical bars for the newest windows that fit.

    The scale is the whole quantity, not the spread of the samples. Host
    percent stays 0–100. A process share of one core can pass 100, and then
    the top is that peak. A byte series uses `scale` when the caller knows the
    total, so the empty part of the column is the remainder. Without a total,
    the top is the highest bar and the axis names that amount. A wider bucket
    is a wider bar. A hole between windows is a blank column. A real zero
    sits on the baseline. A missing window does not. When `now` is set, the
    right edge is that clock. Samples sit where they happened, and the time
    since the last one stays empty. `column_seconds` is the width of one column.
    Axis clocks use `zone` (UTC by default, None for local time). When the
    range is outside `today`, the labels keep the date.
    For regular Metrics polls, use the same epoch grid as the history reader.
    Processes records actual intervals, so its viewport stays relative to now.
    """
    width, height = int(width), int(height)
    if height < 2:
        return [], ''
    gutter = LABEL_WIDTH
    placed = hidden = edge = origin = column = top = None
    plot_width = 0
    # The gutter grows to the widest tick, then the plot is placed again so the
    # axis stays one vertical line and the bars start after the labels.
    for _pass in range(2):
        plot_width = width - gutter - 1
        if plot_width < 4:
            return [], ''
        edge = origin = column = None
        if now is None:
            placed, hidden = _place_bars(windows, plot_width)
        else:
            placed, hidden, edge, origin, column = _place_until(
                windows, plot_width, int(now), column_seconds, aligned=aligned)
        if not placed and now is None:
            return [], 'no history'
        top = _scale_top(placed, unit, scale)
        needed = min(_label_gutter(top, unit), max(1, width - 5))
        if needed <= gutter:
            break
        gutter = needed
    heat = unit == 'percent' or (scale is not None and scale > 0)
    lines = [
        _chart_row(index, height, placed, top, unit, plot_width, heat, gutter)
        for index in range(height)]
    lines.append(_time_axis(placed, plot_width, edge, origin, gutter, zone, today))
    return lines, _caption(placed, hidden, unit, edge, column, latest_available)


def history_gaps(windows):
    """Holes between windows. Overlapping windows of different widths are not holes."""
    ordered = sorted(
        (window for window in windows if _usable(window)),
        key=lambda window: (window['bucket_start'], window['bucket_seconds']))
    gaps = []
    covered = None
    for window in ordered:
        if covered is not None and window['bucket_start'] > covered:
            gaps.append((covered, window['bucket_start']))
        end = window['bucket_end']
        covered = end if covered is None else max(covered, end)
    return gaps


def value_text(value, unit, reason=None):
    if value is None:
        return reason or '-'
    if unit == 'percent':
        shown = f'{float(value):.1f}'.rstrip('0').rstrip('.')
        return f'{shown}%'
    if unit == 'bytes':
        from ..visual import byte_text
        shown = byte_text(value)
        return str(value) if shown is None else shown
    if unit == 'bytes_per_second':
        return _rate_text(value)
    if unit == 'seconds':
        return _seconds_value(value)
    if unit == 'per_second':
        return _trim(value) + '/s'
    if unit == 'celsius':
        return _trim(value) + '°C'
    if unit == 'count':
        return str(int(value))
    return f'{value} {unit}'.strip()


def utc_stamp_text(value, now=None):
    if not value:
        return '-'
    try:
        moment = parse_stamp(value)
    except (TypeError, ValueError):
        return '-'
    current = now.astimezone(timezone.utc) if now is not None else None
    if current is not None and moment.date() == current.date():
        return moment.strftime('%H:%M:%S UTC')
    return moment.strftime('%Y-%m-%d %H:%M:%S UTC')


def group_rows(items):
    """Host counters first, then one row per volume.

    Free space and availability of the same volume share a row. The chart for
    that row follows free space when it exists.
    """
    items = [item for item in items if item.get('reason') != 'excluded']
    by_key = {(item['metric'], item['target_id']): item for item in items}
    rows = []
    host = []
    cpu = by_key.get(('cpu.utilization', 'host'))
    if cpu is not None:
        host.append(_series_row(HOST_NAMES['cpu.utilization'], cpu))
    memory = _memory_row(
        by_key.get(('memory.used', 'host')), by_key.get(('memory.available', 'host')))
    if memory is not None:
        host.append(memory)
    swap = by_key.get(('swap.used', 'host'))
    if swap is not None:
        host.append(_series_row('swap', swap))
    for metric in ('swap.in_bytes_per_second', 'swap.out_bytes_per_second'):
        item = by_key.get((metric, 'host'))
        if item is not None:
            host.append(_series_row(HOST_NAMES[metric], item))
    used = {('host', metric) for metric, _name in HOST_ORDER}
    if host:
        rows.append({'header': True, 'title': 'host'})
        rows.extend(host)
    volumes = {}
    for item in items:
        if item['metric'] not in ('volume.free', 'volume.available'):
            continue
        volumes.setdefault(item['target_id'], {})[item['metric']] = item
    if volumes:
        rows.append({'header': True, 'title': 'volumes'})
        ordered = sorted(volumes.items(), key=lambda pair: _volume_sort(pair[1]))
        for target_id, pair in ordered:
            rows.append(_volume_row(target_id, pair.get('volume.free'), pair.get('volume.available')))
    claimed = set()
    for prefix, title in FAMILIES:
        members = [item for item in items if item['metric'].startswith(prefix)]
        if not members:
            continue
        rows.append({'header': True, 'title': title})
        members.sort(key=_family_order)
        for item in members:
            short = FAMILY_NAMES.get(item['metric'], '')
            label = item.get('display_path') or item['target_id']
            rows.append(_series_row(f'{label} {short}'.strip(), item))
            claimed.add((item['target_id'], item['metric']))
    other = [
        item for item in items
        if (item['target_id'], item['metric']) not in used
        and (item['target_id'], item['metric']) not in claimed
        and item['metric'] not in ('volume.free', 'volume.available')]
    if other:
        rows.append({'header': True, 'title': 'other'})
        for item in other:
            rows.append(_series_row(item['metric'], item))
    return rows


def _family_order(item):
    metric = item['metric']
    target = item['target_id'] or ''
    name = item.get('display_path') or target
    priority = _SUMMARY_ORDER.get(target, 0 if metric == 'temperature.max_celsius' else 2)
    if metric.startswith(('disk.', 'net.', 'cpu.core.', 'temperature.', 'smart.')):
        order = tuple(int(part) if index % 2 else part
                      for index, part in enumerate(_NUMERIC_NAME.split(name)))
    else:
        order = (name,)
    return priority, order, name, target, metric


class MetricsScreen:
    def __init__(self, path):
        self.path = path
        self.cols = 80
        self.rows = []
        self.selected = 0
        self.scroll = 0
        self.history = []
        self.state = 'unset' if path is None else 'unread'
        self.message = ''
        self.now = None
        self.follow = True
        self.held_edge = None
        # Each step doubles the column, measured in the series' own sample interval.
        self.zoom_shift = 0
        self.elsewhere = False
        self.clipped = False
        self.marquee_tick = 0

    def refresh(self, now=None):
        self.now = now
        if self.path is None:
            self.state = 'unset'
            self.rows = []
            self.history = []
            return
        previous = self.rows[self.selected] if 0 <= self.selected < len(self.rows) else {}
        selected_key = (previous.get('metric'), previous.get('target_id'))
        try:
            from .reader import read_latest_snapshot
            moment = self.now if self.now is not None else utc_now()
            latest_rows = read_latest_snapshot(self.path, moment)
        except (MetricsStorageError, OSError) as exc:
            self.state = 'unavailable'
            self.message = str(exc)
            self.rows = []
            self.history = []
            return
        items = [_item(row, row) for row in latest_rows if row.get('target_id')]
        self.rows = [_present_row(row) for row in group_rows(items)]
        selectable = [index for index, row in enumerate(self.rows) if not row['header']]
        if not selectable:
            self.state = 'empty'
            self.history = []
            return
        self.state = 'ready'
        self.selected = next(
            (index for index in selectable
             if (self.rows[index]['metric'], self.rows[index]['target_id']) == selected_key),
            self.selected if self.selected in selectable else selectable[0])
        self._load_history()

    def handle(self, key):
        selectable = [index for index, row in enumerate(self.rows) if not row['header']]
        if self.state != 'ready' or not selectable:
            return
        if self.selected not in selectable:
            self.selected = selectable[0]
        place = selectable.index(self.selected)
        if key == 'up' and place > 0:
            self.selected = selectable[place - 1]
            self._load_history()
        elif key == 'down' and place + 1 < len(selectable):
            self.selected = selectable[place + 1]
            self._load_history()
        elif key == 'left':
            self._pan(-1)
        elif key == 'right':
            self._pan(1)
        elif key == 'zoom-in':
            self._zoom(-1)
        elif key == 'zoom-out':
            self._zoom(1)

    def view(self, rows, cols, project_id):
        from ..visual import visible_slots
        # The terminal keeps the last column for the cursor. A line that uses
        # it is drawn one cell short and ends in an ellipsis.
        width = max(0, int(cols) - 1)
        resized = width != self.cols
        self.cols = width
        if resized and self.state == 'ready':
            self._load_history()
        header, items, hint = self._compose(project_id, rows)
        self._place(visible_slots(rows, len(header)))
        return header, items, self.scroll, hint

    def _compose(self, project_id, term_rows):
        title = f'WatchDog  {project_id}    metrics (UTC)'
        if self.state == 'unset':
            return [title, '', 'Metrics database is not set.', 'Pass --metrics PATH to visual.'], [], HINT_METRICS
        if self.state == 'unavailable':
            return [title, '', 'Metrics unavailable.', self.message], [], HINT_METRICS
        if self.state != 'ready' or not self.rows:
            return [title, '', 'No series.'], [], HINT_METRICS
        row = self.rows[self.selected]
        summary = _colored(self._summary(row), row['value_text'], row['value_color'], '', False)
        height = _chart_height(term_rows)
        chart, caption = self._chart(row, height)
        if not height and (self.history or self.elsewhere):
            caption = f'Chart needs {MIN_CHART_ROWS} rows'
        header = [title, '', summary, self._when(row)]
        if caption:
            header.append(caption)
        header.append('')
        header.extend(chart)
        header.append('')
        name_width = _name_column(self.rows, self.cols)
        lines = [
            _list_line(index == self.selected, item, name_width, self.marquee_tick)
            for index, item in enumerate(self.rows)]
        self.marquee_tick += 1
        return header, lines, HINT_METRICS

    def _summary(self, row):
        unit = row['unit'] or ''
        return f"{row['name']}  {row['value_text']}  {unit}".rstrip()

    def _when(self, row):
        stamp = utc_stamp_text(row['observed_at'], self.now)
        state = row.get('observation_state')
        if state and state not in ('fresh', 'disabled'):
            age = _age_text(row.get('age_seconds'))
            if age:
                return f'{state}    {age}    last {stamp}'
            return f'{state}    last {stamp}'
        return f'last {stamp}'

    def _chart(self, row, height):
        if self.now is None or (not self.history and not self.elsewhere):
            note = row.get('value_text') or ''
            if not note or note == '-' or any(char.isdigit() for char in note):
                note = 'no history'
            return _empty_chart(self.cols, height, note), 'no history'
        _start, end, column = self._viewport(row)
        chart, caption = column_chart(
            self.history, self.cols, height, row['unit'] or '', row.get('scale'), end, column,
            today=self.now, aligned=True, latest_available=row.get('latest_available', True))
        if caption and not self.follow and caption != 'no history':
            caption = f'{caption}    held'
        if caption and self.clipped:
            caption = f'{caption}    older clipped'
        return chart, caption

    def _column(self, row):
        base = max(1, int(row.get('interval_seconds') or 5))
        return base * (1 << max(0, int(self.zoom_shift)))

    def _plot_width(self):
        return max(0, self.cols - LABEL_WIDTH - 1)

    def _viewport(self, row):
        column = self._column(row)
        width = max(4, self._plot_width())
        span = column * width
        now = int(self.now.timestamp())
        end = now if self.follow or self.held_edge is None else min(now, int(self.held_edge))
        earliest = now - SPAN_LIMIT
        if end - span < earliest:
            end = min(now, earliest + span)
        return _grid_origin(end, column, width), end, column

    def _pan(self, direction):
        row = self.rows[self.selected]
        if self.now is None:
            return
        _start, end, column = self._viewport(row)
        # A partial last column must not change the return step.
        shift = max(4, self._plot_width()) // 2 * column
        now = int(self.now.timestamp())
        if direction > 0 and self.follow:
            return
        edge = end + direction * shift
        if edge >= now:
            self.follow = True
            self.held_edge = None
        else:
            self.follow = False
            self.held_edge = edge
        self._load_history()

    def _zoom(self, direction):
        row = self.rows[self.selected]
        if direction < 0:
            if self.zoom_shift <= 0:
                return
            self.zoom_shift -= 1
        else:
            base = max(1, int(row.get('interval_seconds') or 5))
            width = max(4, self._plot_width())
            nxt = base * (1 << (self.zoom_shift + 1))
            if nxt * width > SPAN_LIMIT:
                return
            self.zoom_shift += 1
        self._load_history()

    def _load_history(self):
        row = self.rows[self.selected]
        self.clipped = False
        self.elsewhere = False
        if row['header'] or row['target_id'] is None or self.now is None or not row['metric']:
            self.history = []
            return
        start, end, column = self._viewport(row)
        try:
            from .reader import read_history
            slots = {}
            after = None
            for _page in range(HISTORY_PAGES):
                batch = read_history(
                    self.path, row['metric'], row['target_id'], start, end,
                    limit=HISTORY_PAGE, after=after)
                if not batch:
                    break
                _accumulate(slots, batch, start, end, column)
                if len(batch) < HISTORY_PAGE:
                    break
                last = batch[-1]
                after = (last['bucket_start'], last['bucket_seconds'])
            else:
                self.clipped = True
            self.history = _slots_to_windows(slots, start, column)
            if not self.history:
                self.elsewhere = bool(read_history(
                    self.path, row['metric'], row['target_id'], limit=1))
        except (MetricsStorageError, OSError) as exc:
            self.history = []
            self.message = str(exc)

    def _place(self, visible):
        count = len(self.rows)
        if visible <= 0 or count == 0:
            self.scroll = 0
            return
        self.selected = min(max(0, self.selected), count - 1)
        if self.rows[self.selected]['header']:
            return
        if self.selected < self.scroll:
            self.scroll = self.selected
        elif self.selected >= self.scroll + visible:
            self.scroll = self.selected - visible + 1
        self.scroll = min(self.scroll, max(0, count - visible))


def _series_row(name, item):
    reason = item['reason']
    text = value_text(item['value'], item['unit'], _REASON_NAMES.get(reason, reason))
    color = REASON_COLOR.get(reason) if item['value'] is None else _level_color(item['unit'], item['value'])
    if item['metric'] == 'smart.passed' and item['value'] is not None:
        text, color = ('passed', 'green') if item['value'] == 1 else ('failed', 'red')
    metadata = item.get('metadata') or {}
    total = metadata.get('total')
    if total:
        available = metadata['available']
        if metadata.get('sensor'):
            text += f" · {metadata['sensor']}"
        text += f' ({available}/{total} sources)'
        if available < total:
            color = 'yellow'
    return {
        'header': False, 'name': name, 'metric': item['metric'], 'target_id': item['target_id'],
        'unit': item['unit'], 'interval_seconds': item['interval_seconds'],
        'observed_at': item['observed_at'], 'value_text': text, 'value_color': color,
        'latest_available': item['value'] is not None and not reason,
        'observation_state': item.get('observation_state'),
        'age_seconds': item.get('age_seconds'),
        'scale': None,
    }


def _volume_row(target_id, free, available):
    source = free or available
    text, color = _volume_text(free, available)
    chart = free or available
    observed = _later(free, available)
    return {
        'header': False,
        'name': source.get('display_path') or target_id or '-',
        'metric': chart['metric'],
        'target_id': target_id,
        'unit': 'bytes' if free is not None else 'count',
        'interval_seconds': chart.get('interval_seconds') or 60,
        'observed_at': observed,
        'latest_available': chart['value'] is not None and not chart['reason'],
        'observation_state': _combined_state(free, available),
        'age_seconds': _combined_age(free, available),
        'value_text': text,
        'value_color': color,
        'scale': None,
    }


def _memory_row(used, available):
    """One row and one chart. Used fills the column; the scale is total RAM."""
    if used is None and available is None:
        return None
    used_n = _number(used)
    avail_n = _number(available)
    total = used_n + avail_n if used_n is not None and avail_n is not None else None
    parts = []
    if used is not None:
        parts.append(_side_text(used, 'used'))
    if available is not None:
        side = _side_text(available, 'free')
        if not parts or side != parts[-1]:
            parts.append(side)
    chart = used if used is not None else available
    if total and used_n is not None and total > 0:
        color = _level_color('percent', used_n / total * 100)
    elif used_n is not None or avail_n is not None:
        color = 'green'
    else:
        reason = (used or available).get('reason')
        color = REASON_COLOR.get(reason, 'yellow')
    return {
        'header': False, 'name': 'memory', 'metric': chart['metric'], 'target_id': 'host',
        'unit': 'bytes', 'interval_seconds': chart.get('interval_seconds') or 5,
        'observed_at': _later(used, available), 'value_text': '  '.join(parts) or '-',
        'latest_available': chart['value'] is not None and not chart['reason'],
        'observation_state': _combined_state(used, available),
        'age_seconds': _combined_age(used, available),
        'value_color': color, 'scale': total if total and total > 0 else None,
    }


def _side_text(item, label):
    if item['value'] is None:
        return item['reason'] or '-'
    return f"{value_text(item['value'], item['unit'], item['reason'])} {label}"


def _number(item):
    if item is None or item.get('value') is None:
        return None
    try:
        return float(item['value'])
    except (TypeError, ValueError):
        return None


def _volume_text(free, available):
    free_text = _part_text(free) if free else None
    avail_text = _availability_text(available) if available else None
    if free_text and avail_text and free_text == avail_text:
        avail_text = None
    parts = [part for part in (free_text, avail_text) if part]
    text = '  '.join(parts) if parts else '-'
    if free and free['value'] is not None:
        color = 'green'
    elif available and available['value'] is not None and int(available['value']) == 1 and not available['reason']:
        color = 'green'
    else:
        reason = (free or {}).get('reason') or (available or {}).get('reason')
        color = REASON_COLOR.get(reason, 'yellow')
    return text, color


def _part_text(item):
    return value_text(item['value'], item['unit'], item['reason'])


def _availability_text(item):
    if item['value'] is None:
        return item['reason'] or '-'
    if int(item['value']) == 1 and not item['reason']:
        return 'up'
    if item['reason']:
        return item['reason']
    return 'down'


def _later(free, available):
    stamps = [item.get('observed_at') for item in (free, available) if item and item.get('observed_at')]
    return max(stamps) if stamps else None


def _volume_sort(pair):
    source = pair.get('volume.free') or pair.get('volume.available') or {}
    path = source.get('display_path') or source.get('target_id') or ''
    return (path != '/', path)


def _name_column(rows, width):
    """Width of the name field.

    The designed column is ``NAME_WIDTH``. A longer name widens the whole block
    when the value still fits. Otherwise the name stops at the room that is left
    and the overflow scrolls.
    """
    from ..visual import display_width
    data = [row for row in rows if not row['header']]
    if not data or width <= 0:
        return NAME_WIDTH
    longest = max(display_width(row['name']) for row in data)
    value_room = max(display_width(row['value_text']) for row in data)
    mark, gap = 2, 1
    limit = width - mark - gap - value_room
    if limit < 4:
        limit = max(4, width - mark - gap)
    if longest <= NAME_WIDTH and NAME_WIDTH <= limit:
        return NAME_WIDTH
    if longest <= limit:
        return longest
    return max(4, limit)


def _fit_name(name, width, tick):
    """Show `name` in `width` cells. A name that does not fit scrolls like a ticker."""
    from ..visual import display_width, slice_width
    if width <= 0:
        return ''
    if display_width(name) <= width:
        return name + ' ' * (width - display_width(name))
    band = f'{name}  '
    span = display_width(band)
    start = 0 if span <= 0 else tick % span
    shown = slice_width(band + band, start, width)
    return shown + ' ' * max(0, width - display_width(shown))


def _list_line(selected, row, name_width=NAME_WIDTH, tick=0):
    if row['header']:
        return _colored(row['title'], '', 'gray', '', False, whole='gray')
    mark = '> ' if selected else '  '
    shown = _fit_name(row['name'], name_width, tick)
    text = f"{mark}{shown} {row['value_text']}"
    return _colored(text, row['value_text'], row['value_color'], '', selected)


def _colored(text, value, value_color, when, marked, whole=None):
    from ..visual import Painted
    spans = []
    if whole:
        spans.append((0, len(text), whole))
    else:
        if value and value_color:
            start = text.find(value)
            if start >= 0:
                spans.append((start, start + len(value), value_color))
        if when and when != '-':
            start = text.rfind(when)
            if start >= 0:
                spans.append((start, start + len(when), 'gray'))
    if not spans and not marked:
        return text
    return Painted(text, tuple(spans), marked)


def _level_color(unit, value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 'green'
    if unit == 'percent':
        if number >= 90:
            return 'red'
        if number >= 70:
            return 'yellow'
        return 'green'
    return 'green'


def _chart_height(term_rows):
    # Leave the title, the value, the time, a blank on each side of the chart,
    # the caption and a few list rows. Give the rest to the bars.
    if term_rows < MIN_CHART_ROWS:
        return 0
    return min(12, 4 + int(term_rows) - MIN_CHART_ROWS)


def _place_bars(windows, plot_width):
    usable = sorted(
        (window for window in windows if _usable(window)),
        key=lambda window: (window['bucket_start'], window['bucket_seconds']))
    if not usable:
        return [], 0
    smallest = min(int(window['bucket_seconds']) for window in usable) or 1
    remaining = list(reversed(usable))
    placed = []
    used = 0
    previous = None
    hidden = 0
    for offset, window in enumerate(remaining):
        gap_cols = 0
        gap_seconds = 0
        if previous is not None and previous['bucket_start'] > window['bucket_end']:
            gap_seconds = previous['bucket_start'] - window['bucket_end']
            gap_cols = min(4, max(1, round(gap_seconds / smallest)))
        bar_cols = min(8, max(1, round(int(window['bucket_seconds']) / smallest)))
        if not placed:
            bar_cols = min(bar_cols, plot_width)
            gap_cols = 0
        if used + bar_cols + gap_cols > plot_width:
            hidden = len(remaining) - offset
            break
        if gap_cols:
            placed.append({'kind': 'gap', 'cols': gap_cols, 'seconds': gap_seconds})
        placed.append({
            'kind': 'bar', 'cols': bar_cols, 'value': float(window['max']),
            'low': _window_low(window),
            'bucket_start': window['bucket_start'], 'bucket_end': window['bucket_end'],
            'bucket_seconds': int(window['bucket_seconds']),
        })
        used += bar_cols + gap_cols
        previous = window
    placed.reverse()
    return placed, hidden


def _grid_origin(now, column, plot_width):
    """Include the current partial column without splitting regular polls."""
    boundary = ((now + column - 1) // column) * column
    return boundary - plot_width * column


def _place_until(windows, plot_width, now, column_seconds=None, *, aligned=False):
    """Lay windows on a scale that ends at `now`. One column is `column_seconds`."""
    usable = sorted(
        (window for window in windows if _usable(window)),
        key=lambda window: (window['bucket_start'], window['bucket_seconds']))
    if column_seconds:
        smallest = max(1, int(column_seconds))
    else:
        smallest = min((int(window['bucket_seconds']) for window in usable), default=1) or 1
    right_edge = int(now)
    origin = (_grid_origin(right_edge, smallest, plot_width) if aligned
              else right_edge - plot_width * smallest)
    placed = []
    hidden = 0
    for window in usable:
        start, end = int(window['bucket_start']), int(window['bucket_end'])
        if end <= origin:
            hidden += 1
            continue
        if start >= right_edge:
            continue
        # Windows are half-open [start, end). The last covered second is end-1,
        # so a 1s tail past a column edge still occupies the next column.
        # min/max belong to the whole window and do not locate the peak inside
        # it; every overlapped column therefore keeps that max. A boundary
        # touch with no shared second is not overlap and paints nothing extra.
        clip_end = min(end, right_edge)
        left = (max(start, origin) - origin) // smallest
        right = (clip_end - 1 - origin) // smallest + 1
        if left >= plot_width or right <= left:
            continue
        placed.append({
            'kind': 'bar', 'at': left, 'cols': right - left, 'value': float(window['max']),
            'low': _window_low(window),
            'bucket_start': start, 'bucket_end': end,
            'bucket_seconds': int(window['bucket_seconds']),
        })
    return placed, hidden, right_edge, origin, smallest


def _scale_top(placed, unit, scale):
    if unit != 'percent' and scale is not None and scale > 0:
        return float(scale)
    top = max((bar['value'] for bar in placed if bar['kind'] == 'bar'), default=0)
    return max(100.0, float(top)) if unit == 'percent' else float(top)


def _accumulate(slots, windows, origin, end, column):
    """Fold every window into the columns it covers. A peak survives a wide scale."""
    column = max(1, int(column))
    for window in windows:
        if not _usable(window):
            continue
        start, stop = int(window['bucket_start']), int(window['bucket_end'])
        if stop <= origin or start >= end:
            continue
        first = max(0, (max(start, origin) - origin) // column)
        last = (min(stop, end) - 1 - origin) // column
        if last < first:
            continue
        low = _window_low(window)
        high = float(window['max'])
        for index in range(first, last + 1):
            slot = slots.get(index)
            if slot is None:
                slots[index] = [low, high]
            else:
                slot[0] = min(slot[0], low)
                slot[1] = max(slot[1], high)


def _slots_to_windows(slots, origin, column):
    rows = []
    for index in sorted(slots):
        begin = int(origin) + index * int(column)
        low, high = slots[index]
        rows.append({
            'bucket_start': begin, 'bucket_end': begin + int(column), 'bucket_seconds': int(column),
            'min': low, 'max': high,
        })
    return rows


def _window_low(window):
    if window.get('min') is not None:
        return float(window['min'])
    return float(window['max'])


def _glyph(bar, index, height, top, unit, heat):
    if bar['kind'] == 'gap':
        return ' ', None
    if float(bar['value']) == 0 and index == height - 1:
        return '_', 'gray'
    if top <= 0:
        return ' ', None
    filled = _filled(bar['value'], top, height)
    if filled == 0:
        return ('_', 'gray') if index == height - 1 else (' ', None)
    if height - index <= filled:
        return '█', _bar_color(unit, bar['value'], top, heat)
    return ' ', None


def _chart_row(index, height, placed, top, unit, plot_width, heat, gutter):
    from ..visual import Painted
    label = _axis_label(index, height, top, unit)
    if any('at' in bar for bar in placed):
        cells = [' '] * plot_width
        raw = []
        chosen = {}
        for bar in placed:
            if bar['kind'] != 'bar':
                continue
            for col in range(bar['at'], min(plot_width, bar['at'] + bar['cols'])):
                previous = chosen.get(col)
                if previous is None or bar['value'] > previous['value']:
                    chosen[col] = bar
        for col, bar in chosen.items():
            glyph, color = _glyph(bar, index, height, top, unit, heat)
            cells[col] = glyph
            if color and glyph != ' ':
                raw.append((col, col + 1, color))
    else:
        cells = []
        raw = []
        cursor = 0
        # Newest bar at the right edge. Empty history stays on the left.
        for _column in range(_left_pad(placed, plot_width)):
            cells.append(' ')
            cursor += 1
        for bar in placed:
            glyph, color = _glyph(bar, index, height, top, unit, heat)
            for _column in range(bar['cols']):
                cells.append(glyph)
                if color and glyph != ' ':
                    raw.append((cursor, cursor + 1, color))
                cursor += 1
    origin = gutter + 1
    spans = tuple((start + origin, end + origin, token) for start, end, token in raw)
    pad = max(0, plot_width - len(cells))
    shown = label[-gutter:] if len(label) > gutter else label
    text = f'{shown:>{gutter}}|{"".join(cells)}{" " * pad}'
    return Painted(text, spans) if spans else text


def _filled(value, top, height):
    if value <= 0 or top <= 0:
        return 0
    filled = round(value / top * height)
    if filled == 0:
        filled = 1
    return min(height, filled)


def _label_gutter(top, unit):
    labels = (_scale_text(top, unit), _scale_text(top / 2, unit), _scale_text(0, unit))
    return max(LABEL_WIDTH, *(len(label) for label in labels))


def _axis_label(index, height, top, unit):
    if index == 0:
        return _scale_text(top, unit)
    if index == height - 1:
        return _scale_text(0, unit)
    if index == height // 2:
        return _scale_text(top / 2, unit)
    return ''


def _rate_text(value):
    number = float(value)
    if number < 0:
        return f'{value} B/s'
    units = ('B/s', 'KB/s', 'MB/s', 'GB/s', 'TB/s')
    unit = 0
    while number >= 1024 and unit < len(units) - 1:
        number /= 1024
        unit += 1
    if unit == 0 and number >= 10:
        shown = f'{number:.0f}'
    else:
        shown = f'{number:.1f}'.rstrip('0').rstrip('.')
    return f'{shown} {units[unit]}'


def _seconds_value(value):
    number = float(value)
    if abs(number) < 1:
        return _trim(number * 1000) + ' ms'
    return _trim(number) + ' s'


def _trim(value):
    return f'{float(value):.1f}'.rstrip('0').rstrip('.')


def _scale_text(value, unit):
    if unit == 'percent':
        return f'{round(value)}%'
    if unit in ('bytes', 'bytes_per_second', 'seconds', 'per_second', 'celsius'):
        return value_text(value, unit)
    shown = f'{float(value):.1f}'.rstrip('0').rstrip('.')
    return shown


def _bar_color(unit, value, top, heat):
    if heat and top > 0:
        percent = value if unit == 'percent' else value / top * 100
        return _level_color('percent', percent)
    return 'green' if value > 0 else 'gray'


def _left_pad(placed, plot_width):
    span = sum(bar['cols'] for bar in placed)
    return max(0, plot_width - span)


def _time_axis(placed, plot_width, edge=None, origin=None, gutter=LABEL_WIDTH, zone=timezone.utc, today=None):
    bars = [bar for bar in placed if bar['kind'] == 'bar']
    if edge is not None and origin is not None:
        left, right = _axis_labels(origin, edge, zone, today, plot_width)
        if plot_width >= len(left) + len(right) + 1:
            body = left + ' ' * (plot_width - len(left) - len(right)) + right
        elif plot_width >= len(right):
            body = right.rjust(plot_width)
        else:
            body = right[-plot_width:]
        return f'{" " * (gutter + 1)}{body}'
    if not bars:
        return ''
    start, stop = bars[0]['bucket_start'], bars[-1]['bucket_end']
    left, right = _axis_labels(start, stop, zone, today, plot_width)
    pad = _left_pad(placed, plot_width)
    right_at = plot_width - len(right)
    if right_at < 0:
        body = right[-plot_width:]
    elif pad + len(left) + 1 <= right_at:
        gap = right_at - pad - len(left)
        body = f'{" " * pad}{left}{" " * gap}{right}'
    else:
        body = f'{" " * right_at}{right}'
    return f'{" " * (gutter + 1)}{body}'


def _caption(placed, hidden, unit, edge=None, column=None, latest_available=True):
    bars = [bar for bar in placed if bar['kind'] == 'bar']
    if not bars:
        if edge is None:
            return 'no history'
        if column:
            text = f'1 column = {_seconds_text(column)}    nothing in this range'
        else:
            text = 'nothing in this range'
        if hidden:
            text += f'    {hidden} older not shown'
        return text
    if column:
        scale = f'1 column = {_seconds_text(column)}'
    else:
        widths = sorted({bar['bucket_seconds'] for bar in bars})
        names = ', '.join(_seconds_text(item) for item in widths)
        scale = f'each window {names}' if len(widths) == 1 else f'windows {names}'
    end = edge if edge is not None else bars[-1]['bucket_end']
    span = end - bars[0]['bucket_start']
    values = [bar['value'] for bar in bars]
    lows = [bar.get('low', bar['value']) for bar in bars]
    low, high = min(lows), max(values)
    parts = [scale, f'{_duration_text(span)} shown']
    if unit == 'percent':
        parts.append(f"min {value_text(low, 'percent')}  max {value_text(high, 'percent')}")
    elif high > 0 and (high - low) / high < 0.02:
        label = 'flat' if latest_available else 'past'
        parts.append(f"{label} {value_text(high, unit)}")
    else:
        parts.append(f"min {value_text(low, unit)}  max {value_text(high, unit)}")
    holes = []
    ordered = sorted(bars, key=lambda bar: bar['bucket_start'])
    for left, right in zip(ordered, ordered[1:]):
        hole = right['bucket_start'] - left['bucket_end']
        if hole > 0:
            holes.append(hole)
    if holes:
        parts.append(f"gap {_duration_text(max(holes))}")
    if hidden:
        parts.append(f'{hidden} older not shown')
    return '    '.join(parts)


def _item(series, latest):
    latest = latest or {}
    return {
        'metric': series['metric'],
        'target_id': series.get('target_id'),
        'display_path': latest.get('display_path') or series.get('display_path'),
        'unit': series.get('unit') or latest.get('unit'),
        'interval_seconds': series.get('interval_seconds') or latest.get('interval_seconds') or 5,
        'value': latest.get('value'),
        'reason': latest.get('reason'),
        'metadata': latest.get('metadata'),
        'state': latest.get('state'),
        'observed_at': latest.get('observed_at'),
        'observation_state': latest.get('observation_state'),
        'age_seconds': latest.get('age_seconds'),
    }


_FRESHNESS_RANK = {
    'clock_invalid': 4,
    'stale': 3,
    'missing': 2,
    'disabled': 1,
    'fresh': 0,
}


def _combined_state(*items):
    states = [
        item.get('observation_state')
        for item in items if item and item.get('observation_state')]
    if not states:
        return None
    return max(states, key=lambda state: _FRESHNESS_RANK.get(state, -1))


def _combined_age(*items):
    ages = [item.get('age_seconds') for item in items if item and item.get('age_seconds') is not None]
    return max(ages) if ages else None


def _age_text(age):
    if age is None:
        return ''
    try:
        seconds = float(age)
    except (TypeError, ValueError):
        return ''
    if seconds < 0:
        return 'future'
    return _duration_text(seconds)


def _present_row(row):
    """Keep the last stored value visible, but do not present a stale OK as current."""
    if row.get('header'):
        return row
    state = row.get('observation_state')
    if state in (None, 'fresh', 'disabled'):
        return row
    marked = dict(row)
    # Keep a missing source's reason intact. Its age goes on the time line.
    if not row.get('latest_available'):
        return marked
    text = marked.get('value_text') or '-'
    if state not in str(text):
        marked['value_text'] = state if text in ('', '-') else f'{text}  {state}'
    marked['value_color'] = 'yellow' if state in ('stale', 'missing') else 'magenta'
    marked['latest_available'] = False
    return marked


def _usable(window):
    try:
        start, end = int(window['bucket_start']), int(window['bucket_end'])
        float(window['max'])
    except (KeyError, TypeError, ValueError):
        return False
    return end > start


def _seconds_text(value):
    value = int(round(value))
    if value % 86400 == 0 and value >= 86400:
        return f'{value // 86400}d'
    if value % 3600 == 0 and value >= 3600:
        return f'{value // 3600}h'
    if value % 60 == 0 and value >= 60:
        return f'{value // 60}m'
    return f'{value}s'


def _duration_text(value):
    """How long a range lasts. Seconds stay only while the range is under an hour."""
    value = max(0, int(round(value)))
    if value < 60:
        return f'{value}s'
    days, rest = divmod(value, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f'{days}d')
    if hours:
        parts.append(f'{hours}h')
    if minutes:
        parts.append(f'{minutes}m')
    if seconds and not hours and not days:
        parts.append(f'{seconds}s')
    return ' '.join(parts) or '0s'


def _axis_labels(start, end, zone, today, width):
    from ..visual import display_time
    left = display_time(datetime.fromtimestamp(int(start), timezone.utc), zone)
    right = display_time(datetime.fromtimestamp(int(end), timezone.utc), zone)
    fmt = '%H:%M:%S'
    if today is not None and not (left.date() == right.date() == display_time(today, zone).date()):
        if width >= 19:
            fmt = '%Y-%m-%d %H:%M:%S'
        elif width >= 11:
            fmt = '%m-%d %H:%M'
    return left.strftime(fmt), right.strftime(fmt)
