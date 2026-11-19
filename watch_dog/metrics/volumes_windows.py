"""Local Windows volumes with drive letters. Network drives are never selected."""
from dataclasses import dataclass
import ctypes
import os
import re

from .sources import VolumeCensus, VolumeInfo


LOCAL_DRIVE_TYPES = frozenset({'fixed', 'removable'})
_DRIVE_TYPE_NAMES = {2: 'removable', 3: 'fixed', 4: 'remote', 5: 'cdrom', 6: 'ramdisk'}
_GUID = re.compile(r'\{([0-9A-Fa-f-]+)\}')


@dataclass(frozen=True)
class DriveRecord:
    letter: str
    drive_type: str
    volume_guid: str | None = None
    free_bytes: int | None = None
    read_error: str | None = None


def classify_drives(drives, include):
    include_set = None if include is None else set(include)
    local = []
    excluded = []
    for drive in drives:
        path = f'{drive.letter.upper()}:\\'
        if drive.drive_type in LOCAL_DRIVE_TYPES:
            local.append(drive)
        elif include_set is not None and path in include_set:
            excluded.append(path)
    volumes = _group(local)
    if include_set is not None:
        volumes = tuple(volume for volume in volumes if include_set.intersection(volume.mount_points))
    return VolumeCensus(True, None, volumes, tuple(dict.fromkeys(excluded)))


def drives_to_measure(drives, include):
    """Local drives in a selected volume. Remote drives and other volumes are not stated."""
    local = [drive for drive in drives if drive.drive_type in LOCAL_DRIVE_TYPES]
    if include is None:
        return tuple(local)
    include_set = set(include)
    chosen = []
    for members in _buckets(local).values():
        paths = {f'{drive.letter.upper()}:\\' for drive in members}
        if paths & include_set:
            chosen.extend(members)
    return tuple(chosen)


def census_from_drives(drives, include, free_bytes):
    """Fill free space only for `drives_to_measure`, then classify."""
    chosen = {(drive.letter.upper(), drive.volume_guid) for drive in drives_to_measure(drives, include)}
    filled = []
    for drive in drives:
        if drive.drive_type not in LOCAL_DRIVE_TYPES:
            filled.append(drive)
            continue
        if (drive.letter.upper(), drive.volume_guid) not in chosen:
            continue
        free, error = free_bytes(f'{drive.letter.upper()}:\\')
        filled.append(DriveRecord(drive.letter, drive.drive_type, drive.volume_guid, free, error))
    return classify_drives(filled, include)


def census_windows(include):
    if os.name != 'nt':
        return VolumeCensus(False, 'enumeration_failed', (), ())
    try:
        drives = _enumerate_drives()
    except OSError:
        return VolumeCensus(False, 'enumeration_failed', (), ())
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    return census_from_drives(drives, include, lambda path: _free_bytes(kernel, path))


def _buckets(drives):
    buckets = {}
    for drive in drives:
        key = ('vol', drive.volume_guid) if drive.volume_guid else ('letter', drive.letter.upper())
        buckets.setdefault(key, []).append(drive)
    return buckets


def _group(drives):
    buckets = _buckets(drives)
    volumes = []
    for key in buckets:
        members = buckets[key]
        paths = tuple(dict.fromkeys(f'{drive.letter.upper()}:\\' for drive in members))
        display = paths[0]
        if key[0] == 'vol':
            target, stable = f'vol:{key[1]}', True
        else:
            target, stable = f'letter:{key[1]}', False
        readable = [drive for drive in members if drive.read_error is None and drive.free_bytes is not None]
        if not readable:
            reason = next((drive.read_error for drive in members if drive.read_error), 'unreadable')
            volumes.append(VolumeInfo(target, display, paths, None, reason, stable))
        else:
            volumes.append(VolumeInfo(target, display, paths, int(readable[0].free_bytes), None, stable))
    return tuple(volumes)


def _enumerate_drives():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    buffer = ctypes.create_unicode_buffer(1024)
    length = kernel.GetLogicalDriveStringsW(len(buffer), buffer)
    if length == 0 or length > len(buffer):
        raise OSError('drive strings unavailable')
    records = []
    for raw in buffer[:length].split('\x00'):
        if len(raw) < 2 or raw[1] != ':':
            continue
        letter = raw[0].upper()
        path = f'{letter}:\\'
        kind = _DRIVE_TYPE_NAMES.get(kernel.GetDriveTypeW(path), 'unknown')
        guid = _volume_guid(kernel, path) if kind in LOCAL_DRIVE_TYPES else None
        records.append(DriveRecord(letter, kind, guid))
    return tuple(records)


def _volume_guid(kernel, path):
    name = ctypes.create_unicode_buffer(128)
    if not kernel.GetVolumeNameForVolumeMountPointW(path, name, len(name)):
        return None
    match = _GUID.search(name.value)
    return match.group(1).lower() if match else None


def _free_bytes(kernel, path):
    free = ctypes.c_ulonglong()
    total = ctypes.c_ulonglong()
    caller = ctypes.c_ulonglong()
    if not kernel.GetDiskFreeSpaceExW(path, ctypes.byref(caller), ctypes.byref(total), ctypes.byref(free)):
        return None, 'unreadable'
    return int(free.value), None
