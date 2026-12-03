"""Replace a configuration file without losing the previous version or its access."""

import ctypes
from ctypes import wintypes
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
    """The original file is still available; the replacement was not kept."""


def access_stamp(path):
    """Mode and owner on Linux, DACL string on Windows."""
    path = Path(path)
    if os.name == 'nt':
        return ('dacl', _dacl_sddl(path))
    info = path.stat()
    return ('posix', stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)


def replace_bytes(path, data):
    """Write `data` over `path`. On failure the original bytes remain reachable."""
    path = Path(path)
    original = path.read_bytes()
    before = access_stamp(path)
    dacl = _security_bytes(path, _DACL) if os.name == 'nt' else None
    parent = path.parent
    fd, raw_name = tempfile.mkstemp(prefix=PREFIX, dir=parent)
    tmp = Path(raw_name)
    backup = parent / f'{PREFIX}bak-{os.getpid()}-{uuid4().hex}'
    closed = False
    try:
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        closed = True
        _swap(tmp, path, backup)
        if dacl is not None:
            # ReplaceFileW marks the preserved ACL as inherited. Put the original DACL back.
            _apply_dacl(path, dacl)
        if access_stamp(path) != before:
            raise ReplaceError('file access was not preserved')
        if not os.access(path, os.R_OK | os.W_OK):
            raise ReplaceError('file is no longer accessible')
    except Exception as exc:
        _recover(path, original, backup)
        if isinstance(exc, ReplaceError):
            raise
        message = getattr(exc, 'strerror', None) or str(exc)
        raise ReplaceError(message) from None
    finally:
        if not closed:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        backup.unlink(missing_ok=True)


def _swap(tmp, path, backup):
    if os.name == 'nt':
        _replace_windows(path, tmp, backup)
        return
    _copy_posix(path, tmp)
    os.replace(tmp, path)


def _copy_posix(src, dst):
    info = src.stat()
    os.chmod(dst, stat.S_IMODE(info.st_mode))
    try:
        os.chown(dst, info.st_uid, info.st_gid)
    except PermissionError:
        current = dst.stat()
        if (current.st_uid, current.st_gid) != (info.st_uid, info.st_gid):
            raise ReplaceError('cannot preserve file owner') from None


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
        if err == _UNABLE_TO_MOVE_REPLACEMENT_2 and backup.exists() and not path.exists():
            os.replace(backup, path)
        raise ReplaceError(_windows_message(err))


def _windows_message(err):
    if err == _UNABLE_TO_REMOVE_REPLACED:
        return 'cannot remove the existing configuration during replace'
    if err == _UNABLE_TO_MOVE_REPLACEMENT:
        return 'cannot move the replacement into place'
    if err == _UNABLE_TO_MOVE_REPLACEMENT_2:
        return 'cannot finish replace; the previous file was restored'
    return f'cannot replace configuration (winerror {err})'


def _recover(path, original, backup):
    path = Path(path)
    try:
        current = path.read_bytes() if path.exists() else None
    except OSError:
        current = None
    if current == original:
        return
    try:
        if backup.exists():
            os.replace(backup, path)
            if path.read_bytes() == original:
                return
    except OSError:
        pass
    fd, raw_name = tempfile.mkstemp(prefix=PREFIX, dir=path.parent)
    try:
        os.write(fd, original)
        os.close(fd)
        fd = None
        os.replace(raw_name, path)
    finally:
        if fd is not None:
            os.close(fd)
        Path(raw_name).unlink(missing_ok=True)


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
