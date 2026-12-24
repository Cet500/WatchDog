"""Optional cgroup v2 io.stat collection for unambiguous systemd groups.

The file reports block I/O charged to one cgroup and its descendants.
It is not the same counter as /proc/<pid>/io. Partition rows and the
parent disk stay separate: summing them would count the same work twice.
A missing file, a denied read, a reused inode, or a decreased counter
is not stored as zero.
"""
from dataclasses import dataclass
from pathlib import Path
import re
import stat


_DEVICE = re.compile(r'^(\d+):(\d+)$')
_PAIR = re.compile(r'^([a-z]+)=(-?\d+)$')
_WANTED = ('rbytes', 'wbytes', 'rios', 'wios')
_SAFE_PLAIN = re.compile(r'^[A-Za-z0-9:_@.+_-]+$')
_ESCAPE = re.compile(r'\\x([0-9A-Fa-f]{2})')
# SQLite INTEGER is signed 64-bit. Kernel io.stat counters are unsigned 64-bit.
SQLITE_INT_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class DeviceCounters:
    device: str
    rbytes: int | None
    wbytes: int | None
    rios: int | None
    wios: int | None


@dataclass(frozen=True)
class CgroupIoReading:
    identity_key: str
    kind: str
    state: str
    detail: str | None = None
    inode: int | None = None
    control_group: str | None = None
    devices: tuple = ()


@dataclass(frozen=True)
class DeviceDelta:
    device: str
    rbytes: int | None
    rbytes_state: str
    wbytes: int | None
    wbytes_state: str
    rios: int | None
    rios_state: str
    wios: int | None
    wios_state: str
    rbytes_from: int | None = None
    rbytes_to: int | None = None
    wbytes_from: int | None = None
    wbytes_to: int | None = None
    rios_from: int | None = None
    rios_to: int | None = None
    wios_from: int | None = None
    wios_to: int | None = None


@dataclass(frozen=True)
class DeviceBaseline:
    inode: int | None = None
    rbytes: int | None = None
    wbytes: int | None = None
    rios: int | None = None
    wios: int | None = None
    rbytes_at: int | None = None
    wbytes_at: int | None = None
    rios_at: int | None = None
    wios_at: int | None = None


class SysfsCgroupIo:
    """Read io.stat under one cgroup v2 mount. Tests may point this at a fixture tree."""

    def __init__(self, root='/sys/fs/cgroup'):
        self.root = Path(root)

    def unified(self):
        controllers = self.root / 'cgroup.controllers'
        try:
            controllers.read_text(encoding='utf-8')
        except PermissionError:
            return 'permission_denied'
        except FileNotFoundError:
            return 'unsupported'
        except OSError:
            return 'unavailable'
        return 'ok'

    def read(self, control_group):
        hierarchy = self.unified()
        if hierarchy != 'ok':
            return hierarchy, None, None, ()
        directory = resolve_cgroup_dir(self.root, control_group)
        if directory is None:
            return 'unavailable', 'cgroup_path_invalid', None, ()
        try:
            info = directory.stat()
        except PermissionError:
            return 'permission_denied', None, None, ()
        except FileNotFoundError:
            return 'unavailable', 'cgroup_missing', None, ()
        except OSError:
            return 'unavailable', 'source_error', None, ()
        if not stat.S_ISDIR(info.st_mode):
            return 'unavailable', 'cgroup_missing', None, ()
        inode = sqlite_integer(int(info.st_ino))
        if inode is None:
            return 'source_error', 'inode_invalid', None, ()
        path = directory / 'io.stat'
        try:
            text = path.read_text(encoding='utf-8')
        except PermissionError:
            return 'permission_denied', None, inode, ()
        except FileNotFoundError:
            return 'unavailable', 'io_stat_missing', inode, ()
        except OSError:
            return 'unavailable', 'source_error', inode, ()
        parsed, detail = parse_io_stat(text)
        if parsed is None:
            return 'source_error', detail, inode, ()
        return 'ok', None, inode, parsed


def unescape_cgroup_part(part):
    """Decode systemd \\xHH escapes. Incomplete escapes stay rejected."""
    if not isinstance(part, str) or not part:
        return None
    decoded = []
    index = 0
    while index < len(part):
        if part[index] == '\\':
            match = _ESCAPE.match(part, index)
            if match is None:
                return None
            decoded.append(chr(int(match.group(1), 16)))
            index = match.end()
            continue
        decoded.append(part[index])
        index += 1
    return ''.join(decoded)


def _safe_cgroup_part(part):
    """Accept a systemd path segment, including escaped slice names such as \\x2d."""
    if part in {'.', '..'}:
        return False
    decoded = unescape_cgroup_part(part)
    if decoded is None or not decoded or decoded in {'.', '..'}:
        return False
    if any(character in decoded for character in '/\\\x00') or any(ord(character) < 32 for character in decoded):
        return False
    plain = _ESCAPE.sub('', part)
    return bool(plain == '' or _SAFE_PLAIN.fullmatch(plain))


def cgroup_path_parts(control_group):
    """Split a systemd ControlGroup into safe path parts, or return None."""
    if not isinstance(control_group, str):
        return None
    text = control_group.strip()
    if not text.startswith('/') or text == '/' or '//' in text or '\x00' in text:
        return None
    parts = text.split('/')[1:]
    if not parts or any(not _safe_cgroup_part(part) for part in parts):
        return None
    return tuple(parts)


def resolve_cgroup_dir(root, control_group):
    """Return the directory for a systemd ControlGroup, or None when the path is unsafe."""
    parts = cgroup_path_parts(control_group)
    if parts is None:
        return None
    root = Path(root)
    target = root.joinpath(*parts)
    try:
        resolved_root = root.resolve()
        resolved = target.resolve()
    except OSError:
        return target
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None
    return target


def parse_io_stat(text):
    """Parse io.stat. A duplicate device or a broken line is an error, not a partial sum."""
    devices = []
    seen = set()
    for raw in (text or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        match = _DEVICE.fullmatch(parts[0]) if parts else None
        if match is None:
            return None, 'io_stat_invalid'
        device = f'{int(match.group(1))}:{int(match.group(2))}'
        if device in seen:
            return None, 'io_stat_duplicate_device'
        seen.add(device)
        values = {name: None for name in _WANTED}
        for token in parts[1:]:
            pair = _PAIR.fullmatch(token)
            if pair is None:
                return None, 'io_stat_invalid'
            name, number = pair.group(1), int(pair.group(2))
            if name not in values:
                continue
            if number < 0 or number > SQLITE_INT_MAX:
                return None, 'io_stat_invalid'
            values[name] = number
        devices.append(DeviceCounters(
            device, values['rbytes'], values['wbytes'], values['rios'], values['wios']))
    devices.sort(key=lambda item: tuple(int(part) for part in item.device.split(':')))
    return tuple(devices), None


def unified_cgroup_path(text):
    """Return the v2 path from /proc/<pid>/cgroup, or None when the hierarchy is not unified."""
    found = None
    for line in (text or '').splitlines():
        if line.startswith('0::'):
            path = line[3:].strip() or '/'
            if found is not None and found != path:
                return None
            found = path
        elif line.strip():
            return None
    return found


def unit_cgroup_path(member_path, unit):
    if not member_path or not unit:
        return None
    parts = [part for part in member_path.split('/') if part]
    index = next(
        (offset for offset, part in enumerate(parts)
         if part == unit or unescape_cgroup_part(part) == unit),
        None)
    if index is None:
        return None
    return '/' + '/'.join(parts[:index + 1])


def systemd_unit_of(draft):
    if draft is None or ':systemd:' not in (draft.identity_key or ''):
        return None
    marker = ':systemd:'
    rest = draft.identity_key.split(marker, 1)[1]
    unit, _sep, _token = rest.rpartition(':')
    return unit or None


def member_control_group(draft, processes, host_id):
    """The unit cgroup shared by confirmed members, or None when membership disagrees."""
    from .sources import process_identity
    facts = {process_identity(host_id, fact): fact for fact in processes}
    unit = systemd_unit_of(draft)
    paths = set()
    for key in draft.member_keys:
        fact = facts.get(key)
        if fact is None:
            return None
        unified = unified_cgroup_path(fact.cgroup)
        path = unit_cgroup_path(unified, unit)
        if path is None:
            return None
        if unified != path and not unified.startswith(path + '/'):
            return None
        paths.add(path)
    if len(paths) != 1:
        return None
    return paths.pop()


def safe_control_group(value):
    parts = cgroup_path_parts(value)
    if parts is None:
        return None
    return '/' + '/'.join(parts)


def collect_cgroup_io(groups, processes, *, host_id, platform, enabled, control_groups=None,
                      source=None, cgroup_complete=True, service_state='ok'):
    """Read io.stat once per unambiguous systemd group. Other groups stay uncollected.

    A confirmed systemd generation may use that unit's ControlGroup even when a
    foreign process cgroup was unreadable or MainPID was not confirmed. Those
    holes make membership incomplete, but they do not unconfirm this unit's
    path. Inferring a path from members still requires a complete cgroup scan
    and a successful service lookup: an unread process could belong here, and
    an unconfirmed generation must not inherit another unit's I/O.
    """
    if not enabled:
        return ()
    if platform != 'linux':
        return tuple(
            CgroupIoReading(draft.identity_key, draft.kind, 'unsupported', 'not_linux')
            for draft in groups if systemd_unit_of(draft))
    source = source if source is not None else SysfsCgroupIo()
    control_groups = control_groups or {}
    planned = []
    owners = {}
    for draft in groups:
        unit = systemd_unit_of(draft)
        if unit is None:
            continue
        reported = safe_control_group(control_groups.get(unit))
        if unit in control_groups and reported is None:
            # Infer only when systemd omitted the path, never after invalid input.
            planned.append((draft, None, 'unavailable', 'cgroup_unconfirmed'))
            continue
        inferred = None
        if reported is None:
            if service_state != 'ok' or not cgroup_complete:
                planned.append((draft, None, 'unavailable', 'membership_unconfirmed'))
                continue
            if draft.member_keys:
                inferred = safe_control_group(member_control_group(draft, processes, host_id))
        path = reported or inferred
        if path is None:
            planned.append((draft, None, 'unavailable', 'cgroup_unconfirmed'))
            continue
        owners.setdefault(path, []).append(draft.identity_key)
        planned.append((draft, path, None, None))
    readings = []
    cache = {}
    for draft, path, state, detail in planned:
        if state is not None:
            readings.append(CgroupIoReading(draft.identity_key, draft.kind, state, detail))
            continue
        if len(owners.get(path, ())) != 1:
            readings.append(CgroupIoReading(
                draft.identity_key, draft.kind, 'unavailable', 'cgroup_shared', path))
            continue
        if path not in cache:
            cache[path] = source.read(path)
        status, reason, inode, devices = cache[path]
        readings.append(CgroupIoReading(
            draft.identity_key, draft.kind, status, reason, inode, path, devices))
    return tuple(readings)


def sqlite_integer(value):
    """Return value when SQLite can store it as INTEGER, otherwise None."""
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > SQLITE_INT_MAX:
        return None
    return value


def same_cgroup_generation(previous_inode, inode):
    """Keep a device baseline unless both inodes are known and differ."""
    if previous_inode is None or inode is None:
        return True
    return previous_inode == inode


def fold_device(previous, current, now, inode, previous_inode):
    """Delta one device. Inode change or a decreased counter starts a new baseline."""
    previous = previous or DeviceBaseline()
    reset = not same_cgroup_generation(previous_inode, inode)
    fields = {}
    baselines = {}
    for name in _WANTED:
        old = None if reset else getattr(previous, name)
        old_at = None if reset else getattr(previous, name + '_at')
        new = None if current is None else getattr(current, name)
        delta, state, stored, stored_at, start, end = _direction(old, old_at, new, now)
        fields[name] = (delta, state, start, end)
        baselines[name] = stored
        baselines[name + '_at'] = stored_at
    snapshot = DeviceBaseline(
        inode if inode is not None else previous.inode,
        baselines['rbytes'], baselines['wbytes'], baselines['rios'], baselines['wios'],
        baselines['rbytes_at'], baselines['wbytes_at'], baselines['rios_at'], baselines['wios_at'])
    delta = DeviceDelta(
        current.device if current is not None else '',
        fields['rbytes'][0], fields['rbytes'][1],
        fields['wbytes'][0], fields['wbytes'][1],
        fields['rios'][0], fields['rios'][1],
        fields['wios'][0], fields['wios'][1],
        fields['rbytes'][2], fields['rbytes'][3],
        fields['wbytes'][2], fields['wbytes'][3],
        fields['rios'][2], fields['rios'][3],
        fields['wios'][2], fields['wios'][3])
    return delta, snapshot


def fold_cgroup_io(previous_by_device, reading, now):
    """Fold one successful reading. A failed reading keeps the previous baselines.

    Each device compares against its own DeviceBaseline.inode. A device that
    disappeared stays only while that inode still matches. An empty successful
    reading with a new inode drops the previous generation.
    """
    previous_by_device = previous_by_device or {}
    if reading.state != 'ok':
        return (), previous_by_device
    current = {item.device: item for item in reading.devices}
    saved = {
        device: baseline
        for device, baseline in previous_by_device.items()
        if same_cgroup_generation(baseline.inode, reading.inode)
    }
    deltas = []
    for device, counters in current.items():
        previous = previous_by_device.get(device)
        previous_inode = None if previous is None else previous.inode
        delta, snapshot = fold_device(
            previous, counters, now, reading.inode, previous_inode)
        deltas.append(delta)
        saved[device] = snapshot
    return tuple(deltas), saved


def _direction(old, old_at, new, now):
    """One counter. A missing reading keeps the previous baseline and does not move its clock."""
    if new is None or sqlite_integer(new) is None:
        return None, 'unavailable', old, old_at, None, None
    if old is None or old_at is None or now <= old_at or new < old:
        return None, 'gap', new, now, None, None
    return new - old, 'ok', new, now, old_at, now


def default_source():
    return SysfsCgroupIo()
