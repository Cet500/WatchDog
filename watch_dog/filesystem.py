"""Core filesystem checks. They read the mount table, statvfs and ext4 sysfs.

They do not open the metrics database, write a probe file, walk a tree for
inodes, or run fsck. `rw` is a mount flag, not proof of a successful fsync
or of this process's write permission.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re

from .model import ProbeResult


_BASELINE = re.compile(r'ext4_base=(\d+)\|([^;|]+)')
_FAIL_ORDER = ('volume_mismatch', 'not_mounted', 'read_only', 'ext4_errors_increased')
_UNKNOWN_ORDER = (
    'enumeration_failed', 'permission_denied', 'mode_unknown', 'inodes_unsupported',
    'ext4_unsupported', 'inodes_unavailable', 'ext4_unavailable', 'source_error',
    'invalid_reading', 'unreadable', 'unavailable',
)


@dataclass(frozen=True)
class MountView:
    mount_point: str
    volume_id: str
    mode: str | None
    fstype: str = ''
    major: int | None = None
    minor: int | None = None


def parse_ext4_baseline(detail):
    """Previous `(count, volume_id)` carried in the journal detail, if any."""
    if not isinstance(detail, str) or not detail:
        return None
    match = _BASELINE.search(detail)
    if match is None:
        return None
    return int(match.group(1)), match.group(2)


def covering_mount(mounts, path):
    """The visible mount a lookup of `path` enters. The longest point wins.

    A directory that still exists after unmount is not evidence of the old
    volume: only the mount table is consulted.
    """
    if not mounts or not path:
        return None
    best = None
    best_len = -1
    for mount in mounts:
        point = mount.mount_point
        if not _covers(point, path):
            continue
        length = len(point)
        if length > best_len:
            best = mount
            best_len = length
    return best


def assess_filesystem(options, mounts, sample, baseline, sample_for=None):
    """Apply only the conditions present in `options`. No risk score."""
    path = options.get('path') or ''
    if mounts is None:
        return ProbeResult('unknown', 'enumeration_failed', 'mount table is not available')
    mount = covering_mount(mounts, path)
    if mount is None:
        return ProbeResult('fail', 'not_mounted', f'path={path}')
    if sample is None and sample_for is not None:
        try:
            sample = sample_for(mount)
        except OSError:
            from .metrics.volumes_linux import FilesystemSample
            sample = FilesystemSample(checked_inodes=True, inode_reason='unreadable')
    findings = []
    expected = options.get('volume')
    if expected is not None and mount.volume_id != expected:
        findings.append(('fail', 'volume_mismatch'))
    if options.get('require_rw') is True and not any(item[1] == 'volume_mismatch' for item in findings):
        if mount.mode == 'rw':
            pass
        elif mount.mode == 'ro':
            findings.append(('fail', 'read_only'))
        else:
            findings.append(('unknown', 'mode_unknown'))
    ext4_token = None
    ext4_ok = None
    mismatched = any(item[1] == 'volume_mismatch' for item in findings)
    if options.get('ext4_errors') is True and not mismatched:
        ext4_status, ext4_reason, ext4_token = _ext4_finding(mount, sample, baseline)
        if ext4_status == 'ok':
            ext4_ok = ext4_reason
        else:
            findings.append((ext4_status, ext4_reason))
    if 'min_free_inodes' in options and not mismatched:
        inode_status, inode_reason = _inode_finding(sample, options['min_free_inodes'])
        if inode_status != 'ok':
            findings.append((inode_status, inode_reason))
    if options.get('ext4_errors') is True and ext4_token is None:
        ext4_token = _ext4_token(mount, sample, baseline)
    status, reason = _choose(findings, ext4_ok)
    return ProbeResult(status, reason, _detail(path, mount, sample, ext4_token))


def probe_filesystem(options, baseline_text=None, *, mounts=None, sample=None, sample_for=None):
    """Live check unless the caller supplies the mount table and the sample."""
    if mounts is None:
        try:
            mounts = read_live_mounts()
        except OSError:
            return ProbeResult('unknown', 'enumeration_failed', 'mount table is not available')
    if sample is None and sample_for is None:
        sample_for = live_sample
    return assess_filesystem(
        options, mounts, sample, parse_ext4_baseline(baseline_text), sample_for)


def read_live_mounts():
    if os.name == 'nt':
        from .metrics.volumes_windows import DriveRecord, drive_volume_id, _enumerate_drives, _read_only
        import ctypes
        drives = _enumerate_drives()
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        views = []
        for drive in drives:
            path = f'{drive.letter.upper()}:\\'
            try:
                flag = _read_only(kernel, path)
            except OSError:
                flag = None
            mode = None if flag is None else ('ro' if flag else 'rw')
            ident, _stable = drive_volume_id(DriveRecord(drive.letter, drive.drive_type, drive.volume_guid))
            views.append(MountView(path, ident, mode, '', None, None))
        return tuple(views)
    from .metrics.volumes_linux import mount_mode, parse_mountinfo, visible_mounts, volume_id_for, _uuid_for
    text = Path('/proc/self/mountinfo').read_text(encoding='utf-8')
    views = []
    for mount in visible_mounts(parse_mountinfo(text)):
        uuid = None
        try:
            uuid = _uuid_for(mount.major, mount.minor)
        except OSError:
            uuid = None
        ident, _stable = volume_id_for(mount, uuid)
        views.append(MountView(
            mount.mount_point, ident, mount_mode(mount.options), mount.fstype or '',
            mount.major, mount.minor))
    return tuple(views)


def live_sample(mount):
    from .metrics.volumes_linux import FilesystemSample, MountRecord, read_ext4_files, sample_filesystem, _read_sysfs_text
    if not hasattr(os, 'statvfs'):
        return FilesystemSample(checked_inodes=True, inode_reason='unsupported')
    record = MountRecord(
        mount.mount_point, mount.fstype or '', '', frozenset(), mount.major, mount.minor)

    def ext4_files(current):
        return read_ext4_files(
            current.major, current.minor, current.fstype, os.readlink, _read_sysfs_text, os.path.isdir)

    return sample_filesystem(record, os.statvfs, ext4_files)


def _covers(mount_point, path):
    if mount_point == path:
        return True
    if len(mount_point) >= 2 and mount_point[1] == ':':
        root = mount_point if mount_point.endswith('\\') else mount_point + '\\'
        return path.upper().startswith(root.upper())
    prefix = mount_point.rstrip('/')
    if prefix == '':
        return path.startswith('/')
    return path.startswith(prefix + '/')


def _inode_finding(sample, minimum):
    if sample is None or not sample.checked_inodes:
        return 'unknown', 'inodes_unavailable'
    if sample.inode_reason == 'unsupported':
        return 'unknown', 'inodes_unsupported'
    if sample.inode_reason == 'permission_denied':
        return 'unknown', 'permission_denied'
    if sample.inode_reason:
        reason = sample.inode_reason if sample.inode_reason in _UNKNOWN_ORDER else 'unreadable'
        return 'unknown', reason
    if sample.inodes_free is None:
        return 'unknown', 'inodes_unavailable'
    if sample.inodes_free < minimum:
        return 'warn', 'inodes_low'
    return 'ok', 'filesystem_ok'


def _ext4_finding(mount, sample, baseline):
    """Growth against the baseline for this volume. A stable count is not an event.

    The first sample, a lower count, and a different volume all set a new
    baseline and do not fail. The old volume's count is not compared.
    """
    fstype = (mount.fstype or '').lower()
    previous = f'ext4_base={baseline[0]}|{baseline[1]}' if baseline else None
    if fstype != 'ext4':
        return 'unknown', 'ext4_unsupported', previous
    if sample is None or not sample.checked_ext4:
        return 'unknown', 'ext4_unavailable', previous
    reason = sample.ext4_errors_reason
    if reason or sample.ext4_errors is None:
        mapped = reason if reason in ('permission_denied', 'source_error') else 'ext4_unavailable'
        return 'unknown', mapped, previous
    count = int(sample.ext4_errors)
    token = f'ext4_base={count}|{mount.volume_id}'
    if baseline is None or baseline[1] != mount.volume_id or count < baseline[0]:
        return 'ok', 'ext4_baseline', token
    if count == baseline[0]:
        return 'ok', 'ext4_stable', token
    return 'fail', 'ext4_errors_increased', token


def _ext4_token(mount, sample, baseline):
    if (
        sample is not None and sample.checked_ext4 and sample.ext4_errors_reason is None
        and sample.ext4_errors is not None
    ):
        return f'ext4_base={int(sample.ext4_errors)}|{mount.volume_id}'
    if baseline is not None:
        return f'ext4_base={baseline[0]}|{baseline[1]}'
    return None


def _choose(findings, ext4_ok):
    if not findings:
        return 'ok', ext4_ok or 'filesystem_ok'
    fails = [reason for status, reason in findings if status == 'fail']
    if fails:
        for reason in _FAIL_ORDER:
            if reason in fails:
                return 'fail', reason
        return 'fail', fails[0]
    unknowns = [reason for status, reason in findings if status == 'unknown']
    if unknowns:
        for reason in _UNKNOWN_ORDER:
            if reason in unknowns:
                return 'unknown', reason
        return 'unknown', unknowns[0]
    warns = [reason for status, reason in findings if status == 'warn']
    if 'inodes_low' in warns:
        return 'warn', 'inodes_low'
    return 'warn', warns[0]


def _detail(path, mount, sample, ext4_token):
    parts = [f'path={path}', f'volume={mount.volume_id}']
    if mount.mode:
        parts.append(f'mode={mount.mode}')
    if sample is not None and sample.checked_inodes and sample.inode_reason is None and sample.inodes_free is not None:
        parts.append(f'free_inodes={int(sample.inodes_free)}')
    if ext4_token:
        parts.append(ext4_token)
    return ';'.join(parts)
