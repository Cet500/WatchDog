"""OS readings for disk, swap activity, network, cores, temperature, SMART and PSI.

Cores use ``cpu_times`` and their own baseline. That stays independent of the
aggregate ``cpu_percent`` primer in the host reader.
"""
from collections import Counter
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys

from .rates import (
    CoreBook, RateBook, core_observations, disk_observations, is_loopback, network_observations,
    parse_diskstats, scan_devices, smart_points, split_cpu_time, swap_observations,
    temperature_observations,
)
from .pressure import read_pressure
from .sources import Observation

_SMART_LIMIT = 32
_SYS_NETWORK = Path('/sys/class/net')
_SYS_BLOCK = Path('/sys/class/block')
_COUNTER_PREFIX = {'disk': 'disk:', 'network': 'nic:'}
_OPEN_DENIED = re.compile(
    r'^smartctl open device: [^\r\n]+ failed: (permission denied|operation not permitted|access is denied)\.?$',
    re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class CounterPoll:
    observations: tuple[Observation, ...]
    targets: dict[str, bool]
    devices: tuple = ()
    sampled_wall: float | None = None
    sampled_mono: float | None = None


@dataclass(frozen=True)
class DiskCapture:
    """Counters and stamps from one disk read. The rate book is still unchanged."""

    devices: tuple
    selected: tuple
    rate_at: float
    targets: dict[str, bool]
    sightings: tuple
    sampled_wall: float | None = None
    sampled_mono: float | None = None


@dataclass(frozen=True)
class SmartPoll:
    observations: tuple[Observation, ...]
    targets: frozenset[str] | None


class _SmartOpenDenied(OSError):
    pass


class ExtendedSources:
    def __init__(self, clock=None):
        self._rates = RateBook()
        self._disk_rates = RateBook()
        self._cores = CoreBook()
        self._clock = clock
        self._sample_live_rates = False
        self._disk_hold = None

    def bind_clock(self, clock):
        """Use the collector clock for disk, network and swap sample stamps."""
        self._clock = clock
        self._sample_live_rates = clock is not None

    def hold_cores_window(self):
        """Remember the cores baseline before a sample that may fail to store."""
        return self._cores.hold()

    def rewind_cores_window(self, held):
        """Restore the cores baseline when that sample was not stored."""
        self._cores.restore(held)

    def read(self, group, config, at):
        if group in _COUNTER_PREFIX:
            return self.read_counters(group, config, at).observations
        if group == 'swap_activity':
            counters = _swap_counters()
            if counters is None:
                return ()
            sin, sout = counters
            rate_at, _, _ = self._rate_stamps(at)
            return swap_observations(self._rates, sin, sout, rate_at)
        if group == 'cores':
            return core_observations(self._cores, _core_samples())
        if group == 'temperature':
            return temperature_observations(_temperatures(), include_missing=True)
        if group == 'smart':
            return self.read_smart().observations
        if group == 'pressure':
            return read_pressure()
        raise KeyError(group)

    def read_smart(self):
        return _poll_smart(_smartctl)

    def read_counters(self, group, config, at):
        prefix = _COUNTER_PREFIX[group]
        try:
            if group == 'disk':
                return self.observe_disk(self.capture_disk(config, at))
            devices = _network_devices()
            rate_at, sample_wall, sample_mono = self._rate_stamps(at)
            links = _linux_links()
            selected = _select(devices, config.network_include, lambda name: (
                is_loopback(name) or _link_kind(links.get(name, {})) == 'veth'))
            # The census already applied the include rules, including loopback overrides.
            points = network_observations(self._rates, selected, rate_at, tuple(name for name, _ in selected))
            points += _network_summaries(points, config, devices, links)
        except Exception:
            (self._disk_rates if group == 'disk' else self._rates).drop_absent(prefix, ())
            raise
        active = {item[0] for item in selected}
        return CounterPoll(
            points, {name: name in active for name, _ in devices}, (),
            sample_wall, sample_mono)

    def capture_disk(self, config, at):
        """Read disk counters and stamp the sample. Do not touch the rate book.

        The collector uses this so a hung read can choose the slot after the
        counters arrive. A skipped or rolled-back slot then leaves the previous
        baseline in place. A failed read also leaves the book unchanged until
        the runner knows whether that slot will be stored.
        """
        stamped = {}

        def stamp():
            rate_at, sample_wall, sample_mono = self._disk_stamps(at)
            stamped['rate_at'] = rate_at
            stamped['sample_wall'] = sample_wall
            stamped['sample_mono'] = sample_mono

        devices = _disk_devices(stamp)
        if 'rate_at' not in stamped:
            stamp()
        selected = _select(devices, config.disk_include, _is_loop_disk)
        if sys.platform == 'linux':
            selected = _label_disks(selected)
        active = {item[0] for item in selected}
        return DiskCapture(
            tuple(devices), tuple(selected), stamped['rate_at'],
            {name: name in active for name, _ in devices},
            _disk_sightings(selected),
            stamped['sample_wall'], stamped['sample_mono'])

    def observe_disk(self, capture):
        """Turn a captured disk sample into rates. Call only for a slot that will be stored."""
        try:
            points = disk_observations(self._disk_rates, capture.selected, capture.rate_at)
        except Exception:
            self._disk_rates.drop_absent('disk:', ())
            raise
        return CounterPoll(
            points, capture.targets, capture.sightings,
            capture.sampled_wall, capture.sampled_mono)

    def reset_disk_rates(self):
        """Drop disk baselines after a failed read that will be stored as source_error."""
        self._disk_rates.drop_absent('disk:', ())

    def begin_disk_slot(self, cursor, slot):
        """Undo an unpublished sample before observing the next slot.

        The SQLite cursor advances only after commit, including batch fallback.
        Keep network and swap baselines independent of disk retries.
        """
        if self._disk_hold is not None:
            previous_slot, state = self._disk_hold
            if cursor is None or cursor < previous_slot:
                self._disk_rates.restore(state)
        self._disk_hold = (slot, self._disk_rates.snapshot())

    def _rate_stamps(self, at):
        # Direct callers supply their own time axis. The scheduler binds its
        # clock explicitly for elapsed time between the actual counter reads.
        return self._disk_stamps(at) if self._sample_live_rates else (at, None, None)

    def _disk_stamps(self, at):
        """Monotonic elapsed and wall time at the disk counter read.

        Without a clock the caller stamp ``at`` stays in charge, so existing
        ``read_counters(..., at)`` tests keep the same pairs. A bound clock
        replaces that stamp: wall may have aged during an earlier commit.
        A failed or non-finite clock sample is unknown, not a guessed gap.
        """
        clock = self._clock
        if clock is None:
            return at, None, None
        try:
            mono = float(clock.monotonic())
            wall = float(clock.wall())
        except Exception as exc:
            raise OSError('disk sample time is unavailable') from exc
        if not math.isfinite(mono) or not math.isfinite(wall):
            raise OSError('disk sample time is unavailable')
        return mono, wall, mono


def _select(devices, include, default_excluded):
    if include is None:
        return [(name, counters) for name, counters in devices if not default_excluded(name)]
    wanted = {name.casefold() for name in include}
    return [(name, counters) for name, counters in devices if name.casefold() in wanted]


def _is_loop_disk(name):
    if sys.platform != 'linux':
        return False
    path = _SYS_BLOCK / name
    try:
        return (path / 'loop').is_dir() or (
            (path / 'partition').is_file() and (path.resolve().parent / 'loop').is_dir())
    except OSError:
        return False


def _linux_links():
    if sys.platform != 'linux':
        return {}
    try:
        result = subprocess.run(
            ['ip', '-json', '-details', 'link', 'show'], check=False,
            capture_output=True, text=True, timeout=0.5)
        links = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    if not isinstance(links, list):
        return {}
    return {item['ifname']: item for item in links
            if isinstance(item, dict) and isinstance(item.get('ifname'), str)}


def _link_kind(link):
    info = link.get('linkinfo')
    return info.get('info_kind') if isinstance(info, dict) else None


def _network_summaries(points, config, devices, links):
    names = {name.casefold(): name for name, _ in devices}
    # An enslaved physical port sees the same traffic as its logical device.
    # Only standalone physical interfaces are eligible for automatic totals.
    external = config.network_external
    if external is None and sys.platform == 'linux':
        external = _external_members(config.network_include, links)
    by_key = {(point.metric, point.display_path): point for point in points}
    observations = []
    for group, label, configured in (
            ('external', 'External', external), ('docker', 'Docker', config.network_docker)):
        members = tuple(names.get(name.casefold(), name) for name in configured or ())
        composition_error = _composition_error(group, members, names, links)
        for direction in ('rx', 'tx'):
            metric = f'net.{direction}_bytes_per_second'
            values = [by_key[metric, member].value for member in members if (metric, member) in by_key]
            count = len(values)
            total = len(members)
            reason = composition_error or ('partial' if count < total else None)
            value = sum(values) if reason is None else None
            observations.append(Observation(
                f'net.group.{direction}_bytes_per_second', value, reason, f'net-group:{group}', label,
                metadata={'available': count, 'total': total}))
    return tuple(observations)


def _external_members(include, links):
    names = set(links)
    try:
        names.update(path.name for path in _SYS_NETWORK.iterdir())
    except OSError:
        pass
    wanted = None if include is None else {name.casefold() for name in include}
    return tuple(sorted(
        name for name in names
        if (not is_loopback(name) if wanted is None else name.casefold() in wanted)
        and _standalone_physical(name, links)))


def _standalone_physical(name, links):
    path = _SYS_NETWORK / name
    link = links.get(name, {})
    return ((path / 'device').exists() and not (path / 'master').is_symlink()
            and not link.get('master') and _link_kind(link) is None)


def _composition_error(group, members, names, links):
    if not members:
        return 'no_sources'
    if len(members) > 1 and _overlapping_links(members, names.values(), links):
        return 'overlapping_sources'
    if group == 'docker' and sys.platform == 'linux':
        for name in members:
            if name.casefold() in names and _link_kind(links.get(name, {})) != 'bridge':
                if not (_SYS_NETWORK / name / 'bridge').is_dir():
                    return 'unverified_bridge'
    return None


def _overlapping_links(members, available, links):
    # Follow master/lower links and local peers through intermediate devices.
    graph = {}
    for name in set(available) | set(links):
        link = links.get(name, {})
        related = [link.get('master')]
        if 'link_netnsid' not in link:
            related.append(link.get('link'))
        if sys.platform == 'linux':
            path = _SYS_NETWORK / name
            try:
                related.extend(row.name.removeprefix('lower_') for row in path.glob('lower_*'))
                if (path / 'master').is_symlink():
                    related.append((path / 'master').resolve().name)
            except OSError:
                pass
        for other in related:
            if isinstance(other, str) and other != name:
                graph.setdefault(name, set()).add(other)
                graph.setdefault(other, set()).add(name)

    selected = set(members)
    visited = set()
    for member in members:
        pending = [member]
        while pending:
            name = pending.pop()
            if name in visited:
                continue
            visited.add(name)
            if name != member and name in selected:
                return True
            pending.extend(graph.get(name, ()))
    return False


def collect_smart(run):
    return _poll_smart(run).observations


_SMART_BLOCKED = frozenset({
    '-t', '--test', '-s', '--set', '--smart', '-X', '--abort', '-C', '--captive',
    '--offlineauto', '--saveauto',
})


def _assert_smart_read(args):
    """Hourly SMART is a read. Self-tests and device settings are never sent."""
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError('smartctl argument is not text')
        head = arg.split('=', 1)[0]
        if head in _SMART_BLOCKED or head.startswith('--test') or head.startswith('--set'):
            raise ValueError('smartctl self-test and device settings are not used')


def _poll_smart(run):
    try:
        args = ['--scan', '-j']
        _assert_smart_read(args)
        payload = json.loads(run(args))
    except Exception:
        payload = None
    devices = scan_devices(payload) if _smart_read_error(payload) is None else None
    if devices is None:
        error = Observation('smart.passed', None, 'source_error', 'host', 'smartctl')
        return SmartPoll((error,), None)
    paths = Counter(name for name, _ in devices)
    chosen = devices[:_SMART_LIMIT]
    points = []
    for name, dev_type in chosen:
        target, display = _smart_identity(name, dev_type)
        if dev_type is None:
            points.append(Observation('smart.passed', None, 'source_error', target, display))
            continue
        args = ['-d', dev_type, '-j', '-a', name] if dev_type else ['-j', '-a', name]
        payload, reason = _smart_report(run, args)
        if reason is not None:
            points.append(Observation('smart.passed', None, reason, target, display))
            continue
        parsed = smart_points(payload, name, target, display)
        support = payload.get('smart_support')
        if (dev_type == 'scsi' and paths[name] == 1 and isinstance(support, dict)
                and support.get('available') is False and not _has_smart_health(parsed)):
            detected, retry_error = _smart_report(run, ['-d', 'auto', '-j', '-a', name])
            if retry_error == 'permission_denied':
                reason = retry_error
            elif retry_error is None:
                retry = smart_points(detected, name, target, display)
                if _has_smart_health(retry):
                    parsed = retry
        points.extend(parsed)
        if not _has_smart_health(parsed):
            points.append(Observation('smart.passed', None, reason or 'source_error', target, display))
    targets = frozenset(_smart_identity(name, dev_type)[0] for name, dev_type in devices)
    return SmartPoll(tuple(points), targets)


def _smart_report(run, args):
    try:
        _assert_smart_read(args)
        payload = json.loads(run(args))
    except _SmartOpenDenied:
        return None, 'permission_denied'
    except Exception:
        return None, 'source_error'
    return payload, _smart_read_error(payload)


def _has_smart_health(points):
    return any(point.metric == 'smart.passed' for point in points)


def _smart_read_error(payload):
    if not isinstance(payload, dict):
        return 'source_error'
    smartctl = payload.get('smartctl')
    if not isinstance(smartctl, dict):
        return None
    messages = smartctl.get('messages')
    if isinstance(messages, list):
        for message in messages:
            raw = message.get('string') if isinstance(message, dict) else None
            if isinstance(raw, str) and _OPEN_DENIED.search(raw):
                return 'permission_denied'
    status = smartctl.get('exit_status')
    if isinstance(status, int) and status & 3:
        return 'source_error'
    return None


def _smart_identity(name, dev_type):
    """Stable id from the path and the scan type, whatever else the scan listed.

    A missing or rejected type keeps ``smart:<path>``. Two physical disks behind
    one path stay apart even when a later scan sees only one of them.
    """
    if not dev_type:
        return f'smart:{name}', name
    return f'smart:{name}|{dev_type}', f'{name} {dev_type}'


def _label_disks(devices):
    """Attach a WWID and, for a partition, its holder. Counters already come from one diskstats read."""
    labeled = []
    for item in devices:
        if len(item) >= 3:
            labeled.append(item)
            continue
        name, counters = item[0], item[1]
        labeled.append((
            name, counters, read_disk_identity(_SYS_BLOCK, name), read_disk_holder(_SYS_BLOCK, name)))
    return labeled


def _disk_sightings(selected):
    """Name, WWID, connection and holder for the identity ledger.

    The WWID stays in the collector. Storage keeps only an opaque host key.
    """
    sightings = []
    for item in selected:
        name = item[0]
        token = item[2] if len(item) >= 3 else None
        holder = item[3] if len(item) >= 4 else None
        connection = None
        if sys.platform == 'linux':
            connection = read_disk_connection(_SYS_BLOCK, holder or name)
        sightings.append((name, token, connection, holder))
    return tuple(sightings)


def read_disk_identity(sys_block, name):
    """WWID of a block device, or None.

    Partitions use the holder's WWID. A serial number is not opened and is not
    returned. The token stays in the rate baseline; it is not a series field.
    """
    block = Path(sys_block) / name
    try:
        partitioned = (block / 'partition').is_file()
    except OSError:
        return None
    if partitioned:
        try:
            holder = block.resolve().parent
        except OSError:
            return None
    else:
        holder = block
    for relative in ('wwid', Path('device') / 'wwid'):
        token = _wwid_text(holder / relative)
        if token:
            return token
    return None


def read_disk_holder(sys_block, name):
    """Kernel name of the whole disk that contains a partition, or None.

    A whole disk returns None. The serial attribute is not opened.
    """
    block = Path(sys_block) / name
    try:
        if not (block / 'partition').is_file():
            return None
        holder = block.resolve().parent.name
    except OSError:
        return None
    if not holder or holder == name or len(holder) > 128:
        return None
    return holder


def read_disk_connection(sys_block, name):
    """Directory name of the kernel device link, such as a SCSI address.

    This is the attachment, not an identifier. A serial file is not opened.
    """
    block = Path(sys_block) / name
    try:
        if (block / 'partition').is_file():
            block = block.resolve().parent
        link = block / 'device'
        if not link.exists():
            return None
        target = link.resolve().name
    except OSError:
        return None
    if not target or target in {name, 'device', 'block'} or len(target) > 128:
        return None
    if any(char in target for char in '\x00\r\n/\\'):
        return None
    return target


def _wwid_text(path):
    try:
        raw = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    token = raw.strip()
    if not token or len(token) > 256 or any(char in token for char in '\x00\r\n'):
        return None
    return token


def _read_proc_diskstats():
    return Path('/proc/diskstats').read_text(encoding='utf-8', errors='replace')


def _disk_devices(after_read=None):
    if sys.platform == 'linux':
        try:
            text = _read_proc_diskstats()
        except OSError as exc:
            raise OSError('disk counters are unavailable') from exc
        if after_read is not None:
            after_read()
        parsed = parse_diskstats(text)
        if parsed is None:
            raise OSError('disk counters are unavailable')
        return parsed
    import psutil
    raw = psutil.disk_io_counters(perdisk=True, nowrap=False)
    if after_read is not None:
        after_read()
    if raw is None:
        raise OSError('disk counters are unavailable')
    devices = []
    for name, item in raw.items():
        # busy_time and merged counts are not mapped: on platforms without
        # diskstats a zero there is not a measured idle device.
        devices.append((str(name), {
            'read_bytes': item.read_bytes,
            'write_bytes': item.write_bytes,
            'read_time': item.read_time,
            'write_time': item.write_time,
            'read_count': item.read_count,
            'write_count': item.write_count,
        }))
    return devices


def _swap_counters():
    """Bytes swapped in and out, or None when this OS does not measure them.

    Windows ``psutil`` always returns zeros for ``sin`` and ``sout``. Those are
    not a real idle swap, so the two series are omitted there.
    """
    if sys.platform == 'win32':
        return None
    import psutil
    swap = psutil.swap_memory()
    return swap.sin, swap.sout


def _network_devices():
    import psutil
    raw = psutil.net_io_counters(pernic=True, nowrap=False)
    if raw is None:
        raise OSError('network counters are unavailable')
    return [
        (str(name), {
            'rx_bytes': item.bytes_recv,
            'tx_bytes': item.bytes_sent,
            'rx_errors': item.errin,
            'tx_errors': item.errout,
        })
        for name, item in raw.items()
    ]


def _core_samples():
    import psutil
    return tuple(split_cpu_time(item) for item in psutil.cpu_times(percpu=True))


def _temperatures():
    import psutil
    try:
        chips = psutil.sensors_temperatures()
    except (AttributeError, NotImplementedError):
        return {}
    return chips or {}


def _smartctl(args):
    binary = shutil.which('smartctl')
    if binary is None:
        raise FileNotFoundError('smartctl')
    completed = subprocess.run(
        [binary, *args], check=False, capture_output=True, text=True, timeout=20)
    text = completed.stdout or ''
    if _OPEN_DENIED.search((completed.stderr or '').replace('\r\n', '\n')):
        raise _SmartOpenDenied
    if not text.strip() or completed.returncode < 0:
        raise OSError('smartctl produced no usable output')
    if completed.returncode & 3:
        # Preserve JSON diagnostics if smartctl supplied them. Never accept a
        # health value after a failed command line or device open.
        payload = json.loads(text)
        if isinstance(payload, dict):
            report = payload.get('smartctl')
            if not isinstance(report, dict):
                report = payload['smartctl'] = {}
            report['exit_status'] = completed.returncode
            return json.dumps(payload)
    return text
