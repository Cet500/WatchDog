"""Editor IO: restore after a real replace, missing file after fsync, no false saved."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX, ReplaceError, replace_bytes

CORE = (b'project_id = "edcov"\njournal_path = "journal.sqlite3"\n'
        b'interval_seconds = 60\ngap_seconds = 120\ntimeout_seconds = 5\n')


def leftovers(directory):
    return [path.name for path in Path(directory).iterdir() if PREFIX in path.name]


def open_changed(path):
    path.write_bytes(CORE)
    session = EditSession.open('core', path)
    session.set_value(('field', 'interval_seconds'), 90)
    return session


class EditorConfirmationTests(unittest.TestCase):
    def test_access_failure_after_real_replace_restores_original(self):
        from watch_dog.config_editor import io as editor_io
        real_swap, seen = editor_io._swap, {}

        def swap_then_mark(tmp, dest, backup):
            result = real_swap(tmp, dest, backup)
            seen['after_swap'] = Path(dest).read_bytes()
            return result

        def deny_access(target, mode):
            seen['checked'] = Path(target).read_bytes()
            return False
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload, saved = session.rendered_bytes(), None
            with patch('watch_dog.config_editor.io._swap', swap_then_mark), \
                    patch('watch_dog.config_editor.io.os.access', deny_access):
                with self.assertRaises(ConfigEditError) as failed:
                    saved = session.save()
            self.assertIsNone(saved)
            self.assertEqual((seen['after_swap'], seen['checked']), (payload, payload))
            self.assertIn('file is no longer accessible', str(failed.exception))
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(session.changed)
            self.assertEqual(leftovers(tmp), [])
            path.write_bytes(CORE)
            with patch('watch_dog.config_editor.io.os.access', return_value=False):
                with self.assertRaises(ReplaceError) as denied:
                    replace_bytes(path, payload, CORE)
            self.assertEqual(str(denied.exception), 'file is no longer accessible')
            self.assertEqual((path.read_bytes(), leftovers(tmp)), (CORE, []))

    def test_missing_file_after_fsync_is_a_readable_refusal(self):
        real_fsync, gone = os.fsync, {'done': False}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            payload, saved = session.rendered_bytes(), None

            def fsync_then_remove(fd):
                result = real_fsync(fd)
                if not gone['done']:
                    gone['done'] = True
                    path.unlink()
                return result

            with patch('watch_dog.config_editor.io.os.fsync', fsync_then_remove):
                with self.assertRaises(ConfigEditError) as failed:
                    saved = session.save()
            self.assertTrue(gone['done'])
            self.assertIsNone(saved)
            self.assertIn('configuration is missing', str(failed.exception))
            self.assertFalse(path.exists())
            self.assertTrue(session.changed)
            self.assertEqual(leftovers(tmp), [])
            path.write_bytes(CORE)
            gone['done'] = False
            with patch('watch_dog.config_editor.io.os.fsync', fsync_then_remove):
                with self.assertRaises(ReplaceError) as missing:
                    replace_bytes(path, payload, CORE)
            self.assertEqual(str(missing.exception), 'configuration is missing')
            self.assertEqual((path.exists(), leftovers(tmp)), (False, []))

    def test_locked_after_swap_keeps_unsaved_session_and_does_not_claim_missing(self):
        from watch_dog.config_editor import io as editor_io
        real_swap, read = editor_io._swap, Path.read_bytes
        replaced = False

        def mark_swap(*args):
            nonlocal replaced
            real_swap(*args)
            replaced = True

        def locked_after_swap(file):
            if replaced and file == path:
                raise PermissionError('synthetic lock')
            return read(file)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            intended = session.rendered_bytes()
            with patch.object(editor_io, '_swap', mark_swap), patch.object(Path, 'read_bytes', locked_after_swap):
                with self.assertRaisesRegex(ConfigEditError, 'save unconfirmed') as failed:
                    session.save()
            self.assertTrue(session.changed)
            self.assertEqual(session.original_bytes, CORE)
            self.assertEqual(path.read_bytes(), intended)
            copy, = leftovers(tmp)
            self.assertIn(copy, str(failed.exception))
            self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
