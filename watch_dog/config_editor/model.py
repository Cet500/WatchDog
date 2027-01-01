"""Screenless editor state. Tests drive it without a terminal."""

from dataclasses import dataclass
import re

from ..terminal_output import input_window
from .document import ConfigEditError, _plain, source_defaults
from .view import (
    add_rows, choice_hint, describe_value, field_choices, field_hint, overview_rows,
    scalar_items, section_rows, value_style,
)


_NUMBER = re.compile(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')
_WHOLE = re.compile(r'[+-]?\d+')
_INT_PARTIAL = re.compile(r'[+-]?\d*')
_NUMBER_PARTIAL = re.compile(r'[+-]?(?:\d+\.?\d*|\.\d*)?')
_SKIP = ('header', 'gap')


@dataclass
class Frame:
    origin: tuple
    rows: list
    cursor: int = 0
    scroll: int = 0


class EditorModel:
    def __init__(self, session):
        self.session = session
        rows = overview_rows(session)
        self.frames = [Frame((), rows, _first_selectable(rows, session))]
        self.mode = 'list'
        self._start_draft()
        self.error = ''
        self.notice = ''
        self.lang = 'en'
        self.pending = None
        self.edit_pointer = None
        self.edit_kind = ''
        self.toggle_value = False
        self.choice_index = 0
        self.delete_pointer = None
        self.delete_text = ''
        self.preview_scroll = 0
        self.done = False
        self.exit_code = 0
        self.narrow = False
        self.caret_at = None

    @property
    def frame(self):
        return self.frames[-1]

    def handle(self, event):
        if self.done or event in (None, 'resize'):
            return
        if self.narrow:
            if event == 'quit' and self.mode == 'list' and not self.session.changed:
                self.done = True
            return
        if isinstance(event, tuple):
            if self.mode in ('edit', 'add_text') and event[0] == 'text':
                self._insert(event[1])
            return
        if event == 'lang' and self.mode not in ('edit', 'add_text'):
            self.lang = 'ru' if self.lang == 'en' else 'en'
            return
        handler = {
            'list': self._list,
            'edit': self._edit,
            'add_text': self._edit,
            'toggle': self._toggle,
            'choice': self._choice,
            'add': self._add,
            'preview': self._preview,
            'discard': self._discard,
            'delete': self._delete,
            'conflict': self._conflict,
        }.get(self.mode, self._list)
        handler(event)

    def lines(self, rows, cols):
        rows, cols = max(0, int(rows)), max(0, int(cols))
        self.caret_at = None
        self._refresh()
        self.narrow = rows < 6 or cols < 20
        if self.narrow:
            hint = 'q quit' if self.mode == 'list' and not self.session.changed else 'Resize to 20x6'
            return ['Window is too small' if cols >= 20 else 'Too small', hint][:rows]
        header = [visible(f'{self.session.module}  {self.session.path}'), '']
        guide = paint(self._guide(), ((0, len(self._guide()), 'hint'),)) if self._guide() else ''
        status = self._status_line()
        if self.mode in ('edit', 'add_text') and self.edit_kind == 'list':
            body, line_index, column = self._list_editor(rows, cols)
            header = header[:max(0, rows - _chrome(rows) - len(body))]
            self.caret_at = (len(header) + 1 + line_index, column)
            hint = 'Up/Down line  Left/Right Home/End Del  Enter apply  Esc back'
            items, scroll = [], 0
        elif self.mode in ('edit', 'add_text'):
            shown_draft, column, self.input_start = input_window(
                self.draft, self.caret, cols - 1, self.input_start,
            )
            body = self._input_lines(shown_draft)
            header = header[:max(0, rows - _chrome(rows) - len(body))]
            self.caret_at = (len(header) + 1, column)
            hint = 'Left/Right Home/End Del  Enter apply  Esc back'
            items, scroll = [], 0
        elif self.mode == 'toggle':
            body = self._toggle_lines()
            hint = 'left right choose  Enter apply  Esc back'
            items, scroll = [], 0
        elif self.mode == 'choice':
            body = self._choice_lines(rows - _chrome(rows))
            hint = 'up down choose  Enter apply  Esc back'
            items, scroll = [], 0
        elif self.mode == 'preview':
            body = ['Save these changes?']
            hint = 'y write  n cancel'
            items = [_diff_line(line) for line in self.session.diff_lines()] or ['(no difference)']
            scroll = self.preview_scroll
        elif self.mode == 'discard':
            body = ['Unsaved changes.']
            hint = 'Esc return  q quit and discard'
            if len(hint) >= cols:
                hint = 'Esc back  q discard'
            items, scroll = [], 0
        elif self.mode == 'delete':
            body = ['Delete this?', '', visible(self.delete_text)]
            hint = 'y delete  n cancel'
            items, scroll = [], 0
        elif self.mode == 'conflict':
            body = ['The file changed outside this editor.']
            hint = 'r reopen  Esc keep edits'
            items, scroll = [], 0
        else:
            body = []
            hint = self._list_hint(cols)
            items, scroll = self._browser_items(rows, len(header))
            if self.mode == 'add' and not self.frame.rows:
                body = ['Nothing to add. Edit an existing row, or press Esc.']
        # A short terminal still needs the target, active choice or a scrollable diff.
        if self.mode in ('toggle', 'choice', 'delete', 'preview'):
            room = rows - _chrome(rows) - len(body) - min(2, len(items))
            header = header[:max(0, room)]
        if len(hint) >= cols and self.mode in ('choice', 'toggle'):
            hint = '←→ Enter apply Esc'
        if len(hint) >= cols and self.mode in ('edit', 'add_text'):
            hint = 'Enter apply  Esc'
        shown = _paint(header + body, items, scroll, hint, rows, cols, guide, status)
        if shown:
            hint_text = str(shown[-1])
            shown[-1] = paint(hint_text, ((0, len(hint_text), 'hint'),))
        return [clip_visible(line, cols) for line in shown]

    def _guide(self):
        if self.mode == 'choice':
            options = self._choices()
            if not options:
                return ''
            return choice_hint(options[self.choice_index], self.lang)
        if self.mode in ('edit', 'add_text'):
            name = 'id' if self.mode == 'add_text' else (
                self.edit_pointer[-1] if self.edit_pointer else '')
            return field_hint(name, self.lang, self.session.module)
        if self.mode not in ('list', 'add'):
            return ''
        row = self._current()
        if row is None:
            return ''
        if row.action in ('edit', 'fixed') and row.pointer[:1] == ('field',):
            return field_hint(row.pointer[-1], self.lang, self.session.module)
        if row.action == 'add-stage' and 'stages' not in self.session.doc.get('storage', {}):
            pair = (
                'The first manual stage replaces the standard rollup schedule.',
                'Первая ручная ступень заменит штатную схему укрупнения.',
            )
            return pair[1] if self.lang == 'ru' else pair[0]
        if row.key == 'storage:default' and self.session.module == 'processes':
            defaults = source_defaults('processes', 'storage')
            snap = defaults['snapshot_retention_seconds']
            event = defaults['event_retention_seconds']
            sample = defaults['sample_retention_seconds']
            if self.lang == 'ru':
                return f'Снимки {snap} с, события {event} с, замеры {sample} с. Enter добавит раздел.'
            return f'Snapshots {snap}s, events {event}s, samples {sample}s. Enter opens Add.'
        phrases = {
            'default': ('Using defaults. Enter opens the Add menu.',
                        'Действуют настройки по умолчанию. Enter откроет меню добавления.'),
            'open': ('Open this block.', 'Открыть этот блок.'),
            'add': ('Add this block.', 'Добавить этот блок.'),
            'open-existing': ('Open the existing block.', 'Открыть существующий блок.'),
        }
        action = 'add' if row.action.startswith('add') else row.action
        pair = phrases.get(action)
        if pair is None:
            return ''
        return pair[1] if self.lang == 'ru' else pair[0]

    def _status_line(self):
        if self.error and self.mode in ('list', 'add', 'toggle', 'choice', 'preview', 'conflict'):
            text = visible(self.error)
            return paint(text, ((0, len(text), 'error'),))
        if self.notice:
            text = visible(self.notice)
            return paint(text, ((0, len(text), 'hint'),))
        if self.session.changed:
            return paint('unsaved changes', ((0, len('unsaved changes'), 'warn'),))
        return ''

    def _list(self, key):
        if key == 'up':
            self._move(-1)
        elif key == 'down':
            self._move(1)
        elif key == 'enter':
            self._open_current()
        elif key == 'add':
            self._open_add()
        elif key == 'save':
            self._open_preview()
        elif key == 'delete':
            self._ask_delete()
        elif key == 'quit':
            if self.session.changed:
                self.mode = 'discard'
                self.error = ''
            else:
                self.done = True
        elif key == 'back' and len(self.frames) > 1:
            self.frames.pop()
            self.error = ''
            self._refresh()
        elif key == 'undo':
            self._undo()

    def _edit(self, key):
        if key == 'backspace':
            if self.caret:
                self.draft = self.draft[:self.caret - 1] + self.draft[self.caret:]
                self.caret -= 1
        elif key == 'delete':
            self.draft = self.draft[:self.caret] + self.draft[self.caret + 1:]
        elif key == 'home':
            self.caret = self._line_start() if self.edit_kind == 'list' else 0
        elif key == 'end':
            self.caret = self._line_end() if self.edit_kind == 'list' else len(self.draft)
        elif key == 'up' and self.edit_kind == 'list':
            self._move_list_line(-1)
        elif key == 'down' and self.edit_kind == 'list':
            self._move_list_line(1)
        elif key == 'left':
            self.caret = max(0, self.caret - 1)
        elif key == 'right':
            self.caret = min(len(self.draft), self.caret + 1)
        elif key == 'enter':
            self._apply_draft()
        elif key == 'back':
            if self.mode == 'add_text':
                self.pending = None
                self.mode = 'add'
                self._start_draft()
                self.error = ''
                return
            self._close_form()

    def _insert(self, text):
        for ch in text:
            proposed = self.draft[:self.caret] + ch + self.draft[self.caret:]
            if not _can_type(self.edit_kind, proposed):
                continue
            self.draft = proposed
            self.caret += 1

    def _toggle(self, key):
        if key in ('left', 'right'):
            self.toggle_value = not self.toggle_value
        elif key == 'enter':
            try:
                self.session.set_value(self.edit_pointer, self.toggle_value)
            except ConfigEditError as exc:
                self.error = str(exc)
                return
            self.error = ''
            self._refresh()
        elif key == 'back':
            self._close_form()

    def _choice(self, key):
        options = self._choices()
        if key in ('up', 'left'):
            self.choice_index = max(0, self.choice_index - 1)
        elif key in ('down', 'right'):
            self.choice_index = min(len(options) - 1, self.choice_index + 1)
        elif key == 'enter':
            if not options:
                return
            selected = options[self.choice_index]
            name = self.edit_pointer[-1] if self.edit_pointer else ''
            try:
                if name == 'max_body_bytes' and selected == 'default':
                    self.session.delete(self.edit_pointer)
                elif name == 'max_body_bytes' and selected == 'number':
                    current = _lookup(self.session.doc, self.edit_pointer)
                    plain = None if current is None else _plain(current)
                    self.edit_kind = 'int'
                    self._start_draft(str(plain) if type(plain) is int else '')
                    self.mode = 'edit'
                    self.error = ''
                    return
                else:
                    self.session.set_value(self.edit_pointer, selected)
            except ConfigEditError as exc:
                self.error = str(exc)
                return
            self.error = ''
            self._refresh()
        elif key == 'back':
            self._close_form()

    def _choices(self):
        if not self.edit_pointer:
            return ()
        return field_choices(self.session.module, self.edit_pointer[-1])

    def _add(self, key):
        if key == 'up':
            self._move(-1)
        elif key == 'down':
            self._move(1)
        elif key == 'enter':
            self._choose_add()
        elif key == 'back':
            if len(self.frames) > 1 and self.frame.origin == ('add',):
                self.frames.pop()
            self.mode = 'list'
            self.error = ''
        elif key == 'undo':
            self._undo()

    def _preview(self, key):
        if key == 'up':
            self.preview_scroll = max(0, self.preview_scroll - 1)
        elif key == 'down':
            self.preview_scroll += 1
        elif key == 'yes':
            self._confirm_save()
        elif key in ('no', 'back'):
            self.mode = 'list'
            self.notice = ''

    def _discard(self, key):
        if key == 'quit':
            self.done = True
        elif key == 'back':
            self.mode = 'list'

    def _delete(self, key):
        if key == 'yes':
            try:
                self.session.delete(self.delete_pointer)
            except ConfigEditError as exc:
                self.error = str(exc)
                self.mode = 'list'
                return
            rows = overview_rows(self.session)
            self.frames = [Frame((), rows, _first_selectable(rows, self.session))]
            self.mode = 'list'
            self.error = ''
            self.notice = ''
        elif key in ('no', 'back'):
            self.mode = 'list'

    def _conflict(self, key):
        if key == 'reload':
            try:
                self.session.reload()
            except ConfigEditError as exc:
                self.error = str(exc)
                return
            rows = overview_rows(self.session)
            self.frames = [Frame((), rows, _first_selectable(rows, self.session))]
            self.mode = 'list'
            self.error = ''
            self.notice = 'reopened'
        elif key == 'back':
            self.mode = 'list'
            self.notice = ''

    def _open_current(self):
        row = self._current()
        if row is None or row.action in _SKIP:
            return
        if row.action == 'default':
            self._open_add(row.pointer[1])
            return
        if row.action == 'open':
            spec = _section_spec(row)
            self.frames.append(Frame(('section', *spec), section_rows(self.session, spec)))
            self.error = ''
            return
        if row.action != 'edit':
            return
        self.edit_pointer = row.pointer
        self.edit_kind = row.value_kind
        self.error = ''
        if row.value_kind == 'bool':
            current = self._toggle_current()
            self.toggle_value = True if current is None else not bool(_plain(current))
            self.mode = 'toggle'
            return
        if row.value_kind == 'choice':
            options = field_choices(self.session.module, row.pointer[-1])
            current = _lookup(self.session.doc, row.pointer)
            plain = None if current is None else _plain(current)
            if plain in options:
                self.choice_index = options.index(plain)
            elif str(plain) in options:
                self.choice_index = options.index(str(plain))
            else:
                self.choice_index = 0
            self.mode = 'choice'
            return
        current = _lookup(self.session.doc, row.pointer)
        if row.value_kind == 'toml':
            items = [] if current is None else scalar_items(current)
            if items is not None:
                self.edit_kind = 'list'
                self._start_draft('\n'.join(items))
                self.mode = 'edit'
                return
        self._start_draft('' if current is None else describe_value(current))
        self.mode = 'edit'

    def _start_draft(self, text=''):
        self.draft = text
        self.caret = len(text)
        self.input_start = 0
        self.list_scroll = 0

    def _open_add(self, name=None):
        rows = add_rows(self.session)
        cursor = next((i for i, row in enumerate(rows) if row.key == f'add:{name}'), 0)
        self.frames.append(Frame(('add',), rows, cursor))
        self.mode = 'add'
        self.error = ''

    def _choose_add(self):
        row = self._current()
        if row is None:
            return
        if row.action == 'open-existing':
            spec = row.pointer[1:]
            self.frames[-1] = Frame(('section', *spec), section_rows(self.session, spec))
            self.mode = 'list'
            return
        if row.action == 'add-kind':
            self.pending = ('check', row.pointer[1])
            self._start_draft()
            self.edit_kind = 'str'
            self.error = ''
            self.mode = 'add_text'
            return
        if row.action == 'add-rule':
            self.pending = ('rule',)
            self._start_draft()
            self.edit_kind = 'str'
            self.error = ''
            self.mode = 'add_text'
            return
        replacing = False
        try:
            if row.action == 'add-group':
                self.session.add_group(row.pointer[1])
                spec = ('group', row.pointer[1])
            elif row.action == 'add-stage':
                storage = self.session.doc.get('storage')
                replacing = storage is None or 'stages' not in storage
                index = self.session.add_stage()
                spec = ('stage', index)
            elif row.action == 'add-section':
                self.session.add_section(row.pointer[1])
                spec = _named_section(row.pointer[1])
            else:
                return
        except ConfigEditError as exc:
            self.error = str(exc)
            return
        self.frames[-1] = Frame(('section', *spec), section_rows(self.session, spec))
        self.mode = 'list'
        if row.action == 'add-stage' and replacing:
            pair = (
                'The first stage replaces the standard storage scheme.',
                'Первая ступень заменяет штатную схему хранения.',
            )
            self.notice = pair[1] if self.lang == 'ru' else pair[0]
        else:
            self.notice = ''

    def _apply_draft(self):
        if self.mode == 'add_text':
            self._apply_new_id()
            return
        try:
            if self.edit_kind == 'list':
                parsed = _parse_list(self.draft)
            else:
                parsed = parse_draft(self.edit_kind, self.draft)
            self.session.set_value(self.edit_pointer, parsed)
        except ConfigEditError as exc:
            self.error = str(exc)
            return
        self._close_form()
        self._refresh()

    def _apply_new_id(self):
        ident = self.draft.strip()
        if not ident or any(ord(ch) < 32 or ord(ch) == 127 for ch in ident):
            self.error = 'id: nonempty string required'
            return
        try:
            if self.pending[0] == 'check':
                index = self.session.add_check(self.pending[1], ident)
                spec = ('check', index)
            else:
                index = self.session.add_rule(ident)
                spec = ('rule', index)
        except ConfigEditError as exc:
            self.error = str(exc)
            return
        self.frames[-1] = Frame(('section', *spec), section_rows(self.session, spec))
        self.mode = 'list'
        self._start_draft()
        self.error = ''
        self.notice = ''
        if self.pending and self.pending[0] == 'check' and self.pending[1] == 'command':
            pair = (
                'The command stub reports unknown until you replace it.',
                'Заготовка команды даёт unknown, пока вы её не замените.',
            )
            self.notice = pair[1] if self.lang == 'ru' else pair[0]

    def _open_preview(self):
        if not self.session.changed:
            self.notice = 'no changes'
            return
        try:
            self.session.validate()
        except ConfigEditError as exc:
            self.error = str(exc)
            return
        self.mode = 'preview'
        self.preview_scroll = 0
        self.error = ''

    def _confirm_save(self):
        try:
            result = self.session.save()
        except ConfigEditError as exc:
            self.error = str(exc)
            self.mode = 'list'
            return
        if result.status in ('conflict', 'missing'):
            self.mode = 'conflict'
            self.error = 'The file is gone.' if result.status == 'missing' else ''
            return
        self.mode = 'list'
        self.notice = 'saved' if result.status == 'saved' else 'no changes'
        self._refresh()

    def _ask_delete(self):
        row = self._current()
        if row is None or not row.deletable:
            return
        self.delete_pointer = row.pointer
        self.delete_text = row.detail or row.label
        self.mode = 'delete'
        self.error = ''

    def _close_form(self):
        self.mode = 'list'
        self._start_draft()
        self.error = ''

    def _refresh(self):
        refreshed = []
        for frame in self.frames:
            if frame.origin == ('add',):
                rows = add_rows(self.session)
            elif frame.origin[:1] == ('section',):
                rows = section_rows(self.session, frame.origin[1:])
            else:
                rows = overview_rows(self.session)
            key = frame.rows[frame.cursor].key if frame.rows and frame.cursor < len(frame.rows) else None
            cursor = next((index for index, row in enumerate(rows) if row.key == key), min(frame.cursor, max(0, len(rows) - 1)))
            cursor = _nearest_selectable(rows, cursor, self.session)
            if not rows:
                cursor = 0
            refreshed.append(Frame(frame.origin, rows, cursor, frame.scroll))
        self.frames = refreshed

    def _move(self, delta):
        count = len(self.frame.rows)
        if count <= 0:
            return
        index = self.frame.cursor
        for _ in range(count):
            nxt = index + delta
            if nxt < 0 or nxt >= count:
                return
            index = nxt
            if self.frame.rows[index].action not in _SKIP or self._header_selectable(self.frame.rows[index]):
                self.frame.cursor = index
                self._follow()
                return

    def _follow(self):
        visible_rows = 8
        if self.frame.cursor < self.frame.scroll:
            self.frame.scroll = self.frame.cursor
        elif self.frame.cursor >= self.frame.scroll + visible_rows:
            self.frame.scroll = self.frame.cursor - visible_rows + 1

    def _current(self):
        rows = self.frame.rows
        if not rows:
            return None
        self.frame.cursor = min(self.frame.cursor, len(rows) - 1)
        return rows[self.frame.cursor]

    def _row_text(self, index):
        row = self.frame.rows[index]
        if row.action == 'gap':
            return ''
        changed = self.session.scope_changed(_row_scope(row))
        if row.action == 'header':
            label = row.label
            selected = changed and index == self.frame.cursor
            token = 'changed' if changed else 'header'
            text = f'> {label}' if selected else label
            mark = text.find('(not set)')
            spans = [(0, len(text), token)]
            if mark >= 0 and not changed:
                spans = [
                    (0, mark, 'header'),
                    (mark, mark + len('(not set)'), 'missing'),
                ]
            return paint(text, spans, marked=selected)
        selected = index == self.frame.cursor
        mark = '> ' if selected else '  '
        label = row.label
        text = mark + label
        spans = []
        if row.pointer[:2] == ('item', 'checks') and label.startswith('[') and ']  ' in label:
            bracket, rest = label.split(']  ', 1)
            note = ''
            ident = rest
            if rest.endswith('  off'):
                ident = rest[:-len('  off')]
                note = 'off'
            kind_text = bracket + ']'
            start = len(mark)
            kind_end = start + len(kind_text)
            id_at = kind_end + 2
            id_style = 'missing' if note else ('changed' if changed else 'white')
            spans = [
                (start, kind_end, 'key'),
                (id_at, id_at + len(ident), id_style),
            ]
            if note:
                note_at = id_at + len(ident) + 2
                spans.append((note_at, note_at + len(note), 'missing'))
        elif row.pointer[:1] == ('field',) and '  ' in label:
            name, rest = label.split('  ', 1)
            start = len(mark)
            change = self.session.field_change(row.pointer)
            spans.append((start, start + len(name), 'changed' if change is not None else 'key'))
            value_at = start + len(name) + 2
            spans.append((value_at, value_at + len(rest), value_style(name, rest)))
            if change is not None:
                present, old = change
                shown = describe_value(old) if present else '(not set)'
                old_at = len(text) + 2
                text = f'{text}  {shown}'
                spans.append((old_at, old_at + len(shown), 'missing'))
        elif row.pointer[:1] == ('field',):
            start = len(mark)
            change = self.session.field_change(row.pointer)
            spans.append((start, start + len(label), 'changed' if change is not None else 'key'))
        elif '  ' in label:
            name, rest = label.split('  ', 1)
            start = len(mark)
            spans.append((start, start + len(name), 'changed' if changed else 'key'))
            value_at = start + len(name) + 2
            spans.extend(_value_spans(value_at, rest, value_style(name, rest)))
        elif changed:
            spans.append((0, len(text), 'changed'))
        return paint(text, spans, marked=selected)

    def _bullet_lines(self, row):
        if row.pointer[:1] != ('field',):
            return []
        current = _lookup(self.session.doc, row.pointer)
        items = scalar_items(current)
        if not items:
            return []
        lines = []
        for item in items:
            text = f'  - {item}'
            lines.append(paint(text, ((2, 3, 'white'), (4, len(text), 'value'))))
        return lines

    def _browser_items(self, screen_rows, header_len):
        items = []
        anchors = []
        for index, row in enumerate(self.frame.rows):
            anchors.append(len(items))
            items.append(self._row_text(index))
            items.extend(self._bullet_lines(row))
        window = max(1, screen_rows - _chrome(screen_rows) - header_len)
        if not anchors:
            return items, 0
        cursor = min(self.frame.cursor, len(anchors) - 1)
        anchor = anchors[cursor]
        next_anchor = anchors[cursor + 1] if cursor + 1 < len(anchors) else len(items)
        end = max(anchor, next_anchor - 1)
        # Headers after the last selectable row cannot take the cursor, so keep
        # that tail on screen when the selected row still fits.
        if not any(_can_select(row, self.session) for row in self.frame.rows[cursor + 1:]):
            end = max(end, len(items) - 1)
        scroll = self.frame.scroll
        if end >= scroll + window:
            scroll = end - window + 1
        if anchor < scroll:
            scroll = anchor
        self.frame.scroll = max(0, scroll)
        return items, self.frame.scroll

    def _list_editor(self, rows, cols):
        title = str(self.edit_pointer[-1] if self.edit_pointer else 'value')
        lines = self.draft.split('\n')
        line_index, column = _caret_in_line(self.draft, self.caret)
        line_index = min(line_index, len(lines) - 1)
        # Keep the title, error and current item even when the path no longer fits.
        room = rows - _chrome(rows) - 1 - bool(self.error)
        item_slots = room - 2 if room >= 3 else room
        self.list_scroll = min(self.list_scroll, line_index, max(0, len(lines) - item_slots))
        self.list_scroll = max(self.list_scroll, line_index - item_slots + 1)
        visible = lines[self.list_scroll:self.list_scroll + item_slots]
        body = [paint(title, ((0, len(title), 'header'),))]
        width = max(1, cols - 3)  # two cells for the marker, one for the cursor
        for offset, item in enumerate(visible):
            index = self.list_scroll + offset
            if index == line_index:
                shown, caret_column, self.input_start = input_window(
                    item, column, width, self.input_start,
                )
                column = caret_column + 2
            else:
                shown = item[:width]
            text = f'- {shown}'
            body.append(paint(text, ((0, 1, 'white'), (2, len(text), 'value'))))
        if self.error:
            body.append(paint(self.error, ((0, len(self.error), 'error'),)))
        return body, line_index - self.list_scroll, column

    def _line_start(self):
        line, _column = _caret_in_line(self.draft, self.caret)
        return _line_offset(self.draft, line)

    def _line_end(self):
        line, _column = _caret_in_line(self.draft, self.caret)
        lines = self.draft.split('\n')
        line = min(line, len(lines) - 1)
        return _line_offset(self.draft, line) + len(lines[line])

    def _move_list_line(self, delta):
        lines = self.draft.split('\n')
        line, column = _caret_in_line(self.draft, self.caret)
        target = line + delta
        if target < 0:
            return
        if target >= len(lines):
            if delta > 0 and lines[-1] != '':
                self.draft += '\n'
                self.caret = len(self.draft)
                self.input_start = 0
            return
        column = min(column, len(lines[target]))
        self.caret = _line_offset(self.draft, target) + column
        self.input_start = 0

    def _undo(self):
        row = self._current()
        if row is None:
            return
        scope = _row_scope(row)
        if not self.session.scope_changed(scope):
            return
        try:
            self.session.revert(scope)
        except ConfigEditError as exc:
            self.error = str(exc)
            return
        self.error = ''
        self._refresh()

    def _header_selectable(self, row):
        return row.action == 'header' and self.session.scope_changed(_row_scope(row))

    def _input_lines(self, shown):
        if self.mode == 'add_text':
            title = 'id'
        else:
            title = self.edit_pointer[-1] if self.edit_pointer else 'value'
        title = str(title)
        lines = [paint(title, ((0, len(title), 'header'),)), shown]
        if self.error:
            lines.append(paint(self.error, ((0, len(self.error), 'error'),)))
        return lines

    def _toggle_current(self):
        current = _lookup(self.session.doc, self.edit_pointer)
        if current is None and len(self.edit_pointer) == 3:
            _, section, field = self.edit_pointer
            return source_defaults(self.session.module, section).get(field)
        if current is None and self.edit_pointer == ('field', 'split_utc_hour'):
            return False
        return current

    def _toggle_lines(self):
        name = str(self.edit_pointer[-1] if self.edit_pointer else 'value')
        current = self._toggle_current()
        if current is None:
            now = 'not set'
        else:
            now = 'yes' if bool(_plain(current)) else 'no'
        no = '> no' if not self.toggle_value else '  no'
        yes = '> yes' if self.toggle_value else '  yes'
        choice = f'{no}    {yes}'
        no_at = choice.index('no')
        yes_at = choice.index('yes')
        now_line = f'now {now}'
        now_style = {'yes': 'add', 'no': 'remove'}.get(now, 'missing')
        return [
            paint(name, ((0, len(name), 'header'),)),
            paint(now_line, ((4, 4 + len(now), now_style),)),
            paint(choice, (
                (no_at, no_at + 2, 'remove'),
                (yes_at, yes_at + 3, 'add'),
            )),
        ]

    def _choice_lines(self, room):
        name = str(self.edit_pointer[-1] if self.edit_pointer else 'value')
        current = _lookup(self.session.doc, self.edit_pointer)
        if current is None and name == 'interval_seconds':
            root = describe_value(self.session.doc.get('interval_seconds', ''))
            now = f'inherits {root}'
        elif current is None and name == 'max_body_bytes':
            now = 'default 65536'
        else:
            now = 'not set' if current is None else str(_plain(current))
        now_line = f'now {now}'
        lines = [
            paint(name, ((0, len(name), 'header'),)),
            paint(now_line, ((4, 4 + len(now), 'value'),)),
            '',
        ]
        for index, value in enumerate(self._choices()):
            mark = '>' if index == self.choice_index else ' '
            lines.append(f'{mark} {value}')
        if len(lines) > room:
            # Keep the field and its current value, then show a page of choices.
            count = room - 2
            start = 3 + max(0, self.choice_index - count + 1)
            return lines[:2] + lines[start:start + count]
        return lines

    def _list_hint(self, cols):
        mark = 'L ru' if self.lang == 'ru' else 'L en'
        if self.mode == 'add':
            text = 'up down  Enter  u undo  Esc back'
        elif len(self.frames) > 1:
            text = 'up down  Enter  a add  s save  d delete  u undo  Esc back  q quit'
        else:
            text = 'up down  Enter  a add  s save  d delete  u undo  q quit'
        full = f'{text}  {mark}'
        if len(full) < cols:
            return full
        if self.mode == 'add':
            return 'Enter  u  Esc back'
        if len(self.frames) > 1:
            return 'Enter a s d u Esc q'
        return 'Enter a add s save q quit L' if cols >= 28 else 'Enter a s d u q L'


def _caret_in_line(text, caret):
    caret = min(max(0, caret), len(text))
    before = text[:caret]
    return before.count('\n'), len(before.rsplit('\n', 1)[-1])


def _line_offset(text, line):
    lines = text.split('\n')
    line = min(max(0, line), len(lines) - 1)
    return sum(len(lines[index]) + 1 for index in range(line))


def _parse_list(text):
    lines = text.split('\n')
    if len(lines) > 1 and lines[-1] == '':
        lines.pop()
    if lines == ['']:
        return []
    return lines


def _value_spans(start, text, style):
    if style != 'value' or ' / ' not in text:
        return [(start, start + len(text), style)]
    spans = []
    offset = 0
    while True:
        mark = text.find(' / ', offset)
        if mark < 0:
            if offset < len(text):
                spans.append((start + offset, start + len(text), style))
            return spans
        if mark > offset:
            spans.append((start + offset, start + mark, style))
        spans.append((start + mark, start + mark + 3, 'white'))
        offset = mark + 3


def parse_draft(kind, text):
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ConfigEditError('control characters are not allowed')
    if kind == 'str':
        return text
    stripped = text.strip()
    if kind == 'int':
        if not _WHOLE.fullmatch(stripped):
            raise ConfigEditError('whole number required')
        return int(stripped)
    if kind == 'number':
        if not _NUMBER.fullmatch(stripped):
            raise ConfigEditError('finite number required')
        if any(mark in stripped for mark in '.eE'):
            return float(stripped)
        return int(stripped)
    if kind == 'toml':
        import tomllib
        try:
            data = tomllib.loads('value = ' + stripped)
        except ValueError:
            raise ConfigEditError('invalid TOML value') from None
        return data['value']
    raise ConfigEditError('unsupported value')


def visible(value):
    return ''.join(ch for ch in str(value) if ch.isprintable() or ch == ' ')


def _can_type(kind, text):
    if kind == 'int':
        return _INT_PARTIAL.fullmatch(text) is not None
    if kind == 'number':
        return _NUMBER_PARTIAL.fullmatch(text) is not None
    return True


class Painted(str):
    """Visible text plus the color names the terminal applies."""

    def __new__(cls, text, spans=(), marked=False):
        line = str.__new__(cls, text)
        line.spans = tuple(spans)
        line.marked = bool(marked)
        return line


def paint(text, spans=(), marked=False):
    return Painted(text, spans, marked)


def clip_visible(line, cols):
    text = visible(line)
    if cols >= 0 and len(text) > cols:
        text = text[:cols]
    spans = getattr(line, 'spans', ())
    marked = getattr(line, 'marked', False)
    if not spans and not marked:
        return text
    kept = tuple((start, min(end, len(text)), name) for start, end, name in spans if start < len(text))
    return Painted(text, kept, marked)


def _diff_line(line):
    text = visible(line)
    if text.startswith('+'):
        return paint(text, ((0, len(text), 'add'),))
    if text.startswith('-'):
        return paint(text, ((0, len(text), 'remove'),))
    return text


def _first_selectable(rows, session):
    for index, row in enumerate(rows):
        if _can_select(row, session):
            return index
    return 0


def _nearest_selectable(rows, cursor, session):
    if not rows:
        return 0
    cursor = min(max(0, cursor), len(rows) - 1)
    if _can_select(rows[cursor], session):
        return cursor
    for index in range(cursor + 1, len(rows)):
        if _can_select(rows[index], session):
            return index
    for index in range(cursor - 1, -1, -1):
        if _can_select(rows[index], session):
            return index
    return cursor


def _can_select(row, session):
    if row.action == 'gap':
        return False
    if row.action == 'header':
        return session.scope_changed(_row_scope(row))
    return True


def _row_scope(row):
    key = row.key
    if key == 'h:root':
        return ('root',)
    if key == 'h:checks':
        return ('items', 'checks')
    if key == 'h:rules':
        return ('items', 'rules')
    if key == 'h:groups':
        return ('groups',)
    if key == 'h:schedules':
        return ('schedules',)
    if key in ('h:storage', 'storage:missing'):
        return ('table', 'storage')
    if key == 'h:export':
        return ('table', 'export')
    if key == 'h:docker':
        return ('table', 'docker')
    if key == 'h:cgroup_io':
        return ('table', 'cgroup_io')
    if row.pointer[:1] in (('field',), ('item',), ('table',)):
        return row.pointer
    return ()


def _lookup(doc, pointer):
    if not pointer or pointer[0] != 'field':
        return None
    current = doc
    try:
        for part in pointer[1:-1]:
            current = current[part]
        key = pointer[-1]
        if key not in current:
            return None
        return current[key]
    except (KeyError, IndexError, TypeError):
        return None


def _section_spec(row):
    pointer = row.pointer
    if pointer[:2] == ('item', 'checks'):
        return ('check', pointer[2])
    if pointer[:2] == ('item', 'rules'):
        return ('rule', pointer[2])
    if pointer[:3] == ('item', 'storage', 'stages'):
        return ('stage', pointer[3])
    if pointer == ('table', 'export'):
        return ('export',)
    if pointer == ('table', 'storage'):
        return ('storage',)
    if pointer == ('table', 'docker'):
        return ('docker',)
    if pointer == ('table', 'cgroup_io'):
        return ('cgroup_io',)
    if pointer[0] == 'table' and pointer[1] in ('tracked', 'census'):
        return ('schedule', pointer[1])
    if pointer[0] == 'table':
        return ('group', pointer[1])
    return ('export',)


def _named_section(name):
    if name in ('tracked', 'census'):
        return ('schedule', name)
    if name == 'docker':
        return ('docker',)
    if name == 'cgroup_io':
        return ('cgroup_io',)
    if name == 'storage':
        return ('storage',)
    return ('export',)


def _chrome(rows):
    if rows >= 6:
        return 3
    return 1 if rows > 1 else 0


def _paint(header, items, scroll, hint, rows, cols, guide='', status=''):
    del cols
    if rows <= 0:
        return []
    if rows == 1:
        return [hint]
    footer = _chrome(rows)
    room = rows - footer
    if len(header) >= room:
        shown = header[:room]
    else:
        visible_rows = room - len(header)
        start = min(max(0, scroll), max(0, len(items) - visible_rows))
        shown = header + items[start:start + visible_rows]
        shown.extend('' for _ in range(room - len(shown)))
    if footer == 3:
        shown.append(guide)
        shown.append(status)
    shown.append(hint)
    return shown
