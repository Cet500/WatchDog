"""Post-replace read faults: keep a foreign destination and name the surviving copy."""

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor import io as editor_io
from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX

CORE = (b'project_id = "save-demo"\njournal_path = "journal.sqlite3"\n'
        b'interval_seconds = 60\ngap_seconds = 120\ntimeout_seconds = 5\n')
FOREIGN = CORE.replace(b'60', b'45')


def leftovers(directory):
    return [path for path in Path(directory).iterdir() if PREFIX in path.name]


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


class EditorRecoveryTests(unittest.TestCase):
    def test_unreadable_foreign_destination_after_replace_is_not_overwritten(self):
        real_swap, real_read, seen = editor_io._swap, Path.read_bytes, {}

        def swap_then_foreign(tmp, dest, backup):
            real_swap(tmp, dest, backup)
            Path(dest).write_bytes(FOREIGN)
            seen['deny'] = True

        def deny_dest(file):
            if seen.get('deny') and Path(file) == path:
                raise PermissionError(errno.EACCES, 'destination unreadable')
            return real_read(file)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_foreign), \
                    patch.object(Path, 'read_bytes', deny_dest):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertIn('rollback unconfirmed', str(failed).lower())
            self.assertEqual(path.read_bytes(), FOREIGN)
            copy, = leftovers(tmp)
            self.assertIn(copy.name, str(failed))
            self.assertEqual(copy.read_bytes(), CORE)
            self.assertEqual((session.changed, session.original_bytes), (True, CORE))

    def test_foreign_writer_during_swap_never_restores_the_original(self):
        real_swap = editor_io._swap

        def foreign_then_drop_backup(tmp, dest, backup):
            Path(dest).write_bytes(FOREIGN)
            captured = real_swap(tmp, dest, backup)
            Path(backup).unlink()
            return captured

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            with patch.object(editor_io, '_swap', foreign_then_drop_backup), \
                    patch('watch_dog.config_editor.io.os.access', return_value=False):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            if os.name == 'nt':
                # ReplaceFileW already swapped names and its captured copy is gone.
                self.assertIn('rollback unconfirmed', str(failed).lower())
                self.assertEqual(path.read_bytes(), payload)
            else:
                # The POSIX check sees the other writer before os.replace.
                self.assertIn('configuration changed during save', str(failed).lower())
                self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertEqual((leftovers(tmp), session.changed), ([], True))

    def test_failed_save_cleanup_refusal_names_the_remaining_backup(self):
        real_swap, unlink = editor_io._swap, Path.unlink

        def swap_then_original(tmp, dest, backup):
            real_swap(tmp, dest, backup)
            Path(dest).write_bytes(CORE)

        def block_backup(file, *args, **kwargs):
            if file.name.startswith(PREFIX + 'bak-'):
                raise PermissionError(errno.EACCES, 'cleanup denied')
            return unlink(file, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_original), \
                    patch.object(Path, 'unlink', block_backup):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertNotIn('saved.', str(failed).lower())
            self.assertEqual(path.read_bytes(), CORE)
            copy, = leftovers(tmp)
            self.assertIn(copy.name, str(failed))
            self.assertEqual((copy.read_bytes(), session.changed), (CORE, True))

    if os.name == 'nt':
        def test_windows_unreadable_backup_after_replace_keeps_copy_and_name(self):
            real_read, seen = Path.read_bytes, {'deny': False}

            def deny_backup(file):
                target = Path(file)
                if target.name.startswith(PREFIX + 'bak-') and target.exists():
                    seen['deny'] = True
                    raise PermissionError(errno.EACCES, 'backup unreadable')
                return real_read(file)

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'watch-dog.toml'
                session = open_changed(path)
                payload = session.rendered_bytes()
                with patch.object(Path, 'read_bytes', deny_backup):
                    failed = save_error(session)
                self.assertTrue(seen['deny'])
                self.assertIsInstance(failed, ConfigEditError)
                self.assertIn('rollback unconfirmed', str(failed).lower())
                self.assertEqual(path.read_bytes(), payload)
                copy, = leftovers(tmp)
                self.assertIn(copy.name, str(failed))
                self.assertEqual((copy.read_bytes(), session.changed), (CORE, True))
