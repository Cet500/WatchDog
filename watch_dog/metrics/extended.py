"""OS readings for disk, swap activity, network, cores, temperature and SMART.

Cores use ``cpu_times`` and their own baseline. That stays independent of the
aggregate ``cpu_percent`` primer in the host reader.
"""
import json
import shutil
import subprocess

from .rates import (
    CoreBook, RateBook, core_observations, disk_observations, network_observations,
    scan_devices, smart_points, split_cpu_time, swap_observations, temperature_observations,
)
from .sources import Observation

_SMART_LIMIT = 32


class ExtendedSources:
    def __init__(self):
        self._rates = RateBook()
        self._cores = CoreBook()

    def read(self, group, config, at):
        if group == 'disk':
            return disk_observations(self._rates, _disk_devices(), at)
        if group == 'swap_activity':
            counters = _swap_counters()
            if counters is None:
                return ()
            sin, sout = counters
            return swap_observations(self._rates, sin, sout, at)
        if group == 'network':
            return network_observations(self._rates, _network_devices(), at, config.network_include)
        if group == 'cores':
            return core_observations(self._cores, _core_samples())
        if group == 'temperature':
            return temperature_observations(_temperatures())
        if group == 'smart':
            return collect_smart(_smartctl)
        raise KeyError(group)


def collect_smart(run):
    """One SMART pass. A missing program or a bad scan is a host ``source_error``, not a crash."""
    try:
        payload = json.loads(run(['--scan', '-j']))
    except Exception:
        return (Observation('smart.passed', None, 'source_error', 'host', 'smartctl'),)
    devices = scan_devices(payload)
    if devices is None:
        return (Observation('smart.passed', None, 'source_error', 'host', 'smartctl'),)
    chosen = devices[:_SMART_LIMIT]
    points = []
    for name, dev_type in chosen:
        target, display = _smart_identity(name, dev_type)
        if dev_type is None:
            points.append(Observation('smart.passed', None, 'source_error', target, display))
            continue
        args = ['-d', dev_type, '-j', '-a', name] if dev_type else ['-j', '-a', name]
        try:
            parsed = smart_points(json.loads(run(args)), name, target, display)
        except Exception:
            parsed = ()
        if parsed:
            points.extend(parsed)
        else:
            points.append(Observation('smart.passed', None, 'source_error', target, display))
    return tuple(points)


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
    import sys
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
    if not text.strip():
        raise OSError(completed.stderr.strip() or 'smartctl produced no output')
    return text
