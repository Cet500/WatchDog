"""Post-replace races: the only previous version must stay available until save is confirmed."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor import io as editor_io
from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import ReplaceError, replace_bytes

CORE = (
    b'project_id = "safeextra"\n'
    b'journal_path = "journal.sqlite3"\n'
    b'interval_seconds = 60\n'
    b'gap_seconds = 120\n'
    b'timeout_seconds = 5\n'
)
FOREIGN = CORE.replace(b'60', b'45')
OTHER = CORE.replace(b'60', b'30')


def copies_of(directory, data):
    found = []
    for item in Path(directory).iterdir():
        if not item.is_file():
            continue
        try:
            if item.read_bytes() == data:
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
    return None


class PostReplacePreviousVersionTests(unittest.TestCase):
    def test_successful_save_does_not_require_a_remaining_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            result = session.save()
            self.assertEqual(result.status, 'saved')
            self.assertEqual(path.read_bytes(), payload)
            self.assertFalse(session.changed)
            self.assertEqual(copies_of(tmp, CORE), [])

    def test_replace_bytes_success_does_not_require_a_remaining_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(CORE)
            payload = CORE.replace(b'60', b'90')
            replace_bytes(path, payload, CORE)
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(copies_of(tmp, CORE), [])

    def test_foreign_save_after_replace_keeps_foreign_bytes_and_previous_version(self):
        real_swap = editor_io._swap
        seen = {'swapped': False}

        def swap_then_foreign(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).write_bytes(FOREIGN)
            seen['swapped'] = True
            seen['after'] = Path(dest).read_bytes()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_foreign):
                failed = save_error(session)
            self.assertTrue(seen['swapped'])
            self.assertEqual(seen.get('after'), FOREIGN)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertTrue(session.changed)
            self.assertEqual(session.original_bytes, CORE)
            previous = copies_of(tmp, CORE)
            self.assertTrue(previous, 'the only previous version disappeared after a foreign save')
            self.assertTrue(all(item != path for item in previous))

    def test_replace_bytes_foreign_save_after_replace_keeps_previous_version(self):
        real_swap = editor_io._swap
        payload = CORE.replace(b'60', b'90')

        def swap_then_foreign(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).write_bytes(FOREIGN)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(CORE)
            with patch.object(editor_io, '_swap', swap_then_foreign):
                with self.assertRaises(ReplaceError):
                    replace_bytes(path, payload, CORE)
            self.assertEqual(path.read_bytes(), FOREIGN)
            previous = copies_of(tmp, CORE)
            self.assertTrue(previous, 'the only previous version disappeared after a foreign save')

    def test_foreign_save_after_replace_does_not_restore_over_the_new_writer(self):
        real_swap = editor_io._swap

        def swap_then_foreign(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).write_bytes(OTHER)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            with patch.object(editor_io, '_swap', swap_then_foreign):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), OTHER)
            self.assertNotEqual(path.read_bytes(), CORE)
            self.assertNotEqual(path.read_bytes(), payload)
            self.assertTrue(copies_of(tmp, CORE), 'the only previous version disappeared')

    def test_delete_after_replace_does_not_recreate_and_keeps_previous_version(self):
        real_swap = editor_io._swap
        seen = {'swapped': False}

        def swap_then_delete(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).unlink()
            seen['swapped'] = True

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_delete):
                failed = save_error(session)
            self.assertTrue(seen['swapped'])
            self.assertIsInstance(failed, ConfigEditError)
            self.assertFalse(path.exists())
            self.assertTrue(session.changed)
            previous = copies_of(tmp, CORE)
            self.assertTrue(previous, 'the only previous version disappeared after deletion')
            self.assertTrue(all(item != path for item in previous))

    def test_replace_bytes_delete_after_replace_keeps_previous_version(self):
        real_swap = editor_io._swap
        payload = CORE.replace(b'60', b'90')

        def swap_then_delete(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).unlink()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(CORE)
            with patch.object(editor_io, '_swap', swap_then_delete):
                with self.assertRaises(ReplaceError):
                    replace_bytes(path, payload, CORE)
            self.assertFalse(path.exists())
            previous = copies_of(tmp, CORE)
            self.assertTrue(previous, 'the only previous version disappeared after deletion')

    def test_delete_after_replace_names_the_surviving_copy_when_one_remains(self):
        real_swap = editor_io._swap

        def swap_then_delete(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).unlink()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_delete):
                failed = save_error(session)
            previous = copies_of(tmp, CORE)
            self.assertTrue(previous)
            self.assertIsInstance(failed, ConfigEditError)
            message = str(failed)
            self.assertTrue(
                any(item.name in message for item in previous),
                'the surviving previous version is not named in the error',
            )

    def test_verification_failure_with_saved_bytes_restores_previous_version(self):
        real_swap = editor_io._swap
        seen = {}

        def mark_swap(tmp_path, dest, backup):
            result = real_swap(tmp_path, dest, backup)
            seen['after'] = Path(dest).read_bytes()
            return result

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            with patch.object(editor_io, '_swap', mark_swap), \
                    patch('watch_dog.config_editor.io.os.access', return_value=False):
                failed = save_error(session)
            self.assertEqual(seen.get('after'), payload)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(session.changed)
            self.assertTrue(copies_of(tmp, CORE))

    def test_matching_foreign_bytes_after_replace_can_confirm_save(self):
        real_swap = editor_io._swap

        def swap_then_same_payload(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).write_bytes(Path(dest).read_bytes())

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload = session.rendered_bytes()
            with patch.object(editor_io, '_swap', swap_then_same_payload):
                result = session.save()
            self.assertEqual(result.status, 'saved')
            self.assertEqual(path.read_bytes(), payload)

    def test_rewritten_original_after_replace_keeps_previous_bytes_on_path(self):
        real_swap = editor_io._swap

        def swap_then_restore_original(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            Path(dest).write_bytes(CORE)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_restore_original):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(copies_of(tmp, CORE))
            self.assertTrue(session.changed)


if __name__ == '__main__':
    unittest.main()
