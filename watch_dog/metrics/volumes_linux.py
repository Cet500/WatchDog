"""Local Linux filesystems from the mount table, not from the path name alone."""
from dataclasses import dataclass, replace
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


def census_from_mounts(mounts, include, path_kind, free_bytes, uuid_for):
    """Classify visible mounts and touch only selected local directories."""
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
        filled.append(replace(current, fs_uuid=uuid, free_bytes=free, read_error=error))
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
    return census_from_mounts(parse_mountinfo(text), include, _path_kind, _free_bytes, _uuid_for)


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
    for key in order:
        members = groups[key]
        points = tuple(dict.fromkeys(mount.mount_point for mount in members))
        display = '/' if '/' in points else sorted(points, key=lambda item: (len(item), item))[0]
        uuid = next((mount.fs_uuid for mount in members if mount.fs_uuid), None)
        if uuid:
            target, stable = f'fs:{uuid}', True
        elif key[0] == 'dev':
            target, stable = f'dev:{key[1]}:{key[2]}', False
        else:
            target, stable = f'path:{display}', False
        readable = [mount for mount in members if mount.read_error is None and mount.free_bytes is not None]
        preferred = next((mount for mount in readable if mount.mount_point == display), None)
        chosen = preferred or (readable[0] if readable else None)
        if chosen is None:
            reason = next((mount.read_error for mount in members if mount.read_error), 'unreadable')
            free = None
        else:
            reason, free = None, int(chosen.free_bytes)
        volumes.append(VolumeInfo(target, display, points, free, reason, stable))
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
