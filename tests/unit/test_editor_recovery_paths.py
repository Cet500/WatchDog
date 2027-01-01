"""Rare editor save races: keep foreign copies, refuse a damaged rollback."""

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor import io as editor_io
from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX

CORE = (b'project_id = "n31"\njournal_path = "journal.sqlite3"\n'
        b'interval_seconds = 60\ngap_seconds = 120\ntimeout_seconds = 5\n')
DURING = CORE.replace(b'60', b'45')
AFTER = CORE.replace(b'60', b'30')
CORRUPT = CORE.replace(b'60', b'15')


def leftovers(directory):
    return [path.name for path in Path(directory).iterdir() if PREFIX in path.name]


def open_changed(path):
    path.write_bytes(CORE)
    session = EditSession.open('core', path)
    session.set_value(('field', 'interval_seconds'), 90)
    return session


def save_error(session):
    try:
        session.save()
    except Exception as exc:
        return exc


class EditorRarePathTests(unittest.TestCase):
    if os.name == 'nt':
        def test_windows_two_foreign_writers_keep_both_versions_and_backup_name(self):
            real_swap, seen = editor_io._swap, {}

            def writers_around_replace(tmp, dest, backup):
                Path(dest).write_bytes(DURING)
                real_swap(tmp, dest, backup)
                Path(dest).write_bytes(AFTER)
                seen['backup'] = Path(backup)

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'watch-dog.toml'
                session = open_changed(path)
                with patch.object(editor_io, '_swap', writers_around_replace):
                    failed = save_error(session)
                self.assertIsInstance(failed, ConfigEditError)
                self.assertEqual(path.read_bytes(), AFTER)
                copy, = leftovers(tmp)
                self.assertIn(copy, str(failed))
                self.assertEqual((Path(tmp) / copy).read_bytes(), DURING)
                self.assertEqual(seen['backup'].name, copy)
                self.assertTrue(session.changed)

    def test_unreadable_backup_during_decision_is_not_deleted(self):
        real_swap, real_read, seen = editor_io._swap, Path.read_bytes, {}

        def swap_then_foreign(tmp, dest, backup):
            real_swap(tmp, dest, backup)
            Path(dest).write_bytes(AFTER)
            seen.update(backup=Path(backup), deny=True)

        def deny_backup(file):
            if seen.get('deny') and file == seen.get('backup'):
                raise PermissionError(errno.EACCES, 'backup unreadable')
            return real_read(file)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_foreign), \
                    patch.object(Path, 'read_bytes', deny_backup):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), AFTER)
            copy, = leftovers(tmp)
            self.assertIn(copy, str(failed))
            self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
            self.assertTrue(session.changed)

    if os.name == 'posix':
        def test_linux_damaged_copy_is_not_restored_onto_the_main_path(self):
            real_swap, seen = editor_io._swap, {}

            def swap_then_corrupt(tmp, dest, backup):
                real_swap(tmp, dest, backup)
                Path(backup).write_bytes(CORRUPT)
                seen['payload'] = Path(dest).read_bytes()

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'watch-dog.toml'
                session = open_changed(path)
                payload = session.rendered_bytes()
                with patch.object(editor_io, '_swap', swap_then_corrupt), \
                        patch('watch_dog.config_editor.io.os.access', return_value=False):
                    failed = save_error(session)
                self.assertIsInstance(failed, ConfigEditError)
                self.assertIn('rollback unconfirmed', str(failed).lower())
                self.assertEqual(seen.get('payload'), payload)
                self.assertEqual(path.read_bytes(), payload)
                self.assertNotEqual(path.read_bytes(), CORRUPT)
                copy, = leftovers(tmp)
                self.assertIn(copy, str(failed))
                self.assertEqual((Path(tmp) / copy).read_bytes(), CORRUPT)
                self.assertTrue(session.changed)

    def test_restored_bytes_with_changed_access_report_unconfirmed_rollback(self):
        real_swap, real_replace, real_stamp = editor_io._swap, os.replace, editor_io.access_stamp
        seen = {'restored': False}

        def mark_swap(tmp, dest, backup):
            result = real_swap(tmp, dest, backup)
            seen['backup'] = Path(backup)
            seen['payload'] = Path(dest).read_bytes()
            return result

        def replace_and_mark(src, dst, *args, **kwargs):
            result = real_replace(src, dst, *args, **kwargs)
            if seen.get('backup') is not None and Path(src) == seen['backup']:
                seen['restored'] = True
            return result

        def stamp_after_restore(file):
            if seen['restored'] and Path(file) == path:
                return ('changed-access',)
            return real_stamp(file)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', mark_swap), \
                    patch('watch_dog.config_editor.io.os.access', return_value=False), \
                    patch('watch_dog.config_editor.io.os.replace', replace_and_mark), \
                    patch.object(editor_io, 'access_stamp', stamp_after_restore):
                failed = save_error(session)
            self.assertTrue(seen['restored'])
            self.assertIsInstance(failed, ConfigEditError)
            self.assertIn('rollback unconfirmed', str(failed).lower())
            self.assertEqual(path.read_bytes(), CORE)
            self.assertEqual(seen.get('payload'), session.rendered_bytes())
            self.assertTrue(session.changed)

    def test_cleanup_winerror_32_keeps_backup_name_and_code_on_screen(self):
        from watch_dog.config_editor.model import EditorModel
        unlink = Path.unlink

        def busy_backup(file, *args, **kwargs):
            if file.name.startswith(PREFIX + 'bak-'):
                err = PermissionError(errno.EACCES, 'busy')
                err.winerror = 32
                raise err
            return unlink(file, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            model = EditorModel(session)
            with patch.object(Path, 'unlink', busy_backup):
                model._confirm_save()
            copy, = leftovers(tmp)
            self.assertIn(copy, model.error)
            self.assertIn('winerror 32', model.error)
            wide = '\n'.join(model.lines(24, max(80, len(model.error))))
            self.assertIn(copy, wide)
            self.assertIn('winerror 32', wide)
            self.assertIn(copy, '\n'.join(model.lines(24, 80)))
            self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
            self.assertFalse(session.changed)
            self.assertNotEqual(model.notice, 'saved')

    def test_interrupt_during_write_survives_blocked_temp_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(os, 'write', side_effect=KeyboardInterrupt), \
                    patch.object(Path, 'unlink', side_effect=PermissionError(errno.EACCES, 'busy')):
                with self.assertRaises(KeyboardInterrupt):
                    session.save()
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(session.changed)
            self.assertEqual(len(leftovers(tmp)), 1)
