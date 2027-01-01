"""Editor templates and field edits: honest command stub, volumes, argv text."""

import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from watch_dog.config import config_from_mapping
from watch_dog.config_editor.document import EditSession
from watch_dog.config_editor.model import EditorModel
from watch_dog.config_editor.view import field_hint
from watch_dog.filesystem import MountView, assess_filesystem
from watch_dog.metrics.volumes_linux import FilesystemSample


CORE = (
    'project_id = "editor-template"\n'
    'journal_path = "journal.sqlite3"\n'
    'interval_seconds = 60\n'
    'gap_seconds = 120\n'
    'timeout_seconds = 5\n'
)

_UNIX_PLATFORMS = ('linux', 'darwin')
_WINDOWS_UNSUPPORTED_FS = ('min_free_inodes', 'ext4_errors')


def _write_core(directory):
    path = Path(directory) / 'watch-dog.toml'
    path.write_text(CORE, encoding='utf-8', newline='\n')
    return path


def _adapter_payload(source):
    start = source.index('json.dump(') + len('json.dump(')
    end = source.index(',sys.stdout)')
    return json.loads(source[start:end])


def _select(model, needle, limit=40):
    for _ in range(limit):
        row = model.frame.rows[model.frame.cursor]
        if needle in row.label or needle in row.key:
            return row
        model.handle('down')
    raise AssertionError(needle)


def _add_via_ui(model, kind, ident):
    model.handle('add')
    _select(model, f'Check {kind}')
    model.handle('enter')
    model.handle(('text', ident))
    model.handle('enter')


class CommandTemplateHonestyTests(unittest.TestCase):
    def test_new_command_stub_reports_unknown_until_replaced(self):
        expected_exe = sys.executable or 'python'
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_core(tmp)
            session = EditSession.open('core', path)
            session.add_check('command', 'adapter')
            self.assertEqual(session.save().status, 'saved')
            parsed = tomllib.loads(path.read_text(encoding='utf-8'))
            command = parsed['checks'][0]
            argv = command['argv']
            self.assertEqual(argv[0], expected_exe)
            self.assertEqual(argv[1], '-c')
            payload = _adapter_payload(argv[2])
            self.assertEqual(payload['kind'], 'watch_dog.probe')
            self.assertEqual(payload['version'], 1)
            self.assertEqual(payload['status'], 'unknown')
            self.assertNotEqual(payload['status'], 'ok')
            self.assertEqual(payload['reason_code'], 'editor_template')
            self.assertIn('replace this command', payload['detail'])
            self.assertNotIn('"status":"ok"', argv[2])
            loaded = config_from_mapping(parsed, path, require_runtime=False)
            self.assertEqual(loaded.checks[0].kind, 'command')
            if sys.executable:
                self.assertTrue(loaded.checks[0].enabled)

    def test_ui_add_command_warns_that_the_stub_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_core(tmp)
            model = EditorModel(EditSession.open('core', path))
            _add_via_ui(model, 'command', 'adapter')
            self.assertEqual(model.mode, 'list')
            self.assertIn('unknown', model.notice.lower())
            self.assertIn('replace', model.notice.lower())
            shown = '\n'.join(model.lines(24, 80))
            self.assertIn('unknown', shown.lower())
            hint = field_hint('argv', 'en', 'core')
            self.assertIn('unknown', hint.lower())
            self.assertIn('replace', hint.lower())
            ru = field_hint('argv', 'ru', 'core')
            self.assertIn('unknown', ru.lower())


class FilesystemTemplatePlatformTests(unittest.TestCase):
    def _saved_filesystem(self, platform):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_core(tmp)
            with patch('watch_dog.config_editor.document.sys.platform', platform):
                session = EditSession.open('core', path)
                session.add_check('filesystem', 'volume')
                self.assertEqual(session.save().status, 'saved')
            parsed = tomllib.loads(path.read_text(encoding='utf-8'))
            loaded = config_from_mapping(parsed, path, require_runtime=False)
            return parsed['checks'][0], loaded.checks[0]

    def test_windows_template_uses_system_volume_without_inode_fields(self):
        raw, loaded = self._saved_filesystem('win32')
        self.assertEqual(raw['path'], 'C:\\')
        self.assertEqual(loaded.options['path'], 'C:\\')
        self.assertIs(raw.get('require_rw'), True)
        for field in _WINDOWS_UNSUPPORTED_FS:
            self.assertNotIn(field, raw)
        self.assertNotIn('volume', raw)
        self.assertNotEqual(raw['path'], '/')

    def test_linux_and_mac_templates_do_not_require_windows_fields(self):
        for platform in _UNIX_PLATFORMS:
            with self.subTest(platform=platform):
                raw, loaded = self._saved_filesystem(platform)
                self.assertEqual(raw['path'], '/')
                self.assertEqual(loaded.options['path'], '/')
                self.assertEqual(raw['min_free_inodes'], 1000)
                self.assertIs(raw.get('require_rw'), True)
                self.assertNotIn('ext4_errors', raw)
                self.assertNotIn('volume', raw)
                self.assertNotIn('C:', raw['path'])
                self.assertFalse(str(raw['path']).endswith(':\\'))

    def test_windows_editor_can_change_min_free_inodes_and_keeps_unknown_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_core(tmp)
            with patch('watch_dog.config_editor.document.sys.platform', 'win32'):
                session = EditSession.open('core', path)
                session.add_check('filesystem', 'volume')
            model = EditorModel(session)
            _select(model, '[filesystem]  volume')
            model.handle('enter')
            _select(model, 'min_free_inodes')
            model.handle('enter')
            self.assertEqual(model.mode, 'edit')
            model.handle(('text', '250'))
            model.handle('enter')
            self.assertEqual(model.mode, 'list')
            self.assertFalse(model.error)
            self.assertEqual(session.save().status, 'saved')
            parsed = tomllib.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(parsed['checks'][0]['min_free_inodes'], 250)
            loaded = config_from_mapping(parsed, path, require_runtime=False)
            self.assertEqual(loaded.checks[0].options['min_free_inodes'], 250)
            hint = field_hint('min_free_inodes', 'en', 'core')
            self.assertIn('unknown', hint.lower())
            mounts = (MountView('C:\\', 'letter:C', 'rw'),)
            sample = FilesystemSample(checked_inodes=True, inode_reason='unsupported')
            result = assess_filesystem(loaded.checks[0].options, mounts, sample, None)
            self.assertEqual(result.status, 'unknown')
            self.assertEqual(result.reason_code, 'inodes_unsupported')
            self.assertNotEqual(result.status, 'ok')


class CommandArgvTextTests(unittest.TestCase):
    def test_argv_keeps_spaces_and_cyrillic_through_edit_save_and_parse(self):
        program = r'C:\Program Files\Проверка\adapter tool.exe'
        spaced = 'отчёт за день'
        cyrillic = 'проверка'
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_core(tmp)
            session = EditSession.open('core', path)
            session.add_check('command', 'adapter')
            model = EditorModel(session)
            _select(model, '[command]  adapter')
            model.handle('enter')
            _select(model, 'argv')
            model.handle('enter')
            self.assertEqual(model.edit_kind, 'list')
            model.draft = '\n'.join((program, '-c', 'print(1)', spaced, cyrillic))
            model.caret = len(model.draft)
            model.handle('enter')
            self.assertEqual(model.mode, 'list')
            self.assertFalse(model.error)
            self.assertEqual(session.save().status, 'saved')
            parsed = tomllib.loads(path.read_text(encoding='utf-8'))
            argv = parsed['checks'][0]['argv']
            self.assertEqual(argv, [program, '-c', 'print(1)', spaced, cyrillic])
            self.assertIn(' ', argv[0])
            self.assertIn(' ', argv[3])
            self.assertTrue(any('а' <= ch.lower() <= 'я' or ch in 'ёЁ' for ch in ''.join(argv)))
            loaded = config_from_mapping(parsed, path, require_runtime=False)
            self.assertEqual(list(loaded.checks[0].options['argv']), argv)
            reopened = EditSession.open('core', path)
            self.assertEqual(list(reopened.doc['checks'][0]['argv']), argv)
            again = EditorModel(reopened)
            _select(again, '[command]  adapter')
            again.handle('enter')
            shown = '\n'.join(again.lines(24, 80))
            self.assertIn('argv', shown)


if __name__ == '__main__':
    unittest.main()
