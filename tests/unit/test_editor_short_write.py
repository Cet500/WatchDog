"""Short os.write during editor save and rollback must keep full file bytes."""

import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX


CORE = (
    b'project_id = "sample"\n'
    b'journal_path = "journal.sqlite3"\n'
    b'interval_seconds = 60\n'
    b'gap_seconds = 120\n'
    b'timeout_seconds = 5\n'
)
WRITE_LIMIT = 64


def leftovers(directory):
    return [path.name for path in Path(directory).iterdir() if PREFIX in path.name]


def _open_changed(path):
    path.write_bytes(CORE)
    session = EditSession.open('core', path)
    session.set_value(('field', 'interval_seconds'), 90)
    return session


class EditorShortWriteTests(unittest.TestCase):
    def test_short_write_save_reopens_full_payload(self):
        original = os.write

        def always_short(fd, payload):
            always_short.calls += 1
            if always_short.calls > WRITE_LIMIT:
                raise AssertionError('write loop did not finish')
            if len(payload) > 1:
                return original(fd, payload[:max(1, len(payload) // 2)])
            return original(fd, payload)

        always_short.calls = 0
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = _open_changed(path)
            expected = session.rendered_bytes()
            with patch('watch_dog.config_editor.io.os.write', always_short):
                self.assertEqual(session.save().status, 'saved')
            self.assertGreater(always_short.calls, 1)
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual(leftovers(tmp), [])
            reopened = EditSession.open('core', path)
            self.assertEqual(reopened.original_bytes, expected)
            self.assertEqual(reopened.doc['interval_seconds'], 90)
            self.assertEqual(reopened.validate().interval_seconds, 90)

    def test_short_write_then_error_keeps_original_bytes(self):
        original = os.write

        def short_then_full_disk(fd, payload):
            short_then_full_disk.calls += 1
            if short_then_full_disk.calls > WRITE_LIMIT:
                raise AssertionError('write loop did not stop')
            if not short_then_full_disk.started:
                short_then_full_disk.started = True
                return original(fd, payload[:max(1, len(payload) // 2)])
            raise OSError(errno.ENOSPC, 'No space left on device')

        short_then_full_disk.calls = 0
        short_then_full_disk.started = False
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = _open_changed(path)
            with patch('watch_dog.config_editor.io.os.write', short_then_full_disk):
                with self.assertRaises(ConfigEditError) as failed:
                    session.save()
            self.assertIn('No space left on device', str(failed.exception))
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(session.changed)
            self.assertEqual(session.original_bytes, CORE)
            self.assertEqual(leftovers(tmp), [])
            reopened = EditSession.open('core', path)
            self.assertEqual(reopened.original_bytes, CORE)
            self.assertEqual(reopened.doc['interval_seconds'], 60)

    def test_zero_progress_write_keeps_original_bytes(self):
        def no_progress(fd, payload):
            no_progress.calls += 1
            if no_progress.calls > 3:
                raise AssertionError('write did not stop on zero progress')
            return 0

        no_progress.calls = 0
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = _open_changed(path)
            with patch('watch_dog.config_editor.io.os.write', no_progress):
                with self.assertRaises(ConfigEditError) as failed:
                    session.save()
            self.assertIn('configuration write made no progress', str(failed.exception))
            self.assertEqual(path.read_bytes(), CORE)
            self.assertEqual(leftovers(tmp), [])
            reopened = EditSession.open('core', path)
            self.assertEqual(reopened.original_bytes, CORE)

    def test_recovery_short_write_restores_original_bytes(self):
        original = os.write

        def always_short(fd, payload):
            always_short.calls += 1
            if always_short.calls > WRITE_LIMIT:
                raise AssertionError('write loop did not finish')
            if len(payload) > 1:
                return original(fd, payload[:max(1, len(payload) // 2)])
            return original(fd, payload)

        always_short.calls = 0

        from watch_dog.config_editor import io as editor_io
        real_swap = editor_io._swap
        switched = {}

        def swap_without_backup(tmp_path, dest, backup):
            real_swap(tmp_path, dest, backup)
            backup.unlink(missing_ok=True)
            switched['writes'] = always_short.calls
            switched['bytes'] = dest.read_bytes()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = _open_changed(path)
            intended = session.rendered_bytes()
            with patch.object(editor_io, '_swap', swap_without_backup), \
                    patch.object(os, 'access', return_value=False), \
                    patch.object(os, 'write', always_short):
                with self.assertRaisesRegex(ConfigEditError, 'no longer accessible'):
                    session.save()
            self.assertEqual(switched['bytes'], intended)
            self.assertGreater(always_short.calls, switched['writes'] + 1)
            self.assertEqual(path.read_bytes(), CORE)
            self.assertTrue(session.changed)
            self.assertEqual(leftovers(tmp), [])
            reopened = EditSession.open('core', path)
            self.assertEqual(reopened.original_bytes, CORE)
            self.assertEqual(reopened.doc['interval_seconds'], 60)
