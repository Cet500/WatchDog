"""Conflicts around editor save, before swap, and after swap."""

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX, ReplaceError, replace_bytes

CORE = (
    b'project_id = "merge"\njournal_path = "journal.sqlite3"\n'
    b'interval_seconds = 60\ngap_seconds = 120\ntimeout_seconds = 5\n'
)
FOREIGN = CORE.replace(b'60', b'45')


def leftovers(directory):
    return [path.name for path in Path(directory).iterdir() if PREFIX in path.name]


def open_changed(path):
    path.write_bytes(CORE)
    session = EditSession.open('core', path)
    session.set_value(('field', 'interval_seconds'), 90)
    return session


def attempt_save(session):
    try:
        return session.save().status, None
    except ConfigEditError as exc:
        return 'error', str(exc)


class EditorMergeSaveTests(unittest.TestCase):
    def test_foreign_write_after_save_check_before_replace_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            rendered = session.rendered_bytes

            def rendered_then_foreign():
                payload = rendered()
                path.write_bytes(FOREIGN)
                return payload

            with patch.object(session, 'rendered_bytes', rendered_then_foreign):
                status, error = attempt_save(session)
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertNotEqual(status, 'saved')
            self.assertTrue(session.changed)
            self.assertEqual(session.original_bytes, CORE)
            self.assertEqual(leftovers(tmp), [])
            self.assertTrue(error)

    def test_conflict_before_swap_keeps_foreign_bytes(self):
        original_fsync = os.fsync
        seen = {'fsync': False}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)

            def fsync_then_foreign(fd):
                result = original_fsync(fd)
                if not seen['fsync']:
                    seen['fsync'] = True
                    path.write_bytes(FOREIGN)
                return result

            with patch('watch_dog.config_editor.io.os.fsync', fsync_then_foreign):
                status, error = attempt_save(session)
            self.assertTrue(seen['fsync'])
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertNotEqual(status, 'saved')
            self.assertTrue(session.changed)
            self.assertEqual(leftovers(tmp), [])
            self.assertTrue(error)

    def test_foreign_write_after_swap_is_kept(self):
        from watch_dog.config_editor import io as editor_io
        original_swap = editor_io._swap
        seen = {'swap': False}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)

            def swap_then_foreign(*args, **kwargs):
                result = original_swap(*args, **kwargs)
                path.write_bytes(FOREIGN)
                seen['swap'] = True
                return result

            with patch('watch_dog.config_editor.io._swap', swap_then_foreign):
                status, error = attempt_save(session)
            self.assertTrue(seen['swap'])
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertNotEqual(status, 'saved')
            self.assertTrue(session.changed)
            # The other writer owns the main file. Its contents cannot replace
            # our only copy of the pre-save configuration.
            backup, = leftovers(tmp)
            self.assertTrue(backup.startswith(PREFIX + 'bak-'))
            self.assertEqual((Path(tmp) / backup).read_bytes(), CORE)
            self.assertIn(backup, error)

    def test_replace_bytes_keeps_expected_original_when_file_already_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            path.write_bytes(FOREIGN)
            with self.assertRaises(ReplaceError):
                replace_bytes(path, CORE.replace(b'60', b'90'), CORE)
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertEqual(leftovers(tmp), [])

    def test_read_and_temp_errors_are_replace_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(Path, 'read_bytes', side_effect=OSError(errno.EACCES, 'read denied')):
                with self.assertRaises(ReplaceError) as denied:
                    replace_bytes(path, CORE)
            self.assertIn('read denied', str(denied.exception))
            self.assertEqual(path.read_bytes(), CORE)
            with patch('watch_dog.config_editor.io.tempfile.mkstemp',
                       side_effect=OSError(errno.EACCES, 'temp denied')):
                status, error = attempt_save(session)
            self.assertEqual(status, 'error')
            self.assertIn('temp denied', error)
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(session.changed)
            self.assertEqual(leftovers(tmp), [])
