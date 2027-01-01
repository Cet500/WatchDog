from io import StringIO
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX, access_stamp
from watch_dog.config_editor.model import EditorModel
from watch_dog.config_editor.terminal import CursesScreen, run_editor, terminal_main
from watch_dog.terminal_output import WindowsOutput


ROOT = Path(__file__).resolve().parents[2]


def example(name):
    # Editor behaviour tests use a frozen Core fixture. The public example may
    # change for demos without rewriting interaction expectations.
    if name == 'watch-dog.toml':
        path = ROOT / 'tests' / 'fixtures' / 'editor-core.toml'
    else:
        path = ROOT / 'examples' / name
    raw = path.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
    return raw


def leftovers(directory):
    return [path.name for path in Path(directory).iterdir() if PREFIX in path.name]


class ScriptedScreen:
    def __init__(self, events):
        self.events = list(events)
        self.closed = False
        self.drawn = []

    def size(self):
        return 24, 80

    def draw(self, lines, caret=None):
        self.drawn.append(list(lines))

    def get_event(self, mode):
        if not self.events:
            raise RuntimeError('display failed')
        return self.events.pop(0)

    def close(self):
        self.closed = True


class DocumentTests(unittest.TestCase):
    def test_one_interval_change_keeps_comments_and_crlf(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            session.set_value(('field', 'interval_seconds'), 60)
            self.assertEqual(session.save().status, 'saved')
            updated = path.read_bytes()
            self.assertNotIn(b'\n', updated.replace(b'\r\n', b''))
            before, after = raw.splitlines(), updated.splitlines()
            changed = [(left, right) for left, right in zip(before, after) if left != right]
            self.assertEqual(len(before), len(after))
            self.assertEqual(changed, [(b'interval_seconds = 300', b'interval_seconds = 60')])
            self.assertIn(b'Independent core', updated)
            self.assertEqual(leftovers(tmp), [])

    def test_same_value_does_not_rewrite_the_file(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            session.set_value(('field', 'interval_seconds'), 300)
            self.assertFalse(session.changed)
            self.assertEqual(session.save().status, 'unchanged')
            self.assertEqual(path.read_bytes(), raw)

    def test_add_block_for_each_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core = root / 'watch-dog.toml'
            metrics = root / 'watch-dog-metrics.toml'
            processes = root / 'watch-dog-processes.toml'
            core.write_bytes(example('watch-dog.toml'))
            metrics.write_bytes(example('watch-dog-metrics.toml'))
            processes.write_bytes(example('watch-dog-processes.toml'))

            core_session = EditSession.open('core', core)
            index = core_session.add_check('http', 'web')
            self.assertEqual(index, len(core_session.doc['checks']) - 1)
            loaded = core_session.validate()
            self.assertEqual(loaded.checks[-1].id, 'web')
            self.assertEqual(loaded.checks[-1].kind, 'http')

            metrics_session = EditSession.open('metrics', metrics)
            stage = metrics_session.add_stage()
            self.assertGreaterEqual(stage, 0)
            metrics_session.validate()
            self.assertIn(b'separate database', metrics_session.rendered_bytes().lower())

            processes_session = EditSession.open('processes', processes)
            rule = processes_session.add_rule('worker')
            loaded = processes_session.validate()
            self.assertEqual(loaded.rules[rule].id, 'worker')
            if os.name == 'nt':
                self.assertTrue(loaded.rules[rule].executable)
            else:
                self.assertTrue(loaded.rules[rule].systemd_unit)

    def test_duplicate_id_invalid_type_relative_path_and_log_overlap(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            with self.assertRaises(ConfigEditError) as duplicate:
                session.add_check('http', 'disk')
            self.assertIn('duplicate', str(duplicate.exception))
            self.assertFalse(session.changed)

            with self.assertRaises(ConfigEditError):
                session.set_value(('field', 'interval_seconds'), 'soon')
            self.assertFalse(session.changed)
            self.assertEqual(session.doc['interval_seconds'], 300)

            session.set_value(('field', 'journal_path'), 'nested/journal.sqlite3')
            loaded = session.validate()
            self.assertEqual(loaded.journal_path, (path.parent / 'nested' / 'journal.sqlite3').resolve())

            with self.assertRaises(ConfigEditError) as overlap:
                session.set_value(('field', 'log_path'), path.name)
            self.assertIn('log_path', str(overlap.exception))
            self.assertNotIn('log_path', session.doc)

    def test_invalid_document_is_not_saved(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            session.doc['interval_seconds'] = 'bad'
            session.changed = True
            with self.assertRaises(ConfigEditError):
                session.save()
            self.assertEqual(path.read_bytes(), raw)
            self.assertEqual(leftovers(tmp), [])

    def test_password_name_is_checked_without_reading_a_secret(self):
        text = (
            'project_id = "secrets"\n'
            'journal_path = "data/journal.sqlite3"\n'
            '[[checks]]\n'
            'id = "mysql"\n'
            'kind = "mysql"\n'
            'enabled = true\n'
            'host = "127.0.0.1"\n'
            'port = 3306\n'
            'user = "watchdog"\n'
            'database = "app"\n'
            'password_env = "WATCHDOG_MYSQL_PASSWORD"\n'
        )
        secret = 'watchdog-editor-secret'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_text(text, encoding='utf-8')
            previous = os.environ.pop('WATCHDOG_MYSQL_PASSWORD', None)
            try:
                session = EditSession.open('core', path)
                loaded = session.validate()
                self.assertEqual(loaded.checks[0].options['password_env'], 'WATCHDOG_MYSQL_PASSWORD')
                os.environ['WATCHDOG_MYSQL_PASSWORD'] = secret
                session.validate()
                rendered = session.rendered_bytes().decode('utf-8')
                self.assertNotIn(secret, rendered)
                self.assertNotIn(secret, path.read_text(encoding='utf-8'))
            finally:
                if previous is None:
                    os.environ.pop('WATCHDOG_MYSQL_PASSWORD', None)
                else:
                    os.environ['WATCHDOG_MYSQL_PASSWORD'] = previous

    def test_exit_refusal_external_change_and_replace_error_keep_bytes(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            model = EditorModel(session)
            model.handle('quit')
            self.assertTrue(model.done)
            self.assertEqual(path.read_bytes(), raw)

            session.set_value(('field', 'timeout_seconds'), 9)
            model = EditorModel(session)
            self._select(model, 'timeout_seconds')
            model.handle('save')
            self.assertEqual(model.mode, 'preview')
            model.handle('no')
            self.assertEqual(model.mode, 'list')
            self.assertEqual(path.read_bytes(), raw)

            external = raw.replace(b'interval_seconds = 300', b'interval_seconds = 120')
            path.write_bytes(external)
            self.assertEqual(session.save().status, 'conflict')
            self.assertEqual(path.read_bytes(), external)
            self.assertTrue(session.changed)
            session.reload()
            self.assertFalse(session.changed)
            self.assertEqual(session.doc['interval_seconds'], 120)

            session.set_value(('field', 'timeout_seconds'), 8)
            with patch('watch_dog.config_editor.io._swap', side_effect=OSError('denied')):
                with self.assertRaises(ConfigEditError):
                    session.save()
            self.assertEqual(path.read_bytes(), external)
            self.assertEqual(leftovers(tmp), [])

    def test_successful_save_preserves_access_for_a_spaced_unicode_path(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'папка конфигурации'
            folder.mkdir()
            path = folder / 'мой конфиг.toml'
            path.write_bytes(raw)
            try:
                os.chmod(path, 0o640)
            except OSError:
                pass
            before = access_stamp(path)
            session = EditSession.open('core', path)
            self.assertEqual(session.path, path.resolve())
            session.set_value(('field', 'timeout_seconds'), 7)
            self.assertEqual(session.save().status, 'saved')
            self.assertIn('timeout_seconds = 7'.encode(), path.read_bytes())
            self.assertEqual(access_stamp(path), before)
            self.assertTrue(os.access(path, os.R_OK | os.W_OK))
            self.assertEqual(leftovers(folder), [])

    def test_symlink_is_resolved_once_and_written_to_the_target(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'real.toml'
            target.write_bytes(raw)
            link = root / 'link.toml'
            try:
                link.symlink_to(target)
            except OSError:
                real_resolve = Path.resolve

                def resolve_link(path, strict=False):
                    if path == link:
                        return target
                    return real_resolve(path, strict=strict)

                with patch('watch_dog.config_editor.document.Path.resolve', resolve_link):
                    session = EditSession.open('core', link)
                    self.assertEqual(session.path, target.resolve())
                    session.set_value(('field', 'timeout_seconds'), 11)
                    session.save()
                self.assertIn(b'timeout_seconds = 11', target.read_bytes())
                self.assertFalse(link.exists())
                return
            session = EditSession.open('core', link)
            self.assertEqual(session.path, target.resolve())
            session.set_value(('field', 'timeout_seconds'), 11)
            session.save()
            self.assertIn(b'timeout_seconds = 11', target.read_bytes())
            self.assertTrue(link.is_symlink())

    def _select(self, model, label):
        for _ in range(len(model.frame.rows) + 1):
            row = model.frame.rows[model.frame.cursor]
            if label in row.label:
                return row
            model.handle('down')
        self.fail(label)


class InteractionTests(unittest.TestCase):
    def test_cancel_new_id_returns_to_add_and_allows_retry(self):
        for module, name, label in (('core', 'watch-dog.toml', 'Check ping'),
                                    ('processes', 'watch-dog-processes.toml', 'New rule')):
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / name
                raw = example(name)
                path.write_bytes(raw)
                model = EditorModel(EditSession.open(module, path))
                model.handle('add')
                self._select(model, label)
                model.handle('enter')
                model.handle(('text', 'cancelled'))
                model.handle('back')
                self.assertEqual(model.mode, 'add')
                for cols in (80, 20):
                    self.assertIn('Esc back', str(model.lines(24, cols)[-1]))
                model.handle('enter')
                self.assertEqual(model.mode, 'add_text')
                self.assertEqual(model.draft, '')
                model.handle(('text', 'retry'))
                model.handle('enter')
                self.assertEqual(model.mode, 'list')
                self.assertTrue(model.session.changed)
                model.handle('quit')
                model.handle('quit')
                self.assertTrue(model.done)
                self.assertEqual(path.read_bytes(), raw)

    def test_list_editor_keeps_caret_and_error_visible_across_resize(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            args = ', '.join(f'"arg{i:02d}"' for i in range(30))
            raw = ('project_id="demo"\njournal_path="journal.db"\n[[checks]]\n'
                   f'id="job"\nkind="command"\nargv=[{args}]\n')
            path.write_text(raw, encoding='utf-8')
            model = EditorModel(EditSession.open('core', path))
            self._select(model, '[command]  job')
            model.handle('enter')
            self.assertIn('Esc', model.lines(10, 20)[-1])
            self._select(model, 'argv')
            model.handle('enter')
            for size, index in (((24, 80), 29), ((10, 40), 28), ((6, 20), 27)):
                lines = model.lines(*size)
                self.assertIn(f'arg{index:02d}', lines[model.caret_at[0]])
                model.handle('up')
            for _ in range(26):
                model.handle('up')
            model.handle('home')
            for _ in 'arg00':
                model.handle('delete')
            model.handle('enter')
            self.assertTrue(model.error)
            for _ in range(29):
                model.handle('down')
            lines = model.lines(10, 80)
            self.assertIn('arg29', lines[model.caret_at[0]])
            self.assertIn(model.error, '\n'.join(lines))
            model.handle('back')
            self.assertFalse(model.session.changed)
            self.assertEqual(path.read_text(encoding='utf-8'), raw)

    def test_input_window_handles_zero_width_and_combining_marks(self):
        from watch_dog.terminal_output import input_window
        self.assertEqual(input_window('data', 4, 0, 0), ('', 0, 0))
        self.assertEqual(input_window('e\u0301', 2, 1, 0), ('e\u0301', 1, 0))

    def test_exact_width_keeps_first_character_and_last_column_for_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(example(path.name))
            model = EditorModel(EditSession.open('core', path))
            model.handle('enter')
            for text in ('ф' * 19, 'a' * 17 + '界'):
                with self.subTest(text=text):
                    model._start_draft(text + 'x')
                    model.lines(8, 20)
                    model.handle('backspace')
                    lines = model.lines(8, 20)
                    y, x = model.caret_at
                    self.assertEqual(lines[y], text)
                    self.assertEqual(x, 19)
                    model.handle('left')
                    self.assertEqual(model.lines(8, 20)[y], text)

    def test_small_editor_can_quit_only_from_a_clean_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            raw = example(path.name)
            path.write_bytes(raw)
            model = EditorModel(EditSession.open('core', path))
            self.assertIn('q', model.lines(10, 22)[-1])
            self.assertIn('q quit', model.lines(5, 16))
            model.handle('quit')
            self.assertTrue(model.done)
            model = EditorModel(EditSession.open('core', path))
            model.session.set_value(('field', 'interval_seconds'), 60)
            self.assertNotIn('q quit', model.lines(5, 16))
            model.handle('quit')
            self.assertFalse(model.done)
            self.assertTrue(model.session.changed)
            self.assertEqual(path.read_bytes(), raw)

    def test_transitions_cancel_and_narrow_window(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            model = EditorModel(session)
            self._select(model, 'interval_seconds')
            model.handle('enter')
            self.assertEqual(model.mode, 'edit')
            model.draft = '45'
            model.handle('back')
            self.assertEqual(model.mode, 'list')
            self.assertEqual(session.doc['interval_seconds'], 300)

            self._select(model, 'interval_seconds')
            model.handle('enter')
            model.draft = 'soon'
            model.handle('enter')
            self.assertEqual(model.mode, 'edit')
            self.assertIn('number', model.error)
            self.assertEqual(model.draft, 'soon')

            model.handle('back')
            model.handle('add')
            self.assertEqual(model.mode, 'add')
            self._select(model, 'Check http')
            model.handle('enter')
            self.assertEqual(model.mode, 'add_text')
            model.draft = 'disk'
            model.handle('enter')
            self.assertEqual(model.mode, 'add_text')
            self.assertIn('duplicate', model.error)
            model.draft = 'web'
            model.handle('enter')
            self.assertEqual(model.mode, 'list')
            self.assertTrue(any('web' in row.label for row in model.frame.rows))

            model.handle('save')
            self.assertEqual(model.mode, 'preview')
            self.assertTrue(any(line.startswith('+') or line.startswith('-') for line in model.lines(24, 80)))
            model.handle('no')
            cursor = model.frame.cursor
            self.assertIn('too small', model.lines(4, 10)[0].lower())
            model.handle('down')
            self.assertEqual(model.frame.cursor, cursor)
            widened = '\n'.join(model.lines(24, 80))
            self.assertIn('web', widened)
            self.assertNotIn('\x1b', widened)

            model.handle('back')
            session.doc['project_id'] = 'bad\x1b[2Jid'
            shown = '\n'.join(model.lines(24, 80))
            self.assertNotIn('\x1b', shown)
            self.assertIn('bad', shown)

            model.handle('quit')
            self.assertEqual(model.mode, 'discard')
            model.handle('back')
            self.assertEqual(model.mode, 'list')
            model.handle('quit')
            model.handle('quit')
            self.assertTrue(model.done)
            self.assertEqual(path.read_bytes(), raw)

    def test_metrics_and_process_add_lists_offer_existing_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            metrics_path = Path(tmp) / 'metrics.toml'
            process_path = Path(tmp) / 'processes.toml'
            metrics_path.write_bytes(example('watch-dog-metrics.toml'))
            process_path.write_bytes(example('watch-dog-processes.toml'))
            metrics = EditorModel(EditSession.open('metrics', metrics_path))
            shown = metrics.lines(40, 80)
            cpu = next(line for line in shown if str(line).strip().startswith('cpu'))
            self.assertEqual([name for _, _, name in cpu.spans], ['key', 'value'])
            stage = next(line for line in shown if 'stage 1' in str(line))
            self.assertEqual([name for _, _, name in stage.spans], ['key', 'value', 'white', 'value'])
            slash = next(span for span in stage.spans if span[2] == 'white')
            self.assertEqual(str(stage)[slash[0]:slash[1]], ' / ')
            metrics.handle('add')
            labels = [row.label for row in metrics.frame.rows]
            self.assertIn('Storage stage', labels)
            self.assertIn('Open cpu', labels)
            self.assertNotIn('Add cpu', labels)
            processes = EditorModel(EditSession.open('processes', process_path))
            processes.handle('add')
            labels = [row.label for row in processes.frame.rows]
            self.assertIn('New rule', labels)
            self.assertIn('Open docker', labels)

    def test_process_editor_saves_census_mode_and_rejects_an_unknown_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog-processes.toml'
            path.write_bytes(example('watch-dog-processes.toml'))
            session = EditSession.open('processes', path)
            session.set_value(('field', 'census', 'mode'), 'scanner')
            loaded = session.validate()
            self.assertEqual(loaded.census.mode, 'scanner')
            self.assertIn('mode = "scanner"', session.rendered_bytes().decode('utf-8'))
            with self.assertRaises(ConfigEditError) as bad:
                session.set_value(('field', 'census', 'mode'), 'sideways')
            self.assertIn('census.mode', str(bad.exception))
            self.assertIn('scanner', str(bad.exception))
            self.assertIn('subscriber', str(bad.exception))
            self.assertIn('mixed', str(bad.exception))
            self.assertEqual(session.validate().census.mode, 'scanner')

    def test_census_mode_is_chosen_and_the_hint_explains_each_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog-processes.toml'
            path.write_bytes(example('watch-dog-processes.toml'))
            model = EditorModel(EditSession.open('processes', path))
            self._select(model, 'census')
            model.handle('enter')
            self._select(model, 'mode')
            listed = '\n'.join(model.lines(24, 80))
            self.assertIn('timer walk', listed)
            self.assertIn('kernel events', listed)
            self.assertIn('only differences', listed)
            model.handle('enter')
            self.assertEqual(model.mode, 'choice')
            model.handle(('text', 'sideways'))
            shown = '\n'.join(model.lines(24, 80))
            self.assertIn('> scanner', shown)
            self.assertIn('subscriber', shown)
            self.assertIn('mixed', shown)
            self.assertIn('Full walk on each interval', shown)
            self.assertNotIn('sideways', model.session.rendered_bytes().decode('utf-8'))
            model.handle('down')
            moved = '\n'.join(model.lines(24, 80))
            self.assertIn('> subscriber', moved)
            self.assertNotIn('> scanner', moved)
            self.assertIn('Full walk at start, after a loss', moved)
            model.handle('lang')
            russian = '\n'.join(model.lines(24, 80))
            self.assertIn('Полный обход при старте, после потери и по запросу', russian)
            model.handle('enter')
            self.assertIn('now subscriber', '\n'.join(model.lines(24, 80)))
            self.assertIn('mode = "subscriber"', model.session.rendered_bytes().decode('utf-8'))

    def test_delete_shows_the_object_before_confirmation(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            model = EditorModel(EditSession.open('core', path))
            self._select(model, '[disk]  disk')
            model.handle('delete')
            self.assertEqual(model.mode, 'delete')
            shown = '\n'.join(model.lines(24, 80))
            self.assertIn('disk', shown)
            self.assertIn('y delete', shown)
            model.handle('no')
            self.assertEqual(model.mode, 'list')
            self.assertFalse(model.session.changed)

    def test_sections_colors_switch_and_text_cursor(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            model = EditorModel(EditSession.open('core', path))
            shown = model.lines(40, 80)
            text = '\n'.join(shown)
            self.assertEqual(shown[1], '')
            self.assertIn('\n\nGeneral\n', text)
            self.assertNotIn('\nGeneral\n\n', text)
            self.assertIn('\n\nChecks\n', text)
            self.assertNotIn('\nChecks\n\n', text)
            self.assertNotIn('\x1b', text)
            marked = [line for line in shown if getattr(line, 'marked', False)]
            self.assertEqual(len(marked), 1)
            self.assertIn('project_id', marked[0])
            checks = next(line for line in shown if str(line).strip() == 'Checks')
            self.assertEqual(checks.spans[0][2], 'header')
            disk = next(line for line in shown if '[disk]' in str(line))
            self.assertEqual(str(disk).strip(), '[disk]  disk')
            self.assertEqual([name for _, _, name in disk.spans], ['key', 'white'])
            quiet = next(line for line in shown if '[mysql]' in str(line))
            self.assertEqual(str(quiet).strip(), '[mysql]  mysql  off')
            self.assertEqual([name for _, _, name in quiet.spans], ['key', 'missing', 'missing'])

            self._select(model, '[disk]  disk')
            model.handle('enter')
            self._select(model, 'enabled')
            enabled = next(line for line in model.lines(24, 80) if 'enabled' in str(line))
            self.assertIn('add', [name for _, _, name in enabled.spans])
            model.handle('back')
            self._select(model, '[mysql]  mysql')
            model.handle('enter')
            self._select(model, 'enabled')
            flag = next(line for line in model.lines(24, 80) if 'enabled' in str(line))
            self.assertIn('remove', [name for _, _, name in flag.spans])
            self._select(model, 'password_env')
            secret = next(line for line in model.lines(24, 80) if 'password_env' in str(line))
            self.assertIn('env', [name for _, _, name in secret.spans])
            self.assertIn('environment variable', '\n'.join(model.lines(24, 80)))

            model.handle('back')
            model.frame.cursor = 0
            self._select(model, 'project_id')
            listed = model.lines(24, 80)
            place = next(index for index, line in enumerate(listed) if 'project_id' in str(line))
            model.notice = 'no changes'
            again = model.lines(24, 80)
            self.assertEqual(next(index for index, line in enumerate(again) if 'project_id' in str(line)), place)
            self.assertEqual(str(again[-2]), 'no changes')
            self.assertIn('Name stored with the observations.', again[-3])
            model.handle('lang')
            russian = model.lines(24, 80)
            self.assertIn('сохраняется вместе с наблюдениями', russian[-3])
            self.assertIn('project_id', '\n'.join(russian))
            self.assertIn('L ru', russian[-1])
            model.handle('lang')
            self.assertIn('Name stored with the observations.', model.lines(24, 80)[-3])

            self._select(model, '[disk]  disk')
            model.handle('enter')
            self._select(model, 'enabled')
            model.handle('enter')
            self.assertEqual(model.mode, 'toggle')
            before = '\n'.join(model.lines(24, 80))
            self.assertIn('now ', before)
            self.assertIn('no', before)
            self.assertIn('yes', before)
            model.handle('right')
            after = '\n'.join(model.lines(24, 80))
            self.assertNotEqual(before, after)
            self.assertIn('> no', before + '\n' + after)
            self.assertIn('> yes', before + '\n' + after)
            choice = next(
                line for line in model.lines(24, 80)
                if {'no', 'yes'} <= set(str(line).split())
            )
            self.assertEqual([name for _, _, name in choice.spans], ['remove', 'add'])
            model.handle('right')
            chosen = 'yes' if model.toggle_value else 'no'
            model.handle('enter')
            self.assertIn(f'now {chosen}', '\n'.join(model.lines(24, 80)))
            self.assertTrue(model.session.changed)

            model.handle('back')
            self._select(model, 'timeout_seconds')
            model.handle('enter')
            self.assertEqual(model.mode, 'edit')
            shown = model.lines(24, 80)
            self.assertEqual(model.caret, len(model.draft))
            self.assertEqual(shown[model.caret_at[0]], model.draft)
            original = model.draft
            model.handle('left')
            model.handle(('text', '9'))
            self.assertEqual(model.draft, original[:-1] + '9' + original[-1:])

    def test_changed_values_show_the_old_text_and_undo(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            model = EditorModel(session)
            self._select(model, 'interval_seconds')
            model.handle('enter')
            model.draft = '45'
            model.handle('enter')
            shown = model.lines(40, 80)
            field = next(line for line in shown if 'interval_seconds' in str(line))
            self.assertEqual(str(field), '> interval_seconds  45  300')
            changed = [span for span in field.spans if span[2] == 'changed']
            self.assertEqual([(start, stop) for start, stop, _ in changed], [(2, 2 + len('interval_seconds'))])
            self.assertEqual(str(field)[changed[0][0]:changed[0][1]], 'interval_seconds')
            self.assertIn('value', [name for _, _, name in field.spans])
            self.assertIn('missing', [name for _, _, name in field.spans])
            general = next(line for line in shown if str(line).endswith('General'))
            checks = next(line for line in shown if str(line).endswith('Checks'))
            self.assertEqual(general.spans[0][2], 'changed')
            self.assertEqual(checks.spans[0][2], 'header')

            model.handle('undo')
            self.assertEqual(session.doc['interval_seconds'], 300)
            self.assertFalse(session.changed)
            self.assertNotIn('    300', '\n'.join(model.lines(40, 80)))
            self.assertIn(b'Independent core', session.rendered_bytes())

            model.frame.cursor = 0
            self._select(model, 'project_id')
            model.handle('undo')
            self.assertEqual(session.doc['project_id'], 'example')

            self._select(model, 'interval_seconds')
            model.handle('enter')
            model.draft = '45'
            model.handle('enter')
            session.add_check('http', 'web')
            model.lines(40, 80)
            while model.frame.rows[model.frame.cursor].key != 'h:checks':
                model.handle('down')
            model.handle('undo')
            self.assertEqual(session.doc['interval_seconds'], 45)
            self.assertNotIn('web', [item['id'] for item in session.doc['checks']])
            self.assertTrue(session.changed)

            model.frame.cursor = 0
            self._select(model, 'interval_seconds')
            model.handle('undo')
            self.assertFalse(session.changed)

            self._select(model, 'interval_seconds')
            model.handle('enter')
            model.handle('undo')
            model.handle(('text', 'u'))
            self.assertEqual(model.mode, 'edit')
            self.assertNotIn('u', model.draft)

    def test_existing_check_kind_cannot_be_changed(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            model = EditorModel(session)
            self._select(model, '[disk]  disk')
            model.handle('enter')
            self._select(model, 'kind')
            self.assertIn('cannot be changed', '\n'.join(model.lines(24, 80)))
            model.handle('enter')
            self.assertEqual(model.mode, 'list')
            self.assertEqual(session.doc['checks'][0]['kind'], 'disk')
            with self.assertRaises(ConfigEditError):
                session.set_value(('field', 'checks', 0, 'kind'), 'http')
            self.assertEqual(session.doc['checks'][0]['kind'], 'disk')

    def test_scalar_list_is_one_item_per_line(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            model = EditorModel(EditSession.open('core', path))
            self._select(model, '[datasaver]')
            model.handle('enter')
            self._select(model, 'destinations')
            shown = model.lines(40, 100)
            name = next(line for line in shown if str(line).endswith('destinations'))
            bullet = shown[shown.index(name) + 1]
            self.assertEqual(str(bullet), '  - offsite')
            self.assertEqual([span[2] for span in bullet.spans], ['white', 'value'])
            self.assertNotIn('"', str(name) + str(bullet))
            self.assertNotIn('[', str(name) + str(bullet))
            model.handle('enter')
            self.assertEqual(model.edit_kind, 'list')
            edited = '\n'.join(model.lines(24, 80))
            self.assertIn('\n- offsite\n', edited)
            self.assertNotIn('["offsite"]', edited)
            model.handle('down')
            model.handle(('text', 'x'))
            model.handle('enter')
            saved = model.session.doc['checks']
            item = next(check for check in saved if check['id'] == 'datasaver')
            self.assertEqual([str(entry) for entry in item['destinations']], ['offsite', 'x'])

    def test_numbers_reject_letters_and_the_caret_stays_with_the_text(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            model = EditorModel(EditSession.open('core', path))
            model.mode = 'edit'
            model.edit_kind = 'number'
            model.caret = 0
            for ch in '5a2sw3':
                model.handle(('text', ch))
            self.assertEqual(model.draft, '523')
            self.assertEqual(model.caret, 3)
            for ch in '.x4.':
                model.handle(('text', ch))
            self.assertEqual(model.draft, '523.4')
            model.handle('backspace')
            self.assertEqual(model.draft, '523.')
            self.assertNotIn(' ', model.draft)

            model.edit_kind = 'int'
            model.draft = ''
            model.caret = 0
            for ch in '-8b.9':
                model.handle(('text', ch))
            self.assertEqual(model.draft, '-89')

            model.edit_kind = 'number'
            model.draft = 'abcdefghijklmnopqrstuvwxyz0123456789'
            model.caret = len(model.draft)
            shown = model.lines(8, 20)
            line = shown[shown.index('value') + 1]
            self.assertTrue(line.endswith('9'))
            self.assertEqual(model.caret_at[1], len(line))
            self.assertNotEqual(line[0], 'a')
            model.handle('left')
            shown = model.lines(8, 20)
            self.assertEqual(shown[shown.index('value') + 1], line)
            self.assertEqual(model.caret_at[1], len(line) - 1)

            model.caret = 20
            shown = model.lines(8, 20)
            line = shown[shown.index('value') + 1]
            self.assertEqual(line[model.caret_at[1]], model.draft[model.caret])

            model.draft, model.caret = 'short field', 7
            shown = model.lines(8, 20)
            self.assertEqual(shown[model.caret_at[0]], 'short field')
            self.assertEqual(model.caret_at[1], 7)

    def test_numeric_field_shows_the_insertion_point_after_each_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_text('project_id = "demo"\ntimeout_seconds = 5\n', encoding='utf-8')
            model = EditorModel(EditSession.open('core', path))
            self._select(model, 'timeout_seconds')
            model.handle('enter')
            for key, text, column in (
                (None, '5', 1),
                ('left', '5', 0),
                (('text', '2'), '25', 1),
                ('right', '25', 2),
                ('backspace', '2', 1),
                (('text', '7'), '27', 2),
                ('home', '27', 0),
                ('delete', '7', 0),
                ('end', '7', 1),
                ('left', '7', 0),
                ('delete', '', 0),
            ):
                with self.subTest(key=key):
                    model.handle(key)
                    self.assertEqual(model.draft, text)
                    lines = model.lines(24, 80)
                    row = lines.index('timeout_seconds') + 1
                    self.assertEqual(lines[row], text)
                    self.assertEqual(model.caret_at, (row, column))
            model.handle(('text', '2'))
            model.handle('enter')
            self.assertEqual(model.session.doc['timeout_seconds'], 2)
            model.lines(24, 80)
            self.assertIsNone(model.caret_at)

    def test_screen_paints_the_selection_and_shows_the_cursor(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            model = EditorModel(EditSession.open('core', path))
            lines = model.lines(24, 80)
            window = _FakeWindow()
            screen = CursesScreen(window, _FakeCurses())
            screen.draw(lines)
            marked = next(line for line in lines if getattr(line, 'marked', False))
            painted = [call for call in window.calls if call[0] == next(
                index for index, line in enumerate(lines) if getattr(line, 'marked', False))]
            self.assertEqual(''.join(call[1] for call in painted), str(marked).ljust(79))
            self.assertTrue(painted)
            self.assertTrue(all(call[2] in {screen.bar, *screen.bar_colors.values()} for call in painted))
            self.assertIn(screen.bar, [call[2] for call in painted])
            self.assertIn((-1, 235), screen.curses.pairs.values())
            self.assertTrue(screen.colors['header'] & screen.curses.A_BOLD)
            self.assertFalse(screen.colors['key'] & screen.curses.A_BOLD)
            limited = _FakeCurses()
            limited.COLORS = 16
            CursesScreen(window, limited)
            self.assertIn(8, [background for _foreground, background in limited.pairs.values()])
            self.assertEqual(screen.curses.cursor, 0)
            screen.close()
            self.assertEqual(screen.curses.cursor, 1)

            def unavailable_visibility(_visibility):
                raise screen.curses.error('cursor visibility unavailable')

            screen.curses.curs_set = unavailable_visibility
            screen = CursesScreen(window, screen.curses)
            window.calls.clear()
            with patch.object(window, 'noutrefresh', side_effect=lambda: self.assertEqual(window.moved, (1, 1))):
                screen.draw(['timeout_seconds', '25'], (1, 1))
            self.assertIn((1, '25', 0), window.calls)

            plain = CursesScreen(window, _FakeCurses(colors=False))
            window.calls.clear()
            plain.draw(lines)
            reverse = [call for call in window.calls if call[2] == plain.curses.A_REVERSE]
            self.assertTrue(reverse)

    def test_windows_frame_places_the_real_cursor_after_painting(self):
        stream = StringIO()
        output = WindowsOutput(stream, lambda: None, {})
        output.draw(['timeout_seconds', '25'], (1, 1), 3, 40)
        frame = stream.getvalue()
        self.assertIn('\x1b[2;1H\x1b[0m\x1b[K25', frame)
        self.assertTrue(frame.endswith('\x1b[2;2H\x1b[?25h'))
        self.assertNotIn('|', frame)

        output.draw(['timeout_seconds', '5'], (1, 0), 3, 40)
        after_delete = stream.getvalue()[len(frame):]
        self.assertIn('\x1b[2;1H\x1b[0m\x1b[K5', after_delete)
        self.assertTrue(after_delete.endswith('\x1b[2;1H\x1b[?25h'))

        output.draw(['core'], None, 3, 40)
        menu = stream.getvalue()[len(frame) + len(after_delete):]
        self.assertTrue(menu.startswith('\x1b[?25l'))
        self.assertNotIn('\x1b[?25h', menu)

    def test_text_navigation_and_delete_keys_reach_the_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(example('watch-dog.toml'))
            model = EditorModel(EditSession.open('core', path))
            model.mode = 'edit'
            model.edit_kind = 'str'
            model.draft = 'abcd'
            model.caret = 2
            curses = _FakeCurses()
            screen = CursesScreen(_FakeWindow(), curses)
            for keys in (
                ('KEY_HOME', 'KEY_DC', 'KEY_END'),
                ('KEY_A1', 'PADSTOP', 'KEY_C1'),
            ):
                with self.subTest(keys=keys):
                    model._start_draft('abcd')
                    for name, state in zip((*keys, 'KEY_BACKSPACE'), (
                        ('abcd', 0), ('bcd', 0), ('bcd', 3), ('bc', 2),
                    )):
                        model.handle(screen._event(getattr(curses, name), model.mode))
                        self.assertEqual((model.draft, model.caret), state)
            for keys, expected in (('[H', 'home'), ('OF', 'end'), ('[3~', 'delete')):
                with self.subTest(keys=keys), patch.object(screen, '_soon', side_effect=list(keys)):
                    self.assertEqual(screen._event('\x1b', model.mode), expected)

    def test_rule_id_hint_explains_why_processes_rejects_cyrillic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'processes.toml'
            path.write_text('project_id = "demo"\n', encoding='utf-8')
            model = EditorModel(EditSession.open('processes', path))
            for language in ('en', 'ru'):
                if language == 'ru':
                    model.handle('lang')
                model.handle('add')
                model.handle('enter')
                model.handle(('text', 'проверка'))
                model.handle('enter')
                self.assertEqual(model.mode, 'add_text')
                hint = model.lines(20, 80)[-3]
                for part in ('a-z', '0-9', '63', 'docker-engine'):
                    self.assertIn(part, hint)
                model.handle('back')
                model.handle('back')

    def test_short_editor_keeps_selection_visible_when_switching_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(example('watch-dog.toml'))
            model = EditorModel(EditSession.open('core', path))
            self._select(model, '[disk]  disk')
            model.handle('enter')
            self._select(model, 'enabled')
            model.handle('enter')
            for key in ('left', 'right'):
                model.handle(key)
                lines = model.lines(6, 20)
                self.assertIn('> yes' if model.toggle_value else '> no', '\n'.join(lines))
                self.assertIn('now ', '\n'.join(lines))
            model.handle('back')
            self._select(model, 'interval_seconds')
            model.handle('enter')
            self.assertEqual(model.mode, 'choice')
            for key in ['down'] * 8 + ['up'] * 8:
                model.handle(key)
                selected = f'> {model._choices()[model.choice_index]}'
                for rows in (6, 7, 9, 12, 14, 24):
                    with self.subTest(key=key, selected=selected, rows=rows):
                        lines = model.lines(rows, 20)
                        self.assertIn(selected, lines)
                        self.assertIn('Esc', lines[-1])

    def test_short_editor_shows_delete_target_and_scrollable_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(example('watch-dog.toml'))
            model = EditorModel(EditSession.open('core', path))
            self._select(model, '[disk]  disk')
            model.handle('delete')
            self.assertIn('disk', '\n'.join(model.lines(6, 20)))
            model.handle('no')
            model.session.set_value(('field', 'project_id'), 'edited')
            model.handle('save')
            shown = []
            for _ in model.session.diff_lines():
                lines = model.lines(6, 20)
                self.assertIn('y write', lines[-1])
                shown.extend(lines)
                model.handle('down')
            self.assertTrue(any(line.startswith('+project_id') for line in shown))
            model.handle('no')
            model.handle('quit')
            self.assertIn('discard', model.lines(6, 20)[-1])
            self.assertIn('q quit and discard', model.lines(24, 80)[-1])
            self.assertEqual(path.read_bytes(), example('watch-dog.toml'))

    def test_short_terminal_keeps_the_input_and_caret_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(example('watch-dog.toml'))
            session = EditSession.open('core', path)
            session.set_value(('field', 'project_id'), 'changed')
            model = EditorModel(session)
            model.mode = 'edit'
            model.notice = 'saved'
            model.error = 'invalid value'
            model.draft = 'abc'
            model.caret = 1
            shown = model.lines(6, 40)
            self.assertEqual(shown[model.caret_at[0]], 'abc')
            self.assertEqual(model.caret_at[1], 1)
            self.assertIn('invalid value', shown)

    def test_terminal_closes_after_quit_and_after_an_error(self):
        raw = example('watch-dog.toml')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(raw)
            session = EditSession.open('core', path)
            screen = ScriptedScreen(['quit'])
            self.assertEqual(run_editor(session, screen), 0)
            self.assertTrue(screen.closed)
            self.assertEqual(path.read_bytes(), raw)

            broken = ScriptedScreen([])
            with self.assertRaises(RuntimeError):
                run_editor(EditSession.open('core', path), broken)
            self.assertTrue(broken.closed)
            self.assertEqual(path.read_bytes(), raw)

        closed = []
        previous = signal.getsignal(signal.SIGTERM)

        class Fake:
            def wrapper(self, func):
                try:
                    func(None)
                finally:
                    closed.append('closed')

        def body(_window):
            raise RuntimeError('display failed')

        try:
            with patch('watch_dog.config_editor.terminal.load_curses', return_value=Fake()):
                with self.assertRaises(RuntimeError):
                    terminal_main(body)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(closed, ['closed'])
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def _select(self, model, label):
        for _ in range(len(model.frame.rows) + 1):
            row = model.frame.rows[model.frame.cursor]
            if label in row.label:
                return row
            model.handle('down')
        self.fail(label)


class _FakeWindow:
    def __init__(self):
        self.calls = []
        self.moved = None

    def keypad(self, _enabled):
        return None

    def leaveok(self, _enabled):
        return None

    def getmaxyx(self):
        return 24, 80

    def erase(self):
        return None

    def addnstr(self, y, x, text, _length, attr=0):
        self.calls.append((y, text, attr))

    def noutrefresh(self):
        return None

    def move(self, y, x):
        self.moved = (y, x)

    def clrtoeol(self):
        return None


class _FakeCurses:
    error = Exception
    A_REVERSE = 1 << 10
    A_BOLD = 1 << 11
    A_DIM = 1 << 12
    COLOR_BLACK = 0
    COLOR_RED = 1
    COLOR_GREEN = 2
    COLOR_YELLOW = 3
    COLOR_CYAN = 6
    COLOR_WHITE = 7
    COLOR_MAGENTA = 5
    KEY_UP = 259
    KEY_DOWN = 258
    KEY_LEFT = 260
    KEY_RIGHT = 261
    KEY_HOME = 262
    KEY_BACKSPACE = 263
    KEY_DC = 330
    KEY_END = 358
    KEY_A1 = 449
    KEY_C1 = 455
    PADSTOP = 462

    def __init__(self, colors=True):
        self._colors = colors
        self.cursor = 1
        self.COLORS = 256
        self.pairs = {}

    def has_colors(self):
        return self._colors

    def start_color(self):
        return None

    def use_default_colors(self):
        return None

    def init_pair(self, index, foreground, background):
        self.pairs[index] = (foreground, background)

    def color_pair(self, index):
        return index << 8

    def curs_set(self, visibility):
        previous = self.cursor
        self.cursor = visibility
        return previous

    def doupdate(self):
        return None


class CoreScheduleEditorTests(unittest.TestCase):
    def _select(self, model, label):
        for _ in range(len(model.frame.rows) + 1):
            row = model.frame.rows[model.frame.cursor]
            if label in row.label:
                return row
            model.handle('down')
        self.fail(label)

    def test_interval_inheritance_and_http_body_modes(self):
        text = (
            'project_id = "edit"\njournal_path = "journal.sqlite3"\n'
            'interval_seconds = 60\ngap_seconds = 120\n\n'
            '[[checks]]\nid = "web"\nkind = "http"\nurl = "http://127.0.0.1/"\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_text(text, encoding='utf-8')
            model = EditorModel(EditSession.open('core', path))
            model.handle('add')
            self.assertIn('Check ping', [row.label for row in model.frame.rows])
            model.handle('back')
            self._select(model, '[http]  web')
            model.handle('enter')
            inherit = self._select(model, 'interval_seconds')
            self.assertIn('inherits 60', inherit.label)
            model.handle('enter')
            shown = '\n'.join(model.lines(24, 80))
            self.assertIn('now inherits 60', shown)
            self.assertIn('3600', shown)
            model.handle('down')
            self.assertIn('Own interval of 10s', '\n'.join(model.lines(24, 80)))
            model.handle('enter')
            self.assertIn('interval_seconds = 10', model.session.rendered_bytes().decode('utf-8'))
            self.assertTrue(model.session.validate().aligned_schedule)
            model.handle('back')
            self._select(model, 'interval_seconds')
            model.handle('delete')
            model.handle('yes')
            self.assertNotIn('interval_seconds = 10', model.session.rendered_bytes().decode('utf-8'))
            self.assertFalse(model.session.validate().checks[0].interval_explicit)
            self._select(model, '[http]  web')
            model.handle('enter')
            self.assertIn('inherits 60', self._select(model, 'interval_seconds').label)
            body = self._select(model, 'max_body_bytes')
            self.assertIn('default 65536', body.label)
            strict = self._select(model, 'strict_body_limit')
            self.assertTrue(strict.label.endswith(' no'), strict.label)
            self.assertEqual(strict.value_kind, 'bool')
            model.handle('enter')
            self.assertEqual(model.mode, 'toggle')
            model.handle('enter')
            self.assertIn('strict_body_limit = true', model.session.rendered_bytes().decode('utf-8'))
            model.handle('back')
            self._select(model, 'strict_body_limit')
            model.handle('delete')
            model.handle('yes')
            self.assertNotIn('strict_body_limit', model.session.rendered_bytes().decode('utf-8'))
            self._select(model, '[http]  web')
            model.handle('enter')
            self._select(model, 'max_body_bytes')
            model.handle('enter')
            model.handle('down')
            model.handle('lang')
            hint = '\n'.join(model.lines(24, 80))
            self.assertIn('Дедлайн ограничен', hint)
            self.assertIn('трафик', hint)
            model.handle('enter')
            self.assertIn('max_body_bytes = "auto"', model.session.rendered_bytes().decode('utf-8'))
            model.handle('enter')
            for _ in range(3):
                if 'number' in '\n'.join(model.lines(24, 80)) and model.choice_index == 2:
                    break
                model.handle('down')
            self.assertEqual(model._choices()[model.choice_index], 'number')
            model.handle('enter')
            self.assertEqual(model.mode, 'edit')
            model.handle(('text', '128'))
            model.handle('enter')
            self.assertEqual(model.session.validate().checks[0].options['max_body_bytes'], 128)
            self._select(model, 'max_body_bytes')
            model.handle('enter')
            while model._choices()[model.choice_index] != 'number':
                model.handle('down')
            model.handle('enter')
            for _ in range(len(model.draft)):
                model.handle('backspace')
            model.handle(('text', '0'))
            model.handle('enter')
            self.assertEqual(model.session.doc['checks'][0]['max_body_bytes'], 128)
            self.assertTrue(model.error)

            session = EditSession.open('core', path)
            index = session.add_check('ping', 'edge')
            self.assertEqual(session.validate().checks[index].kind, 'ping')
            self.assertEqual(str(session.doc['checks'][index]['host']), '127.0.0.1')


class PublicExampleLoadTests(unittest.TestCase):
    def test_public_core_example_loads_without_runtime(self):
        from watch_dog.config import load_config

        loaded = load_config(ROOT / 'examples' / 'watch-dog.toml', require_runtime=False)
        self.assertEqual(loaded.project_id, 'example')
        self.assertTrue(any(check.id == 'http-ya' for check in loaded.checks))


if __name__ == '__main__':
    unittest.main()
