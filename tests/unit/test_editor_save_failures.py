"""Editor save: keep foreign bytes, close once, restore access, report rollback."""

import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from watch_dog.config_editor import io as editor_io
from watch_dog.config_editor.document import ConfigEditError, EditSession
from watch_dog.config_editor.io import PREFIX, access_stamp

CORE = (b'project_id = "editor"\njournal_path = "journal.sqlite3"\n'
        b'interval_seconds = 60\ngap_seconds = 120\ntimeout_seconds = 5\n')
FOREIGN = CORE.replace(b'60', b'45')


def leftovers(directory):
    return [path.name for path in Path(directory).iterdir() if PREFIX in path.name]


def original_readable(directory):
    return any(path.is_file() and path.read_bytes() == CORE for path in Path(directory).iterdir())


def open_changed(path, mode=None):
    path.write_bytes(CORE)
    if mode is not None and os.name == 'posix':
        os.chmod(path, mode)
    session = EditSession.open('core', path)
    session.set_value(('field', 'interval_seconds'), 90)
    return session


def save_error(session):
    try:
        session.save()
    except Exception as exc:
        return exc


class EditorSaveFailureTests(unittest.TestCase):
    def test_os_swap_failure_keeps_foreign_bytes(self):
        def swap_foreign_then_fail(tmp_path, dest, backup):
            Path(dest).write_bytes(FOREIGN)
            raise OSError(errno.EACCES, 'swap denied')

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_foreign_then_fail):
                failed = save_error(session)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertEqual(leftovers(tmp), [])

    def test_close_error_does_not_close_the_fd_number_again(self):
        real_close, real_open = os.close, os.open
        state = {'calls': [], 'saved': None, 'reused': None}
        with tempfile.TemporaryDirectory() as tmp:
            path, probe = Path(tmp) / 'watch-dog.toml', Path(tmp) / 'probe.bin'
            session = open_changed(path)
            probe.write_bytes(b'probe-bytes')

            def close_then_reuse(fd):
                state['calls'].append(fd)
                if state['saved'] is None:
                    state['saved'] = fd
                    real_close(fd)
                    state['reused'] = real_open(probe, os.O_RDWR)
                    raise OSError(errno.EIO, 'close failed')
                return real_close(fd)

            try:
                with patch('watch_dog.config_editor.io.os.close', close_then_reuse):
                    failed = save_error(session)
                self.assertIsInstance(failed, ConfigEditError)
                self.assertEqual(state['calls'], [state['saved']])
                if state['reused'] == state['saved']:
                    os.lseek(state['reused'], 0, os.SEEK_SET)
                    self.assertEqual(os.read(state['reused'], 16), b'probe-bytes')
                self.assertEqual((path.read_bytes(), leftovers(tmp)), (CORE, []))
            finally:
                if state['reused'] is not None:
                    try:
                        real_close(state['reused'])
                    except OSError:
                        pass

    def test_access_failure_after_replace_restores_bytes_and_access(self):
        real_swap, seen = editor_io._swap, {}

        def swap_then_mark(tmp_path, dest, backup):
            result = real_swap(tmp_path, dest, backup)
            seen['after'] = Path(dest).read_bytes()
            return result

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path, 0o640)
            before, payload = access_stamp(path), session.rendered_bytes()
            with patch.object(editor_io, '_swap', swap_then_mark), \
                    patch('watch_dog.config_editor.io.os.access', return_value=False):
                failed = save_error(session)
            self.assertEqual(seen.get('after'), payload)
            self.assertIsInstance(failed, ConfigEditError)
            self.assertIn('file is no longer accessible', str(failed))
            self.assertEqual((path.read_bytes(), access_stamp(path)), (CORE, before))
            if os.name == 'posix':
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            self.assertEqual((session.changed, leftovers(tmp)), (True, []))

    def test_recover_failure_is_config_error_with_unverified_rollback(self):
        real_swap, real_replace, real_mkstemp = editor_io._swap, os.replace, tempfile.mkstemp
        seen = {'swapped': False, 'backup': None}

        def swap_then_mark(tmp_path, dest, backup):
            result = real_swap(tmp_path, dest, backup)
            seen.update(swapped=True, backup=Path(backup))
            return result

        def replace_or_refuse(src, dst, *args, **kwargs):
            if seen['swapped'] and seen['backup'] is not None and Path(src) == seen['backup']:
                raise OSError(errno.EACCES, 'backup restore denied')
            return real_replace(src, dst, *args, **kwargs)

        def mkstemp_or_refuse(*args, **kwargs):
            if seen['swapped']:
                raise OSError(errno.EACCES, 'recovery temp denied')
            return real_mkstemp(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_then_mark), \
                    patch('watch_dog.config_editor.io.os.access', return_value=False), \
                    patch('watch_dog.config_editor.io.os.replace', replace_or_refuse), \
                    patch('watch_dog.config_editor.io.tempfile.mkstemp', mkstemp_or_refuse):
                failed = save_error(session)
            self.assertTrue(seen['swapped'])
            self.assertIsInstance(failed, ConfigEditError)
            self.assertIn('rollback unconfirmed', str(failed).lower())
            copy, = leftovers(tmp)
            self.assertIn(copy, str(failed))
            self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
            self.assertEqual((session.changed, session.original_bytes), (True, CORE))

    def test_unrecovered_original_kept_without_overwriting_foreign(self):
        real_mkstemp, seen = tempfile.mkstemp, {'moved': False}

        def swap_original_aside(tmp_path, dest, backup):
            os.replace(dest, backup)
            Path(dest).write_bytes(FOREIGN)
            seen['moved'] = True
            raise OSError(errno.EIO, 'cannot finish replace')

        def mkstemp_or_refuse(*args, **kwargs):
            if seen['moved']:
                raise OSError(errno.EACCES, 'recovery temp denied')
            return real_mkstemp(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', swap_original_aside), \
                    patch('watch_dog.config_editor.io.tempfile.mkstemp', mkstemp_or_refuse):
                failed = save_error(session)
            self.assertTrue(seen['moved'])
            self.assertIsInstance(failed, ConfigEditError)
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertTrue(original_readable(tmp))
            self.assertIn('rollback unconfirmed', str(failed))
            self.assertEqual(len(leftovers(tmp)), 1)
            self.assertIn(leftovers(tmp)[0], str(failed))

    def test_external_removal_after_replace_does_not_destroy_original_copy(self):
        real_swap = editor_io._swap

        def swap_then_remove(tmp, dest, backup):
            real_swap(tmp, dest, backup)
            dest.unlink()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path, 0o640)
            with patch.object(editor_io, '_swap', swap_then_remove):
                with self.assertRaises(ConfigEditError) as failed:
                    session.save()
            self.assertTrue(session.changed)
            self.assertFalse(path.exists())
            copy, = leftovers(tmp)
            self.assertIn(copy, str(failed.exception))
            self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
            if os.name == 'posix':
                self.assertFalse(stat.S_IMODE((Path(tmp) / copy).stat().st_mode) & ~0o640)

    def test_refused_replace_does_not_reverse_an_external_delete(self):
        def remove_then_fail(tmp, dest, backup):
            dest.unlink()
            raise FileNotFoundError(errno.ENOENT, 'deleted by another writer')

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', remove_then_fail):
                with self.assertRaises(ConfigEditError):
                    session.save()
            self.assertFalse(path.exists())
            self.assertTrue(session.changed)

    def test_foreign_edit_between_preparation_and_real_swap_is_preserved(self):
        real_swap = editor_io._swap

        def change_then_swap(tmp, dest, backup):
            dest.write_bytes(FOREIGN)
            return real_swap(tmp, dest, backup)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(editor_io, '_swap', change_then_swap):
                with self.assertRaises(ConfigEditError):
                    session.save()
            self.assertEqual(path.read_bytes(), FOREIGN)
            self.assertTrue(session.changed)
            self.assertEqual(leftovers(tmp), [])

    def test_return_previous_version_without_more_free_space_after_replace(self):
        real_swap, real_mkstemp = editor_io._swap, tempfile.mkstemp
        switched = False

        def mark_swap(*args):
            nonlocal switched
            real_swap(*args)
            switched = True

        def refuse_new_temp(*args, **kwargs):
            if switched:
                raise OSError(errno.ENOSPC, 'full')
            return real_mkstemp(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path, 0o640)
            before = access_stamp(path)
            with patch.object(editor_io, '_swap', mark_swap), \
                    patch.object(os, 'access', return_value=False), \
                    patch.object(tempfile, 'mkstemp', refuse_new_temp):
                with self.assertRaisesRegex(ConfigEditError, 'no longer accessible'):
                    session.save()
            self.assertTrue(switched)
            self.assertEqual((path.read_bytes(), access_stamp(path)), (CORE, before))
            self.assertEqual(leftovers(tmp), [])

    def test_cleanup_refusal_reports_the_file_on_an_80_column_screen(self):
        from watch_dog.config_editor.model import EditorModel
        unlink = Path.unlink

        def block_copy(file, *args, **kwargs):
            if file.name.startswith(PREFIX + 'bak-'):
                raise PermissionError(errno.EACCES, 'cleanup denied')
            return unlink(file, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            model = EditorModel(session)
            with patch.object(Path, 'unlink', block_copy):
                model._confirm_save()
            copy, = leftovers(tmp)
            self.assertIn(copy, '\n'.join(model.lines(24, 80)))
            self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
            self.assertFalse(session.changed)
            self.assertNotEqual(model.notice, 'saved')

    def test_write_and_cleanup_failures_report_the_first_error_and_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path)
            with patch.object(os, 'write', side_effect=OSError(errno.ENOSPC, 'full')), \
                    patch.object(Path, 'unlink', side_effect=PermissionError('cannot delete')):
                with self.assertRaisesRegex(ConfigEditError, 'full') as failed:
                    session.save()
            name, = leftovers(tmp)
            self.assertIn(name, str(failed.exception))
            self.assertEqual(path.read_bytes(), CORE)

    def test_post_swap_stamp_mismatch_is_not_success(self):
        stamp = editor_io.access_stamp
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'watch-dog.toml'
            session = open_changed(path, 0o640)
            before = stamp(path)

            def changed_access(file):
                if file == path and path.read_bytes() != CORE:
                    return ('changed',)
                return stamp(file)

            with patch.object(editor_io, 'access_stamp', changed_access):
                with self.assertRaisesRegex(ConfigEditError, 'access was not preserved'):
                    session.save()
            self.assertEqual((path.read_bytes(), stamp(path)), (CORE, before))
            self.assertEqual(leftovers(tmp), [])

    if os.name == 'posix':
        def test_owner_refusal_is_safe_only_when_already_correct(self):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'watch-dog.toml'
                session = open_changed(path, 0o640)
                with patch.object(os, 'chown', side_effect=PermissionError('denied')):
                    self.assertEqual(session.save().status, 'saved')
                    with self.assertRaisesRegex(editor_io.ReplaceError, 'preserve file owner'):
                        editor_io._apply_posix(path, ('posix', 0o600, os.getuid() + 1, os.getgid()))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    if os.name == 'nt':
        def test_windows_1177_return_never_overwrites_a_new_owner(self):
            import ctypes
            from unittest.mock import Mock

            load, rename = ctypes.WinDLL, os.rename
            kernel = Mock()

            def winlib(name, *args, **kwargs):
                return kernel if name == 'kernel32' else load(name, *args, **kwargs)

            def partial_replace(dest, source, backup, *_):
                rename(dest, backup)
                ctypes.set_last_error(1177)
                return 0

            def return_original(src, dest):
                nonlocal attempts
                attempts += 1
                if case == 'new owner':
                    Path(dest).write_bytes(FOREIGN)
                if case == 'blocked' or (case == 'transient' and attempts == 1):
                    raise PermissionError(errno.EACCES, 'return denied')
                return rename(src, dest)

            kernel.ReplaceFileW.side_effect = partial_replace
            for case in ('free', 'transient', 'blocked', 'new owner'):
                with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'watch-dog.toml'
                    session = open_changed(path)
                    attempts = 0
                    with patch.object(ctypes, 'WinDLL', winlib), patch.object(os, 'rename', return_original):
                        with self.assertRaises(ConfigEditError) as failed:
                            session.save()
                    self.assertTrue(session.changed)
                    self.assertGreater(attempts, 0)
                    if case in ('free', 'transient'):
                        self.assertEqual((path.read_bytes(), leftovers(tmp)), (CORE, []))
                    else:
                        copy, = leftovers(tmp)
                        self.assertIn(copy, str(failed.exception))
                        self.assertEqual((Path(tmp) / copy).read_bytes(), CORE)
                        if case == 'blocked':
                            self.assertFalse(path.exists())
                        else:
                            self.assertEqual(path.read_bytes(), FOREIGN)

        def test_windows_rejects_an_occupied_backup_name(self):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'watch-dog.toml'
                session = open_changed(path)
                occupied = Path(tmp) / (PREFIX + 'bak-fixed')
                occupied.write_bytes(FOREIGN)
                with patch.object(editor_io, 'uuid4') as fake_uuid:
                    fake_uuid.return_value.hex = 'fixed'
                    with self.assertRaisesRegex(ConfigEditError, 'backup name already exists'):
                        session.save()
                self.assertEqual((path.read_bytes(), occupied.read_bytes()), (CORE, FOREIGN))

        def test_windows_refusal_preserves_both_names_and_error_code(self):
            import ctypes
            from unittest.mock import Mock

            for code in (5, 1175, 1176):
                with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'watch-dog.toml'
                    source = Path(tmp) / 'new.toml'
                    path.write_bytes(CORE)
                    source.write_bytes(FOREIGN)
                    kernel = Mock()
                    kernel.ReplaceFileW.return_value = 0
                    with patch.object(ctypes, 'WinDLL', return_value=kernel), \
                            patch.object(ctypes, 'get_last_error', return_value=code):
                        with self.assertRaises(editor_io.ReplaceError) as failed:
                            editor_io._replace_windows(path, source, Path(tmp) / 'old.toml')
                    self.assertEqual(failed.exception.winerror, code)
                    self.assertEqual((path.read_bytes(), source.read_bytes()), (CORE, FOREIGN))
