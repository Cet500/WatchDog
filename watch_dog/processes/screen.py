"""Processes screen for Visual. It only reads the public process views."""
import sqlite3

from .reader import open_reader, read_latest, read_presence
from .storage import ProcessesStorageError


HINT_PROCESSES = 'up down  Enter  Esc  q  f find'
FIND_PROMPT = 'Find: '
HINT_DETAIL = 'up down history  Esc  q'
HINT_METRIC = 'up down metric  left right  + - scale  Tab events  Esc  q'
HINT_EVENTS = 'up down events  left right  + - scale  Tab samples  Esc  q'
HINT_SAMPLES = 'up down samples  left right  + - scale  Tab metric  Esc  q'
HISTORY_PAGE = 200
HISTORY_PAGES = 5
_MARKS = (
    ('unavailable', 'yellow'),
    ('partial', 'yellow'),
    ('gap', 'yellow'),
)
_SOURCE_ORDER = {'presence': 0, 'census': 1, 'tracked': 2, 'docker': 3}
_CHARTED = {'container', 'group', 'engine'}
_SERIES = (
    ('cpu', 'cpu_percent', 'cpu_state', 'cpu_from', 'cpu_to', 'percent'),
    ('mem', 'memory_bytes', 'memory_state', 'slot_start', 'slot_end', 'bytes'),
    ('read', 'read_bytes', 'read_state', 'read_from', 'read_to', 'bytes'),
    ('write', 'write_bytes', 'write_state', 'write_from', 'write_to', 'bytes'),
    ('rx', 'rx_bytes', 'rx_state', 'rx_from', 'rx_to', 'bytes'),
    ('tx', 'tx_bytes', 'tx_state', 'tx_from', 'tx_to', 'bytes'),
)
_CGROUP_SERIES = (
    ('read', 'rbytes', 'rbytes_state', 'rbytes_from', 'rbytes_to', 'bytes'),
    ('write', 'wbytes', 'wbytes_state', 'wbytes_from', 'wbytes_to', 'bytes'),
)


class ProcessesScreen:
    def __init__(self, path):
        self.path = path
        self.rows = []
        self.sources = []
        self.selected = 0
        self.selected_key = None
        self.scroll = 0
        self.opened = False
        self.events = []
        self.samples = []
        self._charts = []
        self.metric = None
        self.focus = 'metrics'
        self.event_at = 0
        self.sample_at = 0
        self.follow = True
        self.held_edge = None
        self.zoom_shift = 0
        self.cols = 80
        self.tracked_from = None
        self.detail_error = ''
        self.clipped = False
        self.cgroup_overflow = False
        self._devices = []
        self._single_section = False
        self.query = ''
        self.draft = ''
        self.draft_origin = ''
        self.finding = False
        self.caret = 0
        self.caret_view = 0
        self.find_column = 0
        self._all_rows = []
        self.state = 'unset' if path is None else 'unread'
        self.message = ''
        self.now = None

    def refresh(self, now=None):
        self.now = now
        if self.path is None:
            self.state = 'unset'
            self.rows = []
            self._all_rows = []
            self.sources = []
            self.opened = False
            self.finding = False
            return
        previous = self.selected_key
        was_open = self.opened
        try:
            self.sources = _latest_sources(self.path)
            latest = read_latest(self.path, limit=10000)
            census = _current_processes(self.path)
        except (ProcessesStorageError, OSError, sqlite3.Error, ValueError) as exc:
            self.state = 'unavailable'
            self.message = str(exc)
            self.rows = []
            self._all_rows = []
            self.sources = []
            self.opened = False
            return
        self._all_rows = _compose_rows(latest, census, self.sources, self.now)
        if not _selectable(self._all_rows) and not self.sources:
            self.state = 'empty'
            self.rows = []
            self.opened = False
            self.selected_key = None
            return
        self.state = 'ready'
        self._show(previous, was_open)

    def close_detail(self):
        if not self.opened:
            return False
        self.opened = False
        self.scroll = 0
        return True

    def handle_back(self):
        """Consume Esc while a query is being typed or is already applied."""
        if self.finding:
            self.draft = self.draft_origin
            self.caret = len(self.draft)
            self.caret_view = 0
            self.finding = False
            if self.state == 'ready':
                self._show(self.selected_key, False)
            return True
        if self.query and not self.opened:
            self.query = ''
            self.draft = ''
            self.caret = 0
            self.caret_view = 0
            if self.state == 'ready':
                self._show(self.selected_key, False)
            return True
        return False

    def handle(self, key):
        if self.finding and not self.opened:
            self._edit_query(key)
            return
        if self.state != 'ready':
            return
        if key == 'find' and not self.opened:
            self._open_find()
            return
        if self.opened:
            labels = [item['label'] for item in self._charts]
            if key == 'tab' and (labels or self.events or self.samples):
                self.focus = {'metrics': 'events', 'events': 'samples', 'samples': 'metrics'}[self.focus]
                return
            if key == 'left':
                self._pan(-1)
                return
            if key == 'right':
                self._pan(1)
                return
            if key == 'zoom-in':
                self._zoom(-1)
                return
            if key == 'zoom-out':
                self._zoom(1)
                return
            if self.focus == 'metrics' and labels and key in ('up', 'down'):
                if self.metric not in labels:
                    self.metric = labels[0]
                place = labels.index(self.metric)
                if key == 'up' and place > 0:
                    self.metric = labels[place - 1]
                elif key == 'down' and place + 1 < len(labels):
                    self.metric = labels[place + 1]
                return
            if self.focus == 'events' and key in ('up', 'down', 'pageup', 'pagedown'):
                self._move_row('event_at', min(len(self.events), HISTORY_PAGE * HISTORY_PAGES), key)
                return
            if self.focus == 'samples' and key in ('up', 'down', 'pageup', 'pagedown'):
                self._move_row('sample_at', min(len(self.samples), HISTORY_PAGE * HISTORY_PAGES), key)
                return
            if key == 'up':
                self.scroll = max(0, self.scroll - 1)
            elif key == 'down':
                self.scroll += 1
            elif key == 'pageup':
                self.scroll = max(0, self.scroll - 10)
            elif key == 'pagedown':
                self.scroll += 10
            return
        selectable = _selectable(self.rows)
        if not selectable:
            return
        if self.selected not in selectable:
            self.selected = selectable[0]
        place = selectable.index(self.selected)
        if key == 'up' and place > 0:
            self.selected = selectable[place - 1]
        elif key == 'down' and place + 1 < len(selectable):
            self.selected = selectable[place + 1]
        elif key == 'enter':
            self.opened = True
            self.scroll = 0
            self.focus = 'metrics'
            self.event_at = 0
            self.sample_at = 0
            self.follow = True
            self.held_edge = None
            self.zoom_shift = 0
            self.metric = None
            self._load_detail()
            return
        else:
            return
        row = self.rows[self.selected]
        self.selected_key = (row['kind'], row['identity_key'])

    def _open_find(self):
        self.finding = True
        self.draft = self.query
        self.draft_origin = self.query
        self.caret = len(self.draft)
        self.caret_view = 0

    def _edit_query(self, key):
        if key == 'enter':
            self.query = self.draft
            self.finding = False
            return
        if key == 'backspace':
            if self.caret:
                self.draft = self.draft[:self.caret - 1] + self.draft[self.caret:]
                self.caret -= 1
                self._retarget()
            return
        if key == 'delete':
            if self.caret < len(self.draft):
                self.draft = self.draft[:self.caret] + self.draft[self.caret + 1:]
                self._retarget()
            return
        if key == 'left':
            self.caret = max(0, self.caret - 1)
            return
        if key == 'right':
            self.caret = min(len(self.draft), self.caret + 1)
            return
        if key == 'home':
            self.caret = 0
            return
        if key == 'end':
            self.caret = len(self.draft)
            return
        if isinstance(key, tuple) and len(key) == 2 and key[0] == 'text':
            char = key[1]
            if isinstance(char, str) and len(char) == 1 and char.isprintable():
                self.draft = self.draft[:self.caret] + char + self.draft[self.caret:]
                self.caret += 1
                self._retarget()
        # Printable keys belong to the field. q, m, p and f do not leave Visual.

    def _retarget(self):
        if self.state == 'ready':
            self._show(self.selected_key, False)

    def _shown_query(self):
        return self.draft if self.finding else self.query

    def _show(self, previous, was_open):
        self.rows = _filter_rows(self._all_rows, self._shown_query())
        selectable = _selectable(self.rows)
        if not selectable:
            self.selected = 0
            self.selected_key = None
            self.opened = False
            return
        self.selected = next(
            (index for index in selectable
             if (self.rows[index]['kind'], self.rows[index]['identity_key']) == previous),
            selectable[0])
        self.selected_key = (self.rows[self.selected]['kind'], self.rows[self.selected]['identity_key'])
        if was_open and self.selected_key == previous:
            self.opened = True
            self._load_detail()
        else:
            self.opened = False

    def view(self, rows, cols, project_id):
        from ..visual import visible_slots
        width = max(0, int(cols) - 1)
        self.cols = width
        if self.opened:
            header = self._detail_header(project_id, width, rows)
            self._single_section = False
            if self.detail_error:
                items = self._detail_items()
            elif self.focus in ('events', 'samples'):
                room = visible_slots(rows, len(header))
                fits, events, samples = self._sections_fit(room)
                if fits:
                    items = self._both_sections(room, events, samples)
                    self.scroll = 0
                else:
                    self._single_section = True
                    pinned, items = self._pinned_section(self.focus)
                    header = [*header, *pinned]
            else:
                items = self._detail_items()
            if self.focus == 'events':
                hint = HINT_EVENTS
            elif self.focus == 'samples':
                hint = HINT_SAMPLES
            elif not self._charts:
                hint = HINT_DETAIL
            else:
                hint = HINT_METRIC
        else:
            header, items, hint = self._list(project_id)
        visible = visible_slots(rows, len(header))
        self._place(visible, len(items))
        return [_fit(line, width) for line in header], [_fit(line, width) for line in items], self.scroll, hint

    def _list(self, project_id):
        title = f'WatchDog  {project_id}    processes (local)'
        hint = self._list_hint()
        if self.state == 'unset':
            return [title, '', 'Processes database is not set.', 'Pass --processes PATH to visual.'], [], hint
        if self.state == 'unavailable':
            return [title, '', 'Processes unavailable.', self.message], [], hint
        if self.state != 'ready':
            return [title, '', 'No observations.'], [], hint
        header = [title, '', _paint(_source_line(self.sources, self.now)), '']
        if self._shown_query() and not _selectable(self.rows):
            return header, ['No matches'], hint
        items = []
        for index, row in enumerate(self.rows):
            if row['header']:
                items.append(_gray(row['line']) if row['line'] else '')
                continue
            mark = '> ' if index == self.selected else '  '
            items.append(_paint(mark + row['line'], index == self.selected))
        return header, items, hint

    def _list_hint(self):
        if self.finding and not self.opened:
            return self._find_hint(self.cols)
        self.find_column = 0
        return HINT_PROCESSES

    def _find_hint(self, width):
        from ..terminal_output import input_window
        from ..visual import display_width
        if width <= 0:
            self.find_column = 0
            return ''
        prompt = FIND_PROMPT
        room = width - display_width(prompt)
        if room < 1:
            shown = prompt[:width]
            self.find_column = min(len(shown), width - 1)
            return shown
        visible, column, self.caret_view = input_window(self.draft, self.caret, room, self.caret_view)
        self.find_column = display_width(prompt) + column
        return prompt + visible

    def _detail_header(self, project_id, width, rows):
        from ..visual import content_room
        # A pinned section needs its title, column labels and the focused row.
        budget = max(0, content_room(rows) - (3 if self.focus != 'metrics' else 0))
        row = self.rows[self.selected] if 0 <= self.selected < len(self.rows) else {}
        lines = [f'WatchDog  {project_id}    processes (local)', '']
        if row.get('kind') not in _CHARTED:
            lines.append(_paint(row.get('line', '')))
        else:
            identity = _paint(_identity_line(row, _tracked_label(self.tracked_from, self.now)))
            lines.append(identity)
            series = self._charts
            if not series:
                lines.append('no history')
            else:
                chosen = next((item for item in series if item['label'] == self.metric), series[0])
                if chosen.get('device'):
                    lines[1] = f"{chosen['label']}    bytes per interval"
                start, end, column = self._viewport(chosen)
                chart, caption = _one_chart(chosen, width, end, column, self.now)
                if self.focus != 'metrics':
                    chart = _dim_chart(chart)
                if caption and end is not None and not self.follow and caption != 'no history':
                    caption = f'{caption}    held'
                lines.extend(chart)
                if caption:
                    lines.append(_gray(caption))
                lines.append('')
                has_devices = any(item.get('device') for item in series)
                if has_devices:
                    # Keep the selected device visible without pushing history off screen.
                    pos = series.index(chosen)
                    room = min(len(series), max(1, rows - len(lines) - 7))
                    first = max(0, min(pos - room // 2, len(series) - room))
                    if room < len(series):
                        lines[0] += f"  {pos + 1}/{len(series)}"
                        series = series[first:first + room]
                latest = self.samples[0] if self.follow and self.samples else None
                table = _metric_table(
                    series, chosen['label'], start, end, mark=self.focus == 'metrics',
                    current_label='last' if has_devices else 'now',
                    latest=latest, devices=self._devices if self.follow else ())
                if len(lines) + 2 > budget:
                    lines = [lines[0], identity]
                    if budget >= 5:
                        lines.append(_gray('Resize for chart'))
                if len(lines) + len(table) > budget:
                    chosen_at = series.index(chosen) if chosen in series else 0
                    table = [table[0], table[1 + chosen_at]] if len(table) > 1 + chosen_at else table[:1]
                lines.extend(table)
        if self.clipped:
            lines.append('older history clipped')
        if self.cgroup_overflow:
            lines.append('cgroup slot wider than history limit')
        lines.append('')
        return lines[:budget]

    def _viewport(self, series):
        from ..metrics.screen import LABEL_WIDTH, SPAN_LIMIT
        column = _column_seconds(series, self.zoom_shift)
        width = max(4, self.cols - LABEL_WIDTH - 1)
        span = column * width
        if self.now is None:
            return None, None, column
        now = int(self.now.timestamp())
        end = now if self.follow or self.held_edge is None else min(now, int(self.held_edge))
        earliest = now - SPAN_LIMIT
        if end - span < earliest:
            end = min(now, earliest + span)
        return end - span, end, column

    def _pan(self, direction):
        series = self._chosen()
        if series is None or self.now is None:
            return
        start, end, column = self._viewport(series)
        shift = max(column, (end - start) // 2)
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

    def _zoom(self, direction):
        from ..metrics.screen import LABEL_WIDTH, SPAN_LIMIT
        series = self._chosen()
        if series is None:
            return
        if direction < 0:
            if self.zoom_shift <= 0:
                return
            self.zoom_shift -= 1
            return
        base = _column_seconds(series, 0)
        width = max(4, self.cols - LABEL_WIDTH - 1)
        if base * (1 << (self.zoom_shift + 1)) * width > SPAN_LIMIT:
            return
        self.zoom_shift += 1

    def _chosen(self):
        series = self._charts
        if not series:
            return None
        return next((item for item in series if item['label'] == self.metric), series[0])

    def _load_detail(self):
        row = self.rows[self.selected]
        limit = HISTORY_PAGE * HISTORY_PAGES
        try:
            events = _bounded(
                self.path, 'processes_events_v1', 'observed_unix DESC, event_id DESC',
                row['kind'], row['subject_id'], limit)
            samples = _bounded(
                self.path, 'processes_samples_v1', 'slot_start DESC',
                row['kind'], row['subject_id'], limit)
            raw_devices = _cgroup_history(self.path, row['kind'], row['subject_id'], limit)
            devices, cgroup_clipped, cgroup_overflow = _aligned_cgroup_rows(raw_devices, limit)
            # Build once per refresh. Arrow keys and redraws reuse the same snapshot.
            charts = _measured(samples[:limit])
            if not cgroup_overflow:
                charts.extend(_device_charts(devices))
            self._charts = charts
            self._devices = devices
        except (ProcessesStorageError, OSError, sqlite3.Error, ValueError) as exc:
            self.events = []
            self.samples = []
            self._charts = []
            self._devices = []
            self.tracked_from = None
            self.detail_error = str(exc)
            self.clipped = False
            self.cgroup_overflow = False
            return
        self.events = events
        self.samples = samples
        labels = [item['label'] for item in self._charts]
        if self.metric not in labels:
            self.metric = labels[0] if labels else None
        self.tracked_from = _tracked_origin(self.path, row['kind'], row['subject_id'], row)
        self.clipped = max(len(events), len(samples), len(raw_devices)) > limit or cgroup_clipped
        self.cgroup_overflow = cgroup_overflow
        self.detail_error = ''

    def _detail_items(self):
        if self.detail_error:
            return [_paint(self.detail_error)]
        limit = HISTORY_PAGE * HISTORY_PAGES
        lines = [_gray('events')]
        shown_events = self.events[:limit]
        if not shown_events:
            lines.append('  no events')
        else:
            lines.extend(_event_table(shown_events, self.now))
        lines.append('')
        lines.append(_gray('samples'))
        shown_samples = self.samples[:limit]
        if not shown_samples:
            lines.append('  no samples')
        else:
            lines.extend(_sample_table(shown_samples, self.now))
        return lines

    def _section_block(self, name):
        limit = HISTORY_PAGE * HISTORY_PAGES
        shown = (self.events if name == 'events' else self.samples)[:limit]
        if name == 'events' and self.focus == 'events' and shown:
            self.event_at = min(max(0, self.event_at), len(shown) - 1)
            chosen = self.event_at
        elif name == 'samples' and self.focus == 'samples' and shown:
            self.sample_at = min(max(0, self.sample_at), len(shown) - 1)
            chosen = self.sample_at
        else:
            chosen = None
        if not shown:
            return {'title': _gray(name), 'header': None, 'rows': [f'  no {name}'], 'empty': True}
        table = _event_table(shown, self.now, chosen) if name == 'events' else _sample_table(shown, self.now, chosen)
        return {'title': _gray(name), 'header': table[0], 'rows': table[1:], 'empty': False}

    def _sections_fit(self, room):
        """Both sections stay when each can keep a title, a column header and one row."""
        events = self._section_block('events')
        samples = self._section_block('samples')
        needed = self._block_min(events) + 1 + self._block_min(samples)
        return room >= needed, events, samples

    def _block_min(self, block):
        return 2 if block['empty'] else 3

    def _both_sections(self, room, events, samples):
        """Events above samples. The focused rows scroll; the other section stays in view."""
        from ..visual import follow
        blocks = {'events': events, 'samples': samples}
        other_name = 'samples' if self.focus == 'events' else 'events'

        def chrome(block):
            return 1 if block['empty'] else 2

        budget = room - chrome(events) - chrome(samples) - 1
        focus_all = len(blocks[self.focus]['rows'])
        other_all = len(blocks[other_name]['rows'])
        if focus_all + other_all <= budget:
            focus_take, other_take = focus_all, other_all
        else:
            other_take = min(other_all, max(1, budget - focus_all))
            focus_take = budget - other_take
        takes = {self.focus: focus_take, other_name: other_take}

        def render(name):
            block = blocks[name]
            lines = [block['title']]
            if block['header'] is not None:
                lines.append(block['header'])
            rows = block['rows']
            take = takes[name]
            if name == self.focus and not block['empty']:
                selected = self.event_at if name == 'events' else self.sample_at
                start = follow(0, selected, take, len(rows))
                lines.extend(rows[start:start + take])
            else:
                lines.extend(rows[:take])
            return lines

        return render('events') + [''] + render('samples')

    def _pinned_section(self, focus):
        """One section. Its title and column names stay put; one row is marked."""
        limit = HISTORY_PAGE * HISTORY_PAGES
        if focus == 'events':
            shown = self.events[:limit]
            title = _gray('events')
            if not shown:
                return [title], ['  no events']
            self.event_at = min(max(0, self.event_at), len(shown) - 1)
            table = _event_table(shown, self.now, self.event_at)
            return [title, table[0]], table[1:]
        shown = self.samples[:limit]
        title = _gray('samples')
        if not shown:
            return [title], ['  no samples']
        self.sample_at = min(max(0, self.sample_at), len(shown) - 1)
        table = _sample_table(shown, self.now, self.sample_at)
        return [title, table[0]], table[1:]

    def _move_row(self, attr, count, key):
        if count <= 0:
            return
        place = min(getattr(self, attr), count - 1)
        if key == 'up':
            place = max(0, place - 1)
        elif key == 'down':
            place = min(count - 1, place + 1)
        elif key == 'pageup':
            place = max(0, place - 10)
        elif key == 'pagedown':
            place = min(count - 1, place + 10)
        setattr(self, attr, place)

    def _place(self, visible, count):
        from ..visual import follow
        if self.opened:
            if self._single_section and self.focus == 'events' and not self.detail_error:
                self.scroll = follow(self.scroll, self.event_at, visible, count)
                return
            if self._single_section and self.focus == 'samples' and not self.detail_error:
                self.scroll = follow(self.scroll, self.sample_at, visible, count)
                return
            if self.focus in ('events', 'samples') and not self.detail_error:
                self.scroll = 0
                return
            self.scroll = min(max(0, self.scroll), max(0, count - max(visible, 1)))
            return
        selectable = _selectable(self.rows)
        if not selectable or visible <= 0:
            self.scroll = 0
            return
        self.scroll = follow(self.scroll, self.selected, visible, count)


def _selectable(rows):
    return [index for index, row in enumerate(rows) if not row['header']]


_TOP_SECTIONS = {'docker', 'processes'}


def _filter_rows(rows, query):
    """Keep named rows whose name starts with the query. Drop empty sections."""
    if not query:
        return rows
    needle = query.casefold()
    sections = []
    current = None
    block = None
    for row in rows:
        if row['header'] and row['line'] == '':
            current = None
            block = None
            continue
        if row['header'] and row['line'] in _TOP_SECTIONS:
            current = {'title': row, 'blocks': []}
            sections.append(current)
            block = None
            continue
        if current is None:
            continue
        if row['header']:
            block = {'title': row, 'items': []}
            current['blocks'].append(block)
            continue
        if block is None:
            block = {'title': None, 'items': []}
            current['blocks'].append(block)
        block['items'].append(row)
    out = []
    for section in sections:
        kept = []
        for part in section['blocks']:
            items = [row for row in part['items'] if (row.get('name') or '').casefold().startswith(needle)]
            if items:
                kept.append((part['title'], items))
        if not kept:
            continue
        if out:
            out.append(_header(''))
        out.append(section['title'])
        for title, items in kept:
            if title is not None:
                out.append(title)
            out.extend(items)
    return out


def _compose_rows(latest, census, sources, now):
    groups = [_latest_row(row, now) for row in latest if row['subject_kind'] in {'group', 'engine'}]
    containers = [_latest_row(row, now) for row in latest if row['subject_kind'] == 'container']
    processes = [_census_row(row, now) for row in census if row.get('instance_id') is not None]
    present = {row['source'] for row in sources}
    rows = []
    if containers or 'docker' in present:
        _append_section(rows, 'docker', _by_name(containers))
    process_rows = []
    if groups:
        process_rows.append(_header('tracked'))
        process_rows.extend(_by_name(groups))
    if processes or present & {'census', 'presence'}:
        process_rows.append(_header(_census_title(sources)))
        process_rows.extend(_by_name(processes))
    if process_rows or present & {'census', 'tracked', 'presence'}:
        _append_section(rows, 'processes', process_rows)
    return rows


def _append_section(rows, title, items):
    if rows:
        rows.append(_header(''))
    rows.append(_header(title))
    rows.extend(items)


def _header(title):
    return {'header': True, 'line': title, 'kind': None, 'identity_key': None}


def _by_name(items):
    """One alphabet. Capitals and lowercase are the same letter, not two lists."""
    return sorted(items, key=lambda item: (
        (item['name'] or '').casefold(), item.get('pid') or 0, item['identity_key'] or ''))


def _latest_row(row, now):
    return {
        'header': False,
        'kind': row['subject_kind'],
        'subject_id': row['subject_id'],
        'identity_key': row['identity_key'],
        'name': row['name'],
        'pid': row['pid'],
        'latest': row,
        'line': _object_line(row, now),
    }


def _census_row(row, now):
    name = row.get('name') or '-'
    pid = row.get('pid')
    started = _clock(row.get('started_at'), now)
    return {
        'header': False,
        'kind': 'process',
        'subject_id': row['instance_id'],
        'identity_key': row['identity_key'],
        'name': name,
        'pid': pid,
        'latest': {},
        'line': f'{name}  process  pid {pid if pid is not None else "-"}  {started}',
    }


def _object_line(row, now):
    kind = row['subject_kind']
    pid = row['pid'] if row['pid'] is not None else '-'
    seen = _clock(row.get('last_seen_at'), now)
    text = f"{row['name']}  {kind}  {row['runtime_state']}  pid {pid}  {seen}"
    if row['runtime_state'] == 'running':
        text += '  ' + _resource_line(row, now)
    return text


def _resource_line(row, now, *, windows=True):
    if not row:
        return 'no sample'

    def bounds(start_key, end_key):
        if not windows:
            return None, None
        return row.get(start_key), row.get(end_key)

    parts = [
        _metric('cpu', row.get('cpu_percent'), row.get('cpu_state'), None, None, 'percent', now),
        _metric('mem', row.get('memory_bytes'), row.get('memory_state'), None, None, 'bytes', now),
        _metric('read', row.get('read_bytes'), row.get('read_state'), *bounds('read_from', 'read_to'), 'bytes', now),
        _metric('write', row.get('write_bytes'), row.get('write_state'), *bounds('write_from', 'write_to'), 'bytes', now),
        _metric('rx', row.get('rx_bytes'), row.get('rx_state'), *bounds('rx_from', 'rx_to'), 'bytes', now),
        _metric('tx', row.get('tx_bytes'), row.get('tx_state'), *bounds('tx_from', 'tx_to'), 'bytes', now),
    ]
    coverage = row.get('coverage')
    if coverage:
        parts.append(coverage)
    return '  '.join(parts)


def _event_table(rows, now, chosen=None):
    """The same table as samples: a clock, then one named column."""
    clocks = [_clock(row.get('observed_at'), now) for row in rows]
    names = [str(row.get('event_type') or '-') for row in rows]
    time_w = max(len(clock) for clock in clocks)
    name_w = max(len('event'), *(len(name) for name in names))
    head = ' ' * time_w + '  ' + f'{"event":>{name_w}}'
    lines = [_gray('  ' + head)]
    for index, (clock, name) in enumerate(zip(clocks, names)):
        mark = '> ' if index == chosen else '  '
        lines.append(_paint(f'{mark}{clock:<{time_w}}  {name:>{name_w}}', marked=(index == chosen)))
    return lines


_SAMPLE_COLUMNS = (
    ('cpu', 'cpu_percent', 'cpu_state', 'percent'),
    ('mem', 'memory_bytes', 'memory_state', 'bytes'),
    ('read', 'read_bytes', 'read_state', 'bytes'),
    ('write', 'write_bytes', 'write_state', 'bytes'),
    ('rx', 'rx_bytes', 'rx_state', 'bytes'),
    ('tx', 'tx_bytes', 'tx_state', 'bytes'),
)


def _sample_table(rows, now, chosen=None):
    """One clock and the six readings, in columns. The names sit in the header."""
    clocks = [_clock(row.get('slot_start_utc'), now) for row in rows]
    cells = [[
        _measure(row.get(value), row.get(state), unit)
        for _label, value, state, unit in _SAMPLE_COLUMNS
    ] for row in rows]
    coverages = [(row.get('coverage') or '') for row in rows]
    labels = [label for label, _value, _state, _unit in _SAMPLE_COLUMNS]
    if any(coverages):
        labels.append('coverage')
        for index, coverage in enumerate(coverages):
            cells[index].append(coverage)
    time_w = max(len(clock) for clock in clocks)
    widths = [
        max(len(labels[index]), *(len(row[index]) for row in cells))
        for index in range(len(labels))
    ]
    gap = '  '
    head = ' ' * time_w + gap + gap.join(
        f'{label:>{widths[index]}}' for index, label in enumerate(labels))
    lines = [_gray('  ' + head)]
    for index, (clock, row) in enumerate(zip(clocks, cells)):
        mark = '> ' if index == chosen else '  '
        body = f'{clock:<{time_w}}' + gap + gap.join(
            f'{value:>{widths[column]}}' for column, value in enumerate(row))
        lines.append(_paint(mark + body, marked=(index == chosen)))
    return lines


def _metric(label, value, state, start, end, unit, now):
    text = _measure(value, state, unit)
    if state in {'ok', 'partial'} and start is not None and end is not None:
        text = f'{text} {_clock(start, now)}-{_clock(end, now)}'
    return f'{label} {text}'


def _measure(value, state, unit):
    if state == 'ok' and value is not None:
        return _quantity(value, unit)
    if state == 'partial' and value is not None:
        return f'{_quantity(value, unit)} partial'
    if state == 'gap':
        return 'gap'
    if state == 'partial':
        return 'partial'
    if state == 'unavailable':
        return 'unavailable'
    return '-'


def _quantity(value, unit):
    if unit == 'percent':
        shown = f'{float(value):.1f}'.rstrip('0').rstrip('.')
        return f'{shown}%'
    if unit == 'bytes':
        from ..visual import byte_text
        shown = byte_text(value)
        return str(value) if shown is None else shown
    return str(value)


def _source_line(sources, now):
    if not sources:
        return 'sources  none'
    ordered = sorted(sources, key=lambda row: (_SOURCE_ORDER.get(row['source'], 9), row['source']))
    parts = []
    for row in ordered:
        text = f"{row['source']} {row['state']}"
        if row.get('detail'):
            text += f" {row['detail']}"
        text += f" {_clock(row.get('observed_at'), now)}"
        parts.append(text)
    return 'sources  ' + '   '.join(parts)


def _clock(value, now):
    """Local clock for a person. Today is the time of day; an older moment keeps the date."""
    from datetime import datetime, timezone

    from ..model import stamp
    from ..visual import clock_text
    if value is None or value == '':
        return '-'
    raw = value
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        value = stamp(datetime.fromtimestamp(int(value), timezone.utc))
    shown = clock_text(value, now)
    return shown or str(raw)


def _latest_sources(path):
    return _query(
        path,
        '''SELECT source, slot_start, observed_at, observed_unix, state, detail
           FROM processes_sources_v1 AS older
           WHERE slot_start = (
               SELECT MAX(slot_start) FROM processes_sources_v1 AS newer
               WHERE newer.source = older.source)
           ORDER BY source''')


def _census_title(sources):
    for name in ('presence', 'census'):
        row = next((item for item in sources if item['source'] == name), None)
        if row is not None and row.get('state') not in (None, 'ok'):
            return f"census  {row['state']}"
    return 'census'


def _current_processes(path):
    mode = _metadata(path, 'census_mode') or 'scanner'
    if mode in ('subscriber', 'mixed') and _view_exists(path, 'processes_presence_v1'):
        return read_presence(path, limit=10000)
    return _latest_census(path)


def _metadata(path, key):
    rows = _query(path, 'SELECT value FROM metadata WHERE key=?', (key,))
    if not rows:
        return None
    return rows[0].get('value')


def _view_exists(path, name):
    rows = _query(
        path, "SELECT 1 AS present FROM sqlite_master WHERE type='view' AND name=?", (name,))
    return bool(rows)


def _latest_census(path):
    return _query(
        path,
        '''SELECT slot_start, observed_at, observed_unix, source_state,
                  instance_id, identity_key, name, pid, started_at
           FROM processes_census_v1
           WHERE slot_start = (SELECT MAX(slot_start) FROM processes_census_v1)
           ORDER BY pid, identity_key''')


def _bounded(path, view, order, kind, subject_id, limit):
    return _query(
        path,
        f'''SELECT * FROM {view}
            WHERE subject_kind=? AND subject_id=?
            ORDER BY {order}
            LIMIT ?''',
        (kind, subject_id, limit + 1))


def _cgroup_history(path, kind, subject_id, limit):
    """Newest per-device cgroup rows for one open group or engine. Missing views stay empty."""
    if kind not in {'group', 'engine'}:
        return []
    conn = open_reader(path)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name=?",
            ('processes_cgroup_io_v1',)).fetchone()
        if not found:
            return []
        return [dict(row) for row in conn.execute(
            '''SELECT slot_start, device, rbytes, rbytes_state, rbytes_from, rbytes_to,
                      wbytes, wbytes_state, wbytes_from, wbytes_to
               FROM processes_cgroup_io_v1
               WHERE subject_kind=? AND subject_id=?
               ORDER BY slot_start DESC, device DESC
               LIMIT ?''',
            (kind, subject_id, limit + 1))]
    finally:
        conn.close()


def _query(path, sql, args=()):
    conn = open_reader(path)
    try:
        return [dict(row) for row in conn.execute(sql, args)]
    finally:
        conn.close()


def _aligned_cgroup_rows(rows, limit):
    """Drop a split oldest slot. One slot wider than the row cap cannot be drawn."""
    clipped = len(rows) > limit
    kept = rows[:limit]
    overflow = False
    if clipped and kept:
        oldest = kept[-1]['slot_start']
        if rows[limit]['slot_start'] == oldest:
            kept = [row for row in kept if row['slot_start'] != oldest]
            overflow = not kept
    return kept, clipped, overflow


def _device_id(value):
    """Canonical major:minor. Display labels stay separate from this key."""
    text = '' if value is None else str(value)
    major, sep, minor = text.partition(':')
    if sep and major.isdecimal() and minor.isdecimal():
        return f'{int(major)}:{int(minor)}'
    return None


def _device_charts(rows):
    by_device = {}
    for row in rows:
        device = _device_id(row.get('device'))
        if device is None:
            continue
        major, minor = device.split(':')
        by_device.setdefault((int(major), int(minor)), []).append(row)
    charts = []
    for (major, minor), samples in sorted(by_device.items()):
        device = f'{major}:{minor}'
        for chart in _measured(samples, _CGROUP_SERIES, ('ok',)):
            direction = chart['label']
            chart['label'] = f'cgroup {device} {direction}'
            chart['device'] = device
            chart['direction'] = direction
            charts.append(chart)
    return charts


def _measured(samples, fields=_SERIES, states=('ok', 'partial')):
    """Series that have a real reading. A gap does not become a bar."""
    ordered = list(reversed(samples))
    found = []
    for label, value_key, state_key, start_key, end_key, unit in fields:
        windows = []
        for row in ordered:
            state = row.get(state_key)
            value = row.get(value_key)
            start = row.get(start_key)
            end = row.get(end_key)
            if state not in states or value is None or start is None or end is None:
                continue
            if int(end) <= int(start):
                continue
            windows.append({
                'bucket_start': int(start), 'bucket_end': int(end),
                'bucket_seconds': int(end) - int(start),
                'max': float(value), 'min': float(value),
            })
        if windows:
            found.append({
                'label': label, 'unit': unit, 'windows': windows,
                'value_key': value_key, 'state_key': state_key,
            })
    return found


def _dim_chart(lines):
    """The plot stays. Its bars go gray while another list has the selection."""
    from ..visual import Painted
    dimmed = []
    for line in lines:
        text = str(line)
        spans = tuple((index, index + 1, 'gray') for index, char in enumerate(text) if char in '█_')
        dimmed.append(Painted(text, spans, False) if spans else line)
    return dimmed


def _one_chart(series, width, end, column, today=None):
    from ..metrics.screen import column_chart
    if end is None:
        return column_chart(series['windows'], width, 5, series['unit'], zone=None, today=today)
    return column_chart(
        series['windows'], width, 5, series['unit'], now=end, column_seconds=column,
        zone=None, today=today)


def _column_seconds(series, shift):
    widths = [int(window['bucket_seconds']) for window in series['windows']]
    base = max(1, min(widths) if widths else 1)
    return base * (1 << max(0, int(shift)))


def _period_stats(windows, start, end):
    chosen = []
    for window in windows:
        if start is not None and int(window['bucket_end']) <= int(start):
            continue
        if end is not None and int(window['bucket_start']) >= int(end):
            continue
        chosen.append(window)
    if not chosen:
        return None, None, None
    latest = max(chosen, key=lambda window: window['bucket_end'])
    values = [window['max'] for window in chosen]
    return latest['max'], min(values), max(values)


def _live_current(item, current, latest, devices):
    """Live 'now' follows the newest sample. A gap is not the previous number."""
    from ..metrics.screen import value_text
    device = item.get('device')
    if device:
        direction = item.get('direction')
        rows = [
            row for row in devices
            if _device_id(row.get('device')) == device and row.get('slot_start') is not None
        ]
        if not rows:
            return value_text(current, item['unit'])
        newest = max(rows, key=lambda row: int(row['slot_start']))
        state_key = item.get('state_key')
        if not state_key:
            state_key = 'rbytes_state' if direction == 'read' else 'wbytes_state'
        state = newest.get(state_key)
        if state in {'gap', 'unavailable'}:
            return state
        return value_text(current, item['unit'])
    if latest is None:
        return value_text(current, item['unit'])
    value_key = item.get('value_key')
    state_key = item.get('state_key')
    if not value_key or not state_key:
        return value_text(current, item['unit'])
    state = latest.get(state_key)
    if state in {'gap', 'unavailable'}:
        return state
    if state == 'partial' and latest.get(value_key) is None:
        return 'partial'
    return value_text(current, item['unit'])


def _metric_table(series, chosen, start, end, *, mark=True, current_label='now',
                  latest=None, devices=()):
    from ..metrics.screen import value_text
    body = []
    for item in series:
        current, low, high = _period_stats(item['windows'], start, end)
        body.append((
            item['label'],
            _live_current(item, current, latest, devices),
            value_text(low, item['unit']),
            value_text(high, item['unit']),
        ))
    if not body:
        return [_gray(f"{'':3}{current_label:>{len(current_label)}}  {'min':>3}  {'max':>3}")]
    name_w = max(len(label) for label, _current, _low, _high in body)
    now_w = max(len(current_label), *(len(row[1]) for row in body))
    min_w = max(len('min'), *(len(row[2]) for row in body))
    max_w = max(len('max'), *(len(row[3]) for row in body))
    gap = 2 + name_w + 1
    lines = [_gray(f"{'':{gap}}{current_label:>{now_w}}  {'min':>{min_w}}  {'max':>{max_w}}")]
    for label, current, low, high in body:
        cursor = '> ' if mark and label == chosen else '  '
        prefix = f"{cursor}{label:<{name_w}} {current:>{now_w}}  "
        low_at = len(prefix)
        middle = f"{low:>{min_w}}  "
        text = prefix + middle + f"{high:>{max_w}}"
        spans = ((low_at, low_at + min_w, 'gray'), (low_at + len(middle), low_at + len(middle) + max_w, 'gray'))
        lines.append(_marked(text, spans, mark and label == chosen))
    return lines


def _identity_line(row, tracked):
    latest = row.get('latest') or {}
    state = latest.get('runtime_state') or ''
    pid = row.get('pid')
    parts = [row.get('name') or '-', row.get('kind') or '-']
    if state:
        parts.append(state)
    parts.append(f"pid {pid if pid is not None else '-'}")
    parts.append(tracked)
    return '  '.join(parts)


def _tracked_label(origin, now):
    from ..metrics.screen import _duration_text
    if origin is None:
        return 'tracked -'
    if now is None:
        return f"since {_clock(origin, None)}"
    seconds = max(0, int(now.timestamp()) - int(origin))
    return f'tracked {_duration_text(seconds)}'


def _tracked_origin(path, kind, subject_id, row):
    from ..model import parse_stamp
    found = []
    for sql in (
            '''SELECT MIN(slot_start) AS started FROM processes_samples_v1
               WHERE subject_kind=? AND subject_id=?''',
            '''SELECT MIN(observed_unix) AS started FROM processes_events_v1
               WHERE subject_kind=? AND subject_id=? AND event_type='discovered' '''):
        rows = _query(path, sql, (kind, subject_id))
        if rows and rows[0].get('started') is not None:
            found.append(int(rows[0]['started']))
    if found:
        return min(found)
    started = (row.get('latest') or {}).get('started_at')
    if not started:
        return None
    try:
        return int(parse_stamp(started).timestamp())
    except (TypeError, ValueError):
        return None


def _marked(text, spans, marked):
    from ..visual import Painted
    if not spans and not marked:
        return text
    return Painted(text, tuple(spans), marked)


def _gray(text):
    from ..visual import Painted
    if not text:
        return ''
    return Painted(text, ((0, len(text), 'gray'),), False)


def _paint(text, marked=False):
    from ..visual import Painted
    spans = []
    for word, color in _MARKS:
        start = 0
        while True:
            found = text.find(word, start)
            if found < 0:
                break
            spans.append((found, found + len(word), color))
            start = found + len(word)
    if not spans and not marked:
        return text
    return Painted(text, tuple(spans), marked)


def _fit(line, width):
    from ..visual import clip
    return clip(line, width)
