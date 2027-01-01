"""Save rollback: never restore an unverified backup over the destination."""

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor import io as editor_io
from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX

CORE = (b'project_id = "example-save"\njournal_path = "journal.sqlite3"\n'
        b'interval_seconds = 60\ngap_seconds = 120\ntimeout_seconds = 5\n')
FOREIGN = CORE.replace(b'60', b'45')
AFTER = CORE.replace(b'60', b'30')
TAMPER = CORE.replace(b'60', b'15')


def leftovers(directory):
    return [path for path in Path(directory).iterdir() if PREFIX in path.name]


def copies_of(directory, data):
    found = []
    for item in Path(directory).iterdir():
        try:
            if item.is_file() and item.read_bytes() == data:
                found.append(item)
        except OSError:
            continue
    return found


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

class SaveAuditTests(unittest.TestCase):
    def test_successful_save_leaves_no_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            self.assertEqual(session.save().status, 'saved')
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(leftovers(tmp), [])

    def test_foreign_write_after_swap_keeps_destination_and_original_copy(self):
        real_swap = editor_io._swap

        def swap_then_foreign(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).write_bytes(AFTER)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_foreign):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), AFTER)
            self.assertTrue(copies_of(tmp, CORE), 'last original copy disappeared')
            self.assertTrue(any(item.name in str(failed) for item in leftovers(tmp)))

    def test_tampered_backup_is_not_restored_over_destination(self):
        real_swap = editor_io._swap

        def swap_then_tamper(tmp_path, dest, backup):
            previous = real_swap(tmp_path, dest, backup)
            Path(backup).write_bytes(TAMPER)
            return previous

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            with patch.object(editor_io, '_swap', swap_then_tamper), \
                    patch('watch_dog.config_editor.io.os.access', return_value=False):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), payload)
            self.assertNotEqual(path.read_bytes(), TAMPER)
            copy, = leftovers(tmp)
            self.assertEqual(copy.read_bytes(), TAMPER)
            self.assertIn(copy.name, str(failed))

    def test_missing_destination_after_failed_swap_keeps_backup(self):
        def move_aside_then_fail(tmp_path, dest, backup):
            Path(dest).write_bytes(FOREIGN)
            os.replace(dest, backup)
            raise OSError(errno.EACCES, 'cannot finish replace')

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', move_aside_then_fail):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertFalse(path.exists())
            self.assertTrue(copies_of(tmp, FOREIGN), 'last destination copy disappeared')
            self.assertTrue(any(item.name in str(failed) for item in leftovers(tmp)))

    def test_cleanup_refusal_keeps_saved_bytes_and_backup(self):
        unlink = Path.unlink

        def block_backup(file, *args, **kwargs):
            if file.name.startswith(PREFIX + 'bak-'):
                raise PermissionError(errno.EACCES, 'cleanup denied')
            return unlink(file, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            with patch.object(Path, 'unlink', block_backup):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), payload)
            copy, = leftovers(tmp)
            self.assertEqual(copy.read_bytes(), CORE)
            self.assertIn(copy.name, str(failed))

    if os.name == 'nt':
        def test_windows_changed_preimage_is_never_restored(self):
            real_swap = editor_io._swap

            def change_then_swap(tmp_path, dest, backup):
                Path(dest).write_bytes(FOREIGN)
                previous = real_swap(tmp_path, dest, backup)
                self.assertEqual(previous, FOREIGN)
                Path(backup).write_bytes(TAMPER)
                return previous

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'watch-dog.toml'
                session = open_changed(path)
                payload = session.rendered_bytes()
                with patch.object(editor_io, '_swap', change_then_swap):
                    failed = save_error(session)
                self.assertIsInstance(failed, ConfigEditError)
                self.assertEqual(path.read_bytes(), payload)
                self.assertTrue(copies_of(tmp, TAMPER), 'changed backup was removed')
                self.assertTrue(any(item.name in str(failed) for item in leftovers(tmp)))
