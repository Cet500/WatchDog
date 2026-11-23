"""Rates and snapshots for the extended collector. No OS calls live here."""
import math

from .sources import Observation


DISK_KEYS = ('read_bytes', 'write_bytes', 'read_time', 'write_time', 'read_count', 'write_count')
NET_KEYS = ('rx_bytes', 'tx_bytes', 'rx_errors', 'tx_errors')
_NET_METRICS = {
    'rx_bytes': 'net.rx_bytes_per_second',
    'tx_bytes': 'net.tx_bytes_per_second',
    'rx_errors': 'net.rx_errors_per_second',
    'tx_errors': 'net.tx_errors_per_second',
}
_NON_BUSY_FIELDS = frozenset({'guest', 'guest_nice', 'idle', 'iowait'})


class RateBook:
    """Pairs of cumulative counters. The baseline lives in memory, not in SQLite."""

    def __init__(self):
        self._previous = {}

    def advance(self, target_id, at, counters):
        """Return ``(elapsed_seconds, deltas)`` or None.

        The first snapshot, a non-positive gap, a decreased counter, or a changed
        set of counters emits nothing. The snapshot just seen becomes the start
        of the next pair.
        """
        current = {key: float(value) for key, value in counters.items()}
        if any(not math.isfinite(value) or value < 0 for value in current.values()):
            return None
        stamp = float(at)
        if not math.isfinite(stamp):
            return None
        previous = self._previous.get(target_id)
        self._previous[target_id] = (stamp, current)
        if previous is None:
            return None
        then, old = previous
        if set(old) != set(current):
            return None
        elapsed = stamp - then
        if elapsed <= 0:
            return None
        deltas = {}
        for name, value in current.items():
            if value < old[name]:
                return None
            deltas[name] = value - old[name]
        return elapsed, deltas

    def drop_absent(self, prefix, present):
        """Forget devices missing from a successful enumeration.

        The next time that name appears, a higher or lower counter starts a new
        pair. A failed read must not call this: the old baseline stays.
        """
        keep = set(present)
        for key in [key for key in self._previous if key.startswith(prefix) and key not in keep]:
            del self._previous[key]


class CoreBook:
    """Per-core busy time. A changed core count starts the pair over."""

    def __init__(self):
        self._previous = None

    def advance(self, samples):
        current = tuple((float(busy), float(total)) for busy, total in samples)
        previous = self._previous
        self._previous = current
        if previous is None:
            return None
        return core_percents(previous, current)


def core_percents(previous, current):
    if len(previous) != len(current) or not current:
        return None
    percents = []
    for (busy_before, total_before), (busy_after, total_after) in zip(previous, current):
        busy = busy_after - busy_before
        total = total_after - total_before
        if busy < 0 or total <= 0 or busy > total:
            return None
        percents.append(100.0 * busy / total)
    return tuple(percents)


def split_cpu_time(times):
    """Busy and total seconds.

    Guest time is already inside user or nice, so it is not added again.
    ``iowait`` is not busy: ``psutil.cpu_percent`` subtracts it as well as idle.
    """
    if isinstance(times, (tuple, list)) and not hasattr(times, '_fields'):
        return float(times[0]), float(times[1])
    fields = times._asdict() if hasattr(times, '_asdict') else dict(times)
    busy = sum(float(value or 0) for key, value in fields.items() if key not in _NON_BUSY_FIELDS)
    idle = float(fields.get('idle') or 0) + float(fields.get('iowait') or 0)
    return busy, busy + idle


def disk_observations(book, devices, at):
    points = []
    present = []
    for name, counters in devices:
        target = f'disk:{name}'
        values = _counter_map(counters, DISK_KEYS)
        if values is None:
            continue
        present.append(target)
        pair = book.advance(target, at, values)
        if pair is None:
            continue
        elapsed, delta = pair
        points.extend((
            Observation('disk.read_bytes_per_second', delta['read_bytes'] / elapsed, None, target, name),
            Observation('disk.write_bytes_per_second', delta['write_bytes'] / elapsed, None, target, name),
        ))
        read_latency = _latency(delta['read_time'], delta['read_count'])
        write_latency = _latency(delta['write_time'], delta['write_count'])
        if read_latency is not None:
            points.append(Observation('disk.read_latency_seconds', read_latency, None, target, name))
        if write_latency is not None:
            points.append(Observation('disk.write_latency_seconds', write_latency, None, target, name))
    book.drop_absent('disk:', present)
    return tuple(points)


def swap_observations(book, sin, sout, at):
    values = _counter_map({'sin': sin, 'sout': sout}, ('sin', 'sout'))
    if values is None:
        return ()
    pair = book.advance('host', at, values)
    if pair is None:
        return ()
    elapsed, delta = pair
    return (
        Observation('swap.in_bytes_per_second', delta['sin'] / elapsed, None),
        Observation('swap.out_bytes_per_second', delta['sout'] / elapsed, None),
    )


def network_observations(book, interfaces, at, include):
    points = []
    by_name = {}
    for name, counters in interfaces:
        by_name.setdefault(name, counters)
    present = []
    for name in _selected_names(by_name, include):
        target = f'nic:{name}'
        counters = by_name[name]
        values = _counter_map(counters, NET_KEYS)
        if values is None:
            continue
        present.append(target)
        pair = book.advance(target, at, values)
        if pair is None:
            continue
        elapsed, delta = pair
        points.extend(
            Observation(_NET_METRICS[key], delta[key] / elapsed, None, target, name)
            for key in NET_KEYS)
    book.drop_absent('nic:', present)
    return tuple(points)


def core_observations(book, samples):
    percents = book.advance(samples)
    if percents is None:
        return ()
    return tuple(
        Observation('cpu.core.utilization', value, None, f'cpu:{index}', f'cpu{index}')
        for index, value in enumerate(percents))


def temperature_observations(chips, *, include_missing=False):
    if not chips:
        return ()
    points = []
    for chip, sensors in chips.items():
        used = set()
        for index, sensor in enumerate(sensors):
            label, current = _sensor_fields(sensor)
            number = _finite(current)
            suffix = label or str(index)
            if suffix in used:
                suffix = f'{suffix}#{index}'
            used.add(suffix)
            target = f'temp:{chip}:{suffix}'
            display = f'{chip} {suffix}'.strip()
            if current is None:
                if include_missing:
                    points.append(Observation('temperature.celsius', None, 'missing', target, display))
                continue
            if number is None:
                points.append(Observation('temperature.celsius', None, 'invalid_reading', target, display))
                continue
            points.append(Observation('temperature.celsius', number, None, target, display))
    return tuple(points)


def scan_devices(payload):
    """``(name, type)`` pairs from ``smartctl --scan -j``.

    Returns None when the document is not a scan. ``type`` is the ``-d`` argument,
    or '' when the scan gave none. An unsafe type is None. The same path with two
    types stays two devices.
    """
    if not isinstance(payload, dict):
        return None
    devices = payload.get('devices')
    if not isinstance(devices, list):
        return None
    found = []
    seen = set()
    for item in devices:
        if not isinstance(item, dict):
            continue
        name = _device_name(item.get('name'))
        if name is None:
            continue
        dev_type = _device_type(item.get('type'))
        identity = (name, dev_type)
        if identity in seen:
            continue
        seen.add(identity)
        found.append(identity)
    return found


def smart_points(payload, fallback_name, target_id=None, display=None):
    """Health and diagnostic counters from one ``smartctl -j`` document."""
    if not isinstance(payload, dict):
        return ()
    device = payload.get('device') if isinstance(payload.get('device'), dict) else {}
    name = _device_name(device.get('name')) or _device_name(fallback_name)
    if name is None:
        return ()
    target = target_id or f'smart:{name}'
    label = display or name
    points = []
    health = _smart_health(payload)
    if health is not None:
        points.append(Observation('smart.passed', health, None, target, label))
    reallocated = _ata_raw(payload, 5)
    pending = _ata_raw(payload, 197)
    media_errors = None
    nvme = payload.get('nvme_smart_health_information_log')
    if isinstance(nvme, dict):
        media_errors = _finite(nvme.get('media_errors'))
        if health is None:
            warning = _finite(nvme.get('critical_warning'))
            if warning is not None and 0 <= warning <= 255 and warning.is_integer():
                points.append(Observation('smart.passed', 1.0 if warning == 0 else 0.0, None, target, label))
    if reallocated is not None and reallocated >= 0:
        points.append(Observation('smart.reallocated', reallocated, None, target, label))
    if media_errors is not None and media_errors >= 0:
        points.append(Observation('smart.media_errors', media_errors, None, target, label))
    if pending is not None and pending >= 0:
        points.append(Observation('smart.pending', pending, None, target, label))
    return tuple(points)


def _latency(time_ms, count):
    """Seconds per completed operation.

    No completed operations means the wait was not measured, so the point is
    omitted. A time counter that stays at zero while operations happen is also
    omitted: some hosts leave that field empty.
    """
    if count == 0 or time_ms <= 0:
        return None
    return time_ms / 1000.0 / count


def _counter_map(counters, keys):
    if not isinstance(counters, dict):
        return None
    values = {}
    for key in keys:
        if key not in counters:
            return None
        number = _finite(counters[key])
        if number is None or number < 0:
            return None
        values[key] = number
    return values


def _selected_names(names, include):
    wanted = None if include is None else {item.casefold() for item in include}
    chosen = []
    seen = set()
    for name in names:
        key = name.casefold()
        if key in seen:
            continue
        if wanted is None and is_loopback(name):
            continue
        if wanted is not None and key not in wanted:
            continue
        seen.add(key)
        chosen.append(name)
    return chosen


def is_loopback(name):
    folded = name.casefold()
    return folded in {'lo', 'lo0'} or folded.startswith('loopback')


def _sensor_fields(sensor):
    if isinstance(sensor, dict):
        return sensor.get('label') or '', sensor.get('current')
    return getattr(sensor, 'label', '') or '', getattr(sensor, 'current', None)


def _smart_health(payload):
    status = payload.get('smart_status')
    if not isinstance(status, dict) or not isinstance(status.get('passed'), bool):
        return None
    return 1.0 if status['passed'] else 0.0


def _ata_raw(payload, wanted):
    attributes = payload.get('ata_smart_attributes')
    table = attributes.get('table') if isinstance(attributes, dict) else None
    if not isinstance(table, list):
        return None
    for item in table:
        if not isinstance(item, dict) or _whole(item.get('id')) != wanted:
            continue
        raw = item.get('raw')
        if isinstance(raw, dict):
            return _finite(raw.get('value'))
        return _finite(raw)
    return None


def _device_type(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return ''
    if text.startswith('-') or len(text) > 80 or any(char in text for char in '\x00\r\n\t '):
        return None
    return text


def _device_name(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.startswith('-') or len(text) > 200 or '\x00' in text or '\n' in text or '\r' in text:
        return None
    return text


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _whole(value):
    number = _finite(value)
    if number is None or int(number) != number:
        return None
    return int(number)
