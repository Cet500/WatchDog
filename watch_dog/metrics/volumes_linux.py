"""Local Linux filesystems from the mount table, not from the path name alone.

Inode totals come from one statvfs of the mount point. Ext4 error counters are
read from sysfs. Nothing here writes, walks the tree, or runs fsck.
"""
from dataclasses import dataclass, replace
import errno
import os
from pathlib import Path
import shutil
import stat

from .config import MetricsConfigError, _volume_token
from .sources import VolumeCensus, VolumeInfo


NETWORK_FSTYPES = frozenset({
    'nfs', 'nfs4', 'cifs', 'smb3', 'smbfs', 'afs', 'ncpfs', 'coda', 'ceph',
    'glusterfs', '9p', 'fuse.sshfs', 'fuse.rclone', 'lustre', 'gpfs', 'ocfs2',
    'vboxsf', 'vmhgfs',
})
SERVICE_FSTYPES = frozenset({
    'proc', 'sysfs', 'devtmpfs', 'devpts', 'tmpfs', 'ramfs', 'squashfs',
    'cgroup', 'cgroup2', 'pstore', 'bpf', 'tracefs', 'debugfs', 'securityfs',
    'configfs', 'fusectl', 'mqueue', 'hugetlbfs', 'autofs', 'rpc_pipefs',
    'binfmt_misc', 'nsfs', 'fusectl',
})
LOCAL_FSTYPES = frozenset({
    'ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'f2fs', 'zfs', 'jfs', 'reiserfs',
    'nilfs2', 'udf', 'vfat', 'exfat', 'ntfs', 'ntfs3', 'bcachefs', 'erofs',
    'fuseblk', 'ufs', 'hfsplus', 'apfs',
})
CONTAINER_ROOT_FSTYPES = frozenset({'overlay', 'aufs'})


@dataclass(frozen=True)
class MountRecord:
    mount_point: str
    fstype: str
    source: str
    options: frozenset
    major: int | None = None
    minor: int | None = None
    fs_uuid: str | None = None
    free_bytes: int | None = None
    read_error: str | None = None
    mount_id: int | None = None
    parent_id: int | None = None
    sample: 'FilesystemSample | None' = None


@dataclass(frozen=True)
class FilesystemSample:
    """One mount's inode and ext4 facts. Unchecked fields are left off the series."""

    checked_inodes: bool = False
    inodes_total: int | None = None
    inodes_free: int | None = None
    inode_reason: str | None = None
    checked_ext4: bool = False
    ext4_errors: int | None = None
    ext4_first_error_time: int | None = None
    ext4_last_error_time: int | None = None
    ext4_errors_reason: str | None = None
    ext4_first_reason: str | None = None
    ext4_last_reason: str | None = None


def unescape_mount(value):
    out = []
    index = 0
    while index < len(value):
        if value[index] == '\\' and index + 3 < len(value) and value[index + 1:index + 4].isdigit():
            out.append(chr(int(value[index + 1:index + 4], 8)))
            index += 4
        else:
            out.append(value[index])
            index += 1
    return ''.join(out)


def parse_mountinfo(text):
    records = []
    for line in text.splitlines():
        if ' - ' not in line:
            continue
        left, right = line.split(' - ', 1)
        left_fields, right_fields = left.split(), right.split()
        if len(left_fields) < 6 or len(right_fields) < 2 or ':' not in left_fields[2]:
            continue
        major, minor = left_fields[2].split(':', 1)
        records.append(MountRecord(
            mount_point=unescape_mount(left_fields[4]),
            fstype=right_fields[0],
            source=unescape_mount(right_fields[1]),
            options=frozenset(left_fields[5].split(',')),
            major=int(major),
            minor=int(minor),
            mount_id=int(left_fields[0]),
            parent_id=int(left_fields[1]),
        ))
    return tuple(records)


def is_network(mount):
    fstype = mount.fstype.lower()
    if fstype in NETWORK_FSTYPES or fstype.startswith('fuse.ssh') or '_netdev' in mount.options:
        return True
    source = mount.source
    if source.startswith('//') or source.startswith('\\\\'):
        return True
    return ':/' in source and not source[1:3] == ':\\'


def is_local(mount):
    if is_network(mount):
        return False
    point = _point(mount.mount_point)
    if point == '/':
        return True
    fstype = mount.fstype.lower()
    if fstype in SERVICE_FSTYPES or fstype in CONTAINER_ROOT_FSTYPES:
        return False
    if fstype in LOCAL_FSTYPES:
        return True
    return mount.source.startswith('/dev/')


def mount_mode(options):
    """`rw` or `ro` from one mount's own flags. Both or neither is unknown."""
    flags = options or ()
    writable = 'rw' in flags
    readonly = 'ro' in flags
    if writable == readonly:
        return None
    return 'rw' if writable else 'ro'


def block_holder_name(major, minor, root=None):
    """Whole-disk kernel name for a major:minor node, or None when sysfs has no node.

    A partition resolves to its holder. The serial number is not read.
    """
    if isinstance(major, bool) or isinstance(minor, bool):
        return None
    if not isinstance(major, int) or not isinstance(minor, int):
        return None
    node = Path(root or '/sys/dev/block') / f'{major}:{minor}'
    try:
        if not node.exists():
            return None
        resolved = node.resolve()
        if (resolved / 'partition').is_file():
            name = resolved.parent.name
        else:
            name = resolved.name
    except OSError:
        return None
    if not name or name in {'block', 'dev'} or len(name) > 128:
        return None
    if any(char in name for char in '\x00\r\n/\\'):
        return None
    return name


def volume_id_for(mount, uuid):
    """Same identity the volume series uses. UUID wins over the device numbers."""
    if uuid:
        return f'fs:{uuid}', True
    if mount.major is not None and mount.minor is not None:
        return f'dev:{mount.major}:{mount.minor}', False
    return f'path:{mount.mount_point}', False


def is_volume_mount(mount, is_directory):
    """A local filesystem mounted on a directory. A bind of a single file is not a volume."""
    return is_local(mount) and is_directory


def classify_mounts(mounts, include):
    include_set = None if include is None else set(include)
    local = []
    excluded = []
    for mount in mounts:
        point = _point(mount.mount_point)
        current = replace(mount, mount_point=point)
        if is_local(current):
            local.append(current)
        elif include_set is not None and point in include_set:
            excluded.append(point)
    volumes = _group(local)
    if include_set is not None:
        volumes = tuple(volume for volume in volumes if include_set.intersection(volume.mount_points))
    return VolumeCensus(True, None, volumes, tuple(dict.fromkeys(excluded)))


def visible_mounts(mounts):
    """Mounts a path lookup can reach.

    A child on the same path covers its parent. A mount farther down that
    covered parent is hidden too: the lookup enters the covering mount, not
    the hidden branch. A mount whose parent is the covering mount stays visible.
    A mount whose parent id is its own id ends the ancestor chain.
    """
    normalized = tuple(replace(mount, mount_point=_point(mount.mount_point)) for mount in mounts)
    by_id = {}
    for mount in normalized:
        if mount.mount_id is not None:
            by_id.setdefault(mount.mount_id, mount)
    cover = {}
    for mount in normalized:
        parent = by_id.get(mount.parent_id)
        if (
            parent is not None
            and mount.mount_id is not None
            and parent.mount_id != mount.mount_id
            and parent.mount_point == mount.mount_point
        ):
            cover[parent.mount_id] = mount
    return tuple(mount for mount in normalized if _mount_reachable(mount, by_id, cover))


def mounts_to_probe(mounts, include):
    """Local mounts in a selected filesystem. Network and unselected mounts are not touched."""
    local = []
    for mount in mounts:
        current = replace(mount, mount_point=_point(mount.mount_point))
        if is_local(current):
            local.append(current)
    if include is None:
        return tuple(local)
    include_set = set(include)
    chosen = []
    for members in _members(local).values():
        points = {mount.mount_point for mount in members}
        if points & include_set:
            chosen.extend(members)
    return tuple(chosen)


def census_from_mounts(mounts, include, path_kind, free_bytes, uuid_for, facts=None):
    """Classify visible mounts and touch only selected local directories.

    `facts` reads inode and ext4 counters for one directory mount. A failure
    there stays on that mount. Network and unselected mounts are not passed to it.
    """
    normalized = tuple(replace(mount, mount_point=_point(mount.mount_point)) for mount in mounts)
    mounts = visible_mounts(normalized)
    probed = {(mount.mount_point, mount.major, mount.minor) for mount in mounts_to_probe(mounts, include)}
    filled = []
    for mount in mounts:
        point = _point(mount.mount_point)
        current = replace(mount, mount_point=point)
        if (point, current.major, current.minor) not in probed:
            if not is_local(current):
                filled.append(current)
            continue
        kind = path_kind(point)
        if kind == 'other':
            continue
        uuid = uuid_for(current.major, current.minor)
        if kind == 'unreadable':
            filled.append(replace(current, fs_uuid=uuid, read_error='unreadable'))
            continue
        free, error = free_bytes(point)
        sample = _facts_for(facts, current)
        filled.append(replace(current, fs_uuid=uuid, free_bytes=free, read_error=error, sample=sample))
    census = classify_mounts(filled, include)
    if include is None:
        return census
    visible_points = {mount.mount_point for mount in mounts}
    hidden = [
        mount.mount_point for mount in normalized
        if mount.mount_point in include and mount.mount_point not in visible_points]
    if not hidden:
        return census
    excluded = tuple(dict.fromkeys((*census.excluded, *hidden)))
    return VolumeCensus(True, None, census.volumes, excluded)


def census_linux(include):
    try:
        text = Path('/proc/self/mountinfo').read_text(encoding='utf-8')
    except OSError:
        return VolumeCensus(False, 'enumeration_failed', (), ())
    return census_from_mounts(
        parse_mountinfo(text), include, _path_kind, _free_bytes, _uuid_for, _facts)


def _mount_reachable(mount, by_id, cover):
    """True when no covered ancestor stands between this mount and the root.

    The mount that covers its parent replaces that parent and stays reachable.
    """
    if mount.mount_id is None:
        return True
    if mount.mount_id in cover:
        return False
    current = mount
    seen = set()
    while current.mount_id not in seen:
        seen.add(current.mount_id)
        if current.parent_id == current.mount_id:
            return True
        parent = by_id.get(current.parent_id)
        if parent is None:
            return True
        covering = cover.get(parent.mount_id)
        if covering is not None and covering.mount_id != current.mount_id:
            return False
        current = parent
    return False


def _point(path):
    try:
        return _volume_token(path)
    except MetricsConfigError:
        return path


def _members(mounts):
    groups = {}
    for mount in mounts:
        if mount.major is not None and mount.minor is not None:
            key = ('dev', mount.major, mount.minor)
        elif mount.fs_uuid:
            key = ('uuid', mount.fs_uuid)
        else:
            key = ('path', mount.mount_point)
        groups.setdefault(key, []).append(mount)
    return groups


def _group(mounts):
    groups = _members(mounts)
    order = list(groups)
    volumes = []
    for _key in order:
        members = groups[_key]
        points = tuple(dict.fromkeys(mount.mount_point for mount in members))
        display = '/' if '/' in points else sorted(points, key=lambda item: (len(item), item))[0]
        uuid = next((mount.fs_uuid for mount in members if mount.fs_uuid), None)
        anchor = next((mount for mount in members if mount.mount_point == display), members[0])
        target, stable = volume_id_for(anchor, uuid)
        readable = [mount for mount in members if mount.read_error is None and mount.free_bytes is not None]
        preferred = next((mount for mount in readable if mount.mount_point == display), None)
        chosen = preferred or (readable[0] if readable else None)
        if chosen is None:
            reason = next((mount.read_error for mount in members if mount.read_error), 'unreadable')
            free = None
        else:
            reason, free = None, int(chosen.free_bytes)
        modes = []
        seen_paths = set()
        for mount in members:
            if mount.mount_point in seen_paths:
                continue
            seen_paths.add(mount.mount_point)
            mode = mount_mode(mount.options)
            if mode is not None:
                modes.append((mount.mount_point, mode))
        inodes = _pick_inodes(members, chosen)
        ext4 = _pick_ext4(members)
        volumes.append(VolumeInfo(
            target, display, points, free, reason, stable,
            mount_modes=tuple(modes),
            inodes_total=inodes[0], inodes_free=inodes[1], inode_reason=inodes[2],
            inode_checked=inodes[3],
            ext4_errors=ext4[0], ext4_first_error_time=ext4[1], ext4_last_error_time=ext4[2],
            ext4_errors_reason=ext4[3], ext4_first_reason=ext4[4], ext4_last_reason=ext4[5],
            ext4_checked=ext4[6],
            holder=block_holder_name(anchor.major, anchor.minor)))
    return tuple(volumes)


def _uuid_for(major, minor):
    root = Path('/dev/disk/by-uuid')
    if major is None or minor is None or not root.is_dir():
        return None
    for entry in root.iterdir():
        try:
            device = entry.stat()
        except OSError:
            continue
        if os.major(device.st_rdev) == major and os.minor(device.st_rdev) == minor:
            return entry.name
    return None


def _path_kind(path):
    """`directory`, `other` (a file bind), or `unreadable` when stat itself fails."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return 'unreadable'
    if stat.S_ISDIR(mode):
        return 'directory'
    return 'other'


def _free_bytes(path):
    try:
        return shutil.disk_usage(path).free, None
    except OSError:
        return None, 'unreadable'


def _facts(mount):
    return sample_filesystem(mount, os.statvfs, _ext4_files)


def _facts_for(facts, mount):
    if facts is None:
        return None
    try:
        return facts(mount)
    except OSError as exc:
        return FilesystemSample(checked_inodes=True, inode_reason=_stat_reason(exc))
    except Exception:
        return FilesystemSample(checked_inodes=True, inode_reason='source_error')


def _ext4_files(mount):
    return read_ext4_files(mount.major, mount.minor, mount.fstype, os.readlink, _read_sysfs_text, os.path.isdir)


def _read_sysfs_text(path):
    return Path(path).read_text(encoding='ascii')


def sample_filesystem(mount, statvfs, ext4_files):
    """statvfs plus, for ext4 only, the sysfs error counter. No directory walk."""
    try:
        counted = inodes_from_statvfs(statvfs(mount.mount_point))
    except OSError as exc:
        counted = FilesystemSample(checked_inodes=True, inode_reason=_stat_reason(exc))
    ext4 = None
    if (mount.fstype or '').lower() == 'ext4' and ext4_files is not None:
        try:
            ext4 = ext4_files(mount)
        except OSError as exc:
            reason = _sysfs_reason(exc)
            ext4 = _ext4_gap(reason)
    return _merge_sample(counted, ext4)


def inodes_from_statvfs(stat_result):
    return inodes_from_counts(getattr(stat_result, 'f_files', None), getattr(stat_result, 'f_ffree', None))


def inodes_from_counts(files, free):
    """`files == 0` means the filesystem does not account inodes. That is not zero free."""
    if isinstance(files, bool) or not isinstance(files, int):
        return FilesystemSample(checked_inodes=True, inode_reason='invalid_reading')
    if files <= 0:
        return FilesystemSample(checked_inodes=True, inode_reason='unsupported')
    if isinstance(free, bool) or not isinstance(free, int) or free < 0 or free > files:
        return FilesystemSample(checked_inodes=True, inode_reason='invalid_reading')
    return FilesystemSample(checked_inodes=True, inodes_total=files, inodes_free=free)


def read_ext4_files(major, minor, fstype, read_link, read_text, is_dir):
    """Read errors_count and the two error times. Never writes and never calls fsck.

    A non-ext4 filesystem returns None so no series is created. A missing sysfs
    node is `unavailable`. Permission and a bad integer stay on that field only.
    """
    if (fstype or '').lower() != 'ext4':
        return None
    if major is None or minor is None:
        return _ext4_gap('unavailable')
    link_path = f'/sys/dev/block/{major}:{minor}'
    try:
        link = read_link(link_path)
    except OSError as exc:
        return _ext4_gap(_sysfs_reason(exc))
    name = _link_name(link)
    if name is None:
        return _ext4_gap('unavailable')
    base = f'/sys/fs/ext4/{name}'
    try:
        present = is_dir(base)
    except OSError as exc:
        return _ext4_gap(_sysfs_reason(exc))
    if not present:
        return _ext4_gap('unavailable')
    errors, errors_reason = _read_counter(read_text, f'{base}/errors_count')
    first, first_reason = _read_counter(read_text, f'{base}/first_error_time')
    last, last_reason = _read_counter(read_text, f'{base}/last_error_time')
    return FilesystemSample(
        checked_ext4=True,
        ext4_errors=errors, ext4_first_error_time=first, ext4_last_error_time=last,
        ext4_errors_reason=errors_reason, ext4_first_reason=first_reason,
        ext4_last_reason=last_reason)


def parse_sysfs_counter(text):
    """Unsigned integer as published by sysfs. Zero is a real reading."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or len(raw) > 20 or not raw.isascii() or not raw.isdigit():
        return None
    return int(raw)


def _read_counter(read_text, path):
    try:
        payload = read_text(path)
    except OSError as exc:
        return None, _sysfs_reason(exc)
    if isinstance(payload, bytes):
        payload = payload.decode('ascii', 'replace')
    value = parse_sysfs_counter(payload)
    if value is None:
        return None, 'source_error'
    return value, None


def _ext4_gap(reason):
    return FilesystemSample(
        checked_ext4=True,
        ext4_errors_reason=reason, ext4_first_reason=reason, ext4_last_reason=reason)


def _merge_sample(inodes, ext4):
    if ext4 is None:
        return inodes
    if inodes is None:
        return ext4
    return replace(
        inodes,
        checked_ext4=ext4.checked_ext4,
        ext4_errors=ext4.ext4_errors,
        ext4_first_error_time=ext4.ext4_first_error_time,
        ext4_last_error_time=ext4.ext4_last_error_time,
        ext4_errors_reason=ext4.ext4_errors_reason,
        ext4_first_reason=ext4.ext4_first_reason,
        ext4_last_reason=ext4.ext4_last_reason)


def _pick_inodes(members, chosen):
    def usable(mount):
        sample = mount.sample
        return (
            sample is not None and sample.checked_inodes and sample.inode_reason is None
            and sample.inodes_total is not None and sample.inodes_free is not None)

    picked = chosen if chosen is not None and usable(chosen) else next((mount for mount in members if usable(mount)), None)
    if picked is not None:
        sample = picked.sample
        return sample.inodes_total, sample.inodes_free, None, True
    checked = [mount.sample for mount in members if mount.sample is not None and mount.sample.checked_inodes]
    if not checked:
        return None, None, None, False
    return None, None, checked[0].inode_reason or 'unreadable', True


def _pick_ext4(members):
    checked = [mount.sample for mount in members if mount.sample is not None and mount.sample.checked_ext4]
    if not checked:
        return (None, None, None, None, None, None, False)

    def pick(value_name, reason_name):
        for sample in checked:
            value = getattr(sample, value_name)
            reason = getattr(sample, reason_name)
            if reason is None and value is not None:
                return value, None
        return None, getattr(checked[0], reason_name) or 'unavailable'

    errors, errors_reason = pick('ext4_errors', 'ext4_errors_reason')
    first, first_reason = pick('ext4_first_error_time', 'ext4_first_reason')
    last, last_reason = pick('ext4_last_error_time', 'ext4_last_reason')
    return errors, first, last, errors_reason, first_reason, last_reason, True


def _link_name(link):
    text = str(link).replace('\\', '/').rstrip('/')
    if not text:
        return None
    name = text.rsplit('/', 1)[-1]
    if not name or name in ('.', '..') or '/' in name:
        return None
    return name


def _stat_reason(exc):
    if getattr(exc, 'errno', None) in (errno.EACCES, errno.EPERM):
        return 'permission_denied'
    return 'unreadable'


def _sysfs_reason(exc):
    err = getattr(exc, 'errno', None)
    if err in (errno.EACCES, errno.EPERM):
        return 'permission_denied'
    if err in (errno.ENOENT, errno.ENOTDIR):
        return 'unavailable'
    return 'source_error'
