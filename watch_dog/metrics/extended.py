"""OS readings for disk, swap activity, network, cores, temperature and SMART.

Cores use ``cpu_times`` and their own baseline. That stays independent of the
aggregate ``cpu_percent`` primer in the host reader.
"""
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from .rates import (
    CoreBook, RateBook, core_observations, disk_observations, is_loopback, network_observations,
    scan_devices, smart_points, split_cpu_time, swap_observations, temperature_observations,
)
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


@dataclass(frozen=True)
class SmartPoll:
    observations: tuple[Observation, ...]
    targets: frozenset[str] | None


class _SmartOpenDenied(OSError):
    pass


class ExtendedSources:
    def __init__(self):
        self._rates = RateBook()
        self._cores = CoreBook()

    def read(self, group, config, at):
        if group in _COUNTER_PREFIX:
            return self.read_counters(group, config, at).observations
        if group == 'swap_activity':
            counters = _swap_counters()
            if counters is None:
                return ()
            sin, sout = counters
            return swap_observations(self._rates, sin, sout, at)
        if group == 'cores':
            return core_observations(self._cores, _core_samples())
        if group == 'temperature':
            return temperature_observations(_temperatures(), include_missing=True)
        if group == 'smart':
            return self.read_smart().observations
        raise KeyError(group)

    def read_smart(self):
        return _poll_smart(_smartctl)

    def read_counters(self, group, config, at):
        prefix = _COUNTER_PREFIX[group]
        try:
            if group == 'disk':
                devices = _disk_devices()
                selected = _select(devices, config.disk_include, _is_loop_disk)
                points = disk_observations(self._rates, selected, at)
            else:
                devices = _network_devices()
                links = _linux_links()
                selected = _select(devices, config.network_include, lambda name: (
                    is_loopback(name) or _link_kind(links.get(name, {})) == 'veth'))
                # The census already applied the include rules, including loopback overrides.
                points = network_observations(self._rates, selected, at, tuple(name for name, _ in selected))
                points += _network_summaries(points, config, devices, links)
        except Exception:
            self._rates.drop_absent(prefix, ())
            raise
        active = {name for name, _ in selected}
        return CounterPoll(points, {name: name in active for name, _ in devices})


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


def _poll_smart(run):
    try:
        payload = json.loads(run(['--scan', '-j']))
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


def _disk_devices():
    import psutil
    raw = psutil.disk_io_counters(perdisk=True, nowrap=False)
    if raw is None:
        raise OSError('disk counters are unavailable')
    devices = []
    for name, item in raw.items():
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
