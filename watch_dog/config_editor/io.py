"""Replace an existing configuration and verify its contents and access."""

from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
import errno
import os
from pathlib import Path
import stat
import tempfile
from uuid import uuid4


PREFIX = '.watch-dog-config-edit-'
_DACL = 0x4
_UNABLE_TO_REMOVE_REPLACED = 1175
_UNABLE_TO_MOVE_REPLACEMENT = 1176
_UNABLE_TO_MOVE_REPLACEMENT_2 = 1177


class ReplaceError(OSError):
    """Saving the configuration could not be confirmed."""


class SavedCleanupError(ReplaceError):
    """The new bytes are in place, but the backup could not be removed."""


def access_stamp(path):
    """Mode and owner on Linux, DACL string on Windows."""
    path = Path(path)
    if os.name == 'nt':
        return ('dacl', _dacl_sddl(path))
    info = path.stat()
    return ('posix', stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)


def _write_all(fd, data):
    """Write every byte. A zero-length result is treated as a failed write."""
    view = memoryview(data)
    while len(view):
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, 'configuration write made no progress')
        view = view[written:]


class _MovedAside(ReplaceError):
    """The original name is gone, but Windows provided a backup."""


def _prepare(path, data, prefix):
    fd, name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    tmp = Path(name)
    try:
        try:
            _write_all(fd, data)
            os.fsync(fd)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        # A failed close can already have released this descriptor number.
        os.close(fd)
        return tmp
    except BaseException as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup:
            if isinstance(exc, OSError):
                detail = exc.strerror or str(exc)
                raise _wrap_error(exc, f'Check {tmp.name}. {detail}. {cleanup}') from None
        raise


@contextmanager
def _staged(path, data):
    tmp = _prepare(path, data, PREFIX)
    try:
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def replace_bytes(path, data, expected=None):
    """Check for conflicting edits and verify the saved bytes and access.

    There is no atomic compare-and-swap. Another writer can still race
    between a check and a filesystem operation.
    """
    try:
        _save(Path(path), data, expected)
    except ReplaceError:
        raise
    except OSError as exc:
        message = exc.strerror or str(exc)
        raise _wrap_error(exc, message) from None


def _save(path, data, expected):
    original = path.read_bytes() if expected is None else expected
    before = access_stamp(path)
    dacl = _security_bytes(path, _DACL) if os.name == 'nt' else None
    keep_backup = False
    saved_ok = False
    with _staged(path, data) as tmp:
        # Windows moves the previous name during ReplaceFileW. On POSIX prepare
        # an independent copy first. A full volume must fail before replacement.
        if dacl is None:
            backup = _prepare(path, original, PREFIX + 'bak-')
        else:
            backup = path.parent / f'{PREFIX}bak-{uuid4().hex}'
            if backup.exists():
                raise ReplaceError('backup name already exists')
        try:
            if dacl is None:
                _apply_posix(backup, before)
            _require_bytes(path, original)
            try:
                captured = _swap(tmp, path, backup)
            except OSError as exc:
                # An ordinary refusal does not authorize rewriting the destination.
                dest_missing = not path.is_file()
                if isinstance(exc, _MovedAside) or (
                    exc.errno == errno.EIO and backup.is_file() and not _same_bytes(path, original)
                ) or (
                    dest_missing and backup.is_file()
                ):
                    keep_backup = True
                    raise _unconfirmed(exc, backup) from None
                raise
            keep_backup = True
            if captured is None:
                captured = original
            try:
                if backup.is_file() and not _same_bytes(backup, captured):
                    raise ReplaceError('the backup changed during save')
                if captured != original:
                    raise ReplaceError('configuration changed during save')
                _require_bytes(path, data)
                if dacl is not None:
                    _apply_dacl(path, dacl)
                if access_stamp(path) != before:
                    raise ReplaceError('file access was not preserved')
                if not os.access(path, os.R_OK | os.W_OK):
                    raise ReplaceError('file is no longer accessible')
                _require_bytes(path, data)
            except OSError as exc:
                # Never recreate a removed file or overwrite another writer.
                try:
                    current = path.read_bytes()
                    if current == data:
                        _recover(path, original, backup, before, dacl, data, captured)
                    elif backup.is_file() and (
                        current != original or not _same_bytes(backup, original)
                    ):
                        # If another writer owns the path, preserve the only
                        # pre-save copy. Do not recover over that writer.
                        raise ReplaceError('configuration changed during save')
                except OSError as recovery:
                    raise _unconfirmed(exc, backup, recovery) from None
                keep_backup = False
                raise
            keep_backup = False
            saved_ok = True
        finally:
            if not keep_backup:
                try:
                    backup.unlink(missing_ok=True)
                except OSError as exc:
                    detail = exc.strerror or str(exc)
                    if saved_ok:
                        raise _wrap_error(
                            exc, f'Saved. Check {backup.name}. {detail}',
                            SavedCleanupError) from None
                    raise _wrap_error(exc, f'Check {backup.name}. {detail}') from None


def _wrap_error(exc, message, cls=ReplaceError):
    # Put the recovery filename before platform-specific details on a short terminal.
    code = getattr(exc, 'winerror', None)
    if exc.errno is not None:
        message += f' (errno {exc.errno})'
    if code and f'winerror {code}' not in message:
        message += f' (winerror {code})'
    error = cls(message)
    error.errno = exc.errno
    if code:
        error.winerror = code
    return error


def _unconfirmed(exc, backup, recovery=None):
    note = f'Check {backup.name}. ' if backup.is_file() else ''
    detail = exc.strerror or str(exc)
    if recovery is not None:
        detail += '. ' + (recovery.strerror or str(recovery))
    return _wrap_error(recovery or exc, f'{note}rollback unconfirmed. {detail}')


def _same_bytes(path, expected):
    try:
        return Path(path).read_bytes() == expected
    except OSError:
        return False


def _require_bytes(path, expected):
    try:
        current = Path(path).read_bytes()
    except FileNotFoundError:
        raise ReplaceError('configuration is missing') from None
    except OSError:
        raise ReplaceError('save unconfirmed, check file access') from None
    if current != expected:
        raise ReplaceError('configuration changed during save')


def _swap(tmp, path, backup):
    if os.name == 'nt':
        _replace_windows(path, tmp, backup)
        # Capture the previous name immediately. Only this version can be
        # restored if another writer saved just before ReplaceFileW.
        try:
            return backup.read_bytes()
        except OSError as exc:
            raise _MovedAside('cannot verify the replaced file') from exc
    _copy_posix(path, tmp)
    # Check again after metadata changes on the staged file.
    _require_bytes(path, backup.read_bytes())
    os.replace(tmp, path)


def _copy_posix(src, dst):
    _apply_posix(dst, access_stamp(src))


def _apply_posix(dst, stamp):
    _, mode, uid, gid = stamp
    try:
        os.chown(dst, uid, gid)
    except PermissionError:
        current = dst.stat()
        if (current.st_uid, current.st_gid) != (uid, gid):
            raise ReplaceError('cannot preserve file owner') from None
    # chown can clear mode bits.
    os.chmod(dst, mode)


def _replace_windows(path, tmp, backup):
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    replace = kernel32.ReplaceFileW
    replace.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    ]
    replace.restype = wintypes.BOOL
    # A backup name keeps the original available for the documented rename failures.
    if not replace(os.fspath(path), os.fspath(tmp), os.fspath(backup), 0, None, None):
        err = ctypes.get_last_error()
        if err == _UNABLE_TO_MOVE_REPLACEMENT_2:
            # 1177 moved the old name to backup. Unlike replace, rename on
            # Windows cannot overwrite another writer. Retry one transient error.
            for attempt in range(2):
                try:
                    os.rename(backup, path)
                    break
                except FileExistsError:
                    raise _MovedAside(None, _windows_message(err), None, err) from None
                except OSError:
                    if attempt:
                        raise _MovedAside(None, _windows_message(err), None, err) from None
        raise ReplaceError(None, _windows_message(err), None, err)


def _windows_message(err):
    if err == _UNABLE_TO_REMOVE_REPLACED:
        return 'cannot remove the existing configuration during replace'
    if err == _UNABLE_TO_MOVE_REPLACEMENT:
        return 'cannot move the replacement into place'
    if err == _UNABLE_TO_MOVE_REPLACEMENT_2:
        return 'cannot finish replace (winerror 1177)'
    return f'cannot replace configuration (winerror {err})'


def _recover(path, original, backup, before, dacl, saved, captured):
    if backup.is_file():
        previous = backup.read_bytes()
        if previous != captured:
            raise ReplaceError('the backup changed during save')
        _require_bytes(path, saved)
        os.replace(backup, path)
        _require_bytes(path, previous)
        if previous != original:
            # This was another writer's version, including their permissions.
            return
    else:
        if captured != original:
            raise ReplaceError('the captured version is missing')
        with _staged(path, original) as tmp:
            if dacl is None:
                _apply_posix(tmp, before)
            else:
                _apply_dacl(tmp, dacl)
            _require_bytes(path, saved)
            os.replace(tmp, path)
        _require_bytes(path, original)
    if access_stamp(path) != before:
        raise ReplaceError('could not restore file access')


def _security_bytes(path, info):
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    get_security = advapi32.GetFileSecurityW
    get_security.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_security.restype = wintypes.BOOL
    needed = wintypes.DWORD(0)
    get_security(os.fspath(path), info, None, 0, ctypes.byref(needed))
    if needed.value <= 0:
        raise ReplaceError('cannot read the file DACL')
    buffer = ctypes.create_string_buffer(needed.value)
    if not get_security(os.fspath(path), info, buffer, needed.value, ctypes.byref(needed)):
        raise ReplaceError('cannot read the file DACL')
    return buffer.raw[:needed.value]


def _apply_dacl(path, blob):
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    set_security = advapi32.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    set_security.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(blob)
    if not set_security(os.fspath(path), _DACL, buffer):
        raise ReplaceError('cannot preserve the file DACL')


def _dacl_sddl(path):
    blob = _security_bytes(path, _DACL)
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    convert = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW
    convert.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(wintypes.DWORD),
    ]
    convert.restype = wintypes.BOOL
    rendered = ctypes.c_wchar_p()
    buffer = ctypes.create_string_buffer(blob)
    if not convert(buffer, 1, _DACL, ctypes.byref(rendered), None):
        raise ReplaceError('cannot read the file DACL')
    try:
        return _normalize_dacl(rendered.value or '')
    finally:
        ctypes.WinDLL('kernel32').LocalFree(rendered)


def _normalize_dacl(sddl):
    """Ignore the auto-inherited marker. The access entries themselves still have to match."""
    head, sep, tail = sddl.partition('(')
    return head.replace('AI', '') + sep + tail
