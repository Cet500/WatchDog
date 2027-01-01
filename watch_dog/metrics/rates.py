"""Rates and snapshots for the extended collector. No OS calls live here."""
import math

from .config import SMART_PHY_IDS, smart_phy_metric
from .identity import rate_tokens
from .sources import Observation


DISK_KEYS = ('read_bytes', 'write_bytes', 'read_time', 'write_time', 'read_count', 'write_count')
# Cumulative fields that are not on every device or kernel. They never join DISK_KEYS:
# a missing or reset optional field must not drop the byte and completion pair.
DISK_OPTIONAL_KEYS = (
    'io_time', 'weighted_time', 'discard_count', 'discard_time', 'flush_count', 'flush_time',
)
# kernel iostats: diskstats sectors are 512-byte units, not the device logical block size.
DISKSTATS_SECTOR_BYTES = 512
NET_KEYS = ('rx_bytes', 'tx_bytes', 'rx_errors', 'tx_errors')
_NET_METRICS = {
    'rx_bytes': 'net.rx_bytes_per_second',
    'tx_bytes': 'net.tx_bytes_per_second',
    'rx_errors': 'net.rx_errors_per_second',
    'tx_errors': 'net.tx_errors_per_second',
}
_NON_BUSY_FIELDS = frozenset({'guest', 'guest_nice', 'idle', 'iowait'})
# Windows cpu_times names both fields; they are already included in system.
_WINDOWS_OVERLAP_FIELDS = frozenset({'interrupt', 'dpc'})


class RateBook:
    """Pairs of cumulative counters. The baseline lives in memory, not in SQLite."""

    def __init__(self):
        self._previous = {}
        self._optional_deltas = {}

    def advance(self, target_id, at, counters, *, identity=None, optional=None):
        """Return ``(elapsed_seconds, deltas)`` or None.

        The first snapshot, a non-positive gap, a decreased counter, or a changed
        set of counters emits nothing. The snapshot just seen becomes the start
        of the next pair.

        ``identity`` is an in-memory token for this name. A token that was known
        and then changes or disappears breaks the pair. Learning a token when
        none was stored does not. The token is not written into the counters.

        ``optional`` holds extra cumulative counters. A field that is new, absent,
        or lower than its previous value is left out of ``optional_deltas``. That
        does not break the required pair and is not reported as zero.
        """
        current = {key: float(value) for key, value in counters.items()}
        if any(not math.isfinite(value) or value < 0 for value in current.values()):
            return None
        stamp = float(at)
        if not math.isfinite(stamp):
            return None
        token = _identity_token(identity)
        optional_now = _optional_counters(optional)
        previous = self._previous.get(target_id)
        self._previous[target_id] = (stamp, current, token, optional_now)
        self._optional_deltas.pop(target_id, None)
        if previous is None:
            return None
        then, old, previous_token, previous_optional = previous
        if previous_token is not None and token != previous_token:
            return None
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
        self._optional_deltas[target_id] = _optional_delta_map(previous_optional, optional_now)
        return elapsed, deltas

    def optional_deltas(self, target_id):
        """Extra counter deltas from the last successful ``advance`` of this target."""
        return dict(self._optional_deltas.get(target_id, ()))

    def drop_absent(self, prefix, present):
        """Forget devices missing from a successful enumeration.

        The next time that name appears, a higher or lower counter starts a new
        pair. A failed read must not call this: the old baseline stays.
        """
        keep = set(present)
        for key in [key for key in self._previous if key.startswith(prefix) and key not in keep]:
            del self._previous[key]
            self._optional_deltas.pop(key, None)

    def snapshot(self):
        """Shallow copy of pair state. Stored counter maps are replaced, not mutated."""
        return dict(self._previous), dict(self._optional_deltas)

    def restore(self, state):
        """Return to a snapshot taken before an unpublished advance."""
        previous, optional = state
        self._previous = dict(previous)
        self._optional_deltas = dict(optional)


class CoreBook:
    """Per-core busy time. A changed core count starts the pair over."""

    def __init__(self):
        self._previous = None

    def hold(self):
        """Remember the last accepted sample. The stored tuple is replaced, not mutated."""
        return self._previous

    def restore(self, held):
        """Rewind only an unpublished comparable pair.

        The first sample, a topology change and a counter reset stay as the new
        warmup point even when that poll was not stored.
        """
        if core_percents(held, self._previous) is not None:
            self._previous = held

    def advance(self, samples):
        """Keep ``samples`` as the baseline. Return percents only for a comparable pair."""
        current = tuple((float(busy), float(total)) for busy, total in samples)
        percents = core_percents(self._previous, current)
        self._previous = current
        return percents


def core_percents(previous, current):
    if not previous or not current or len(previous) != len(current):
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
    Windows objects name both ``interrupt`` and ``dpc``; those times already
    sit inside ``system`` and are not added again. Linux ``irq``/``softirq``
    and a lone ``interrupt`` without ``dpc`` stay busy.
    """
    if isinstance(times, (tuple, list)) and not hasattr(times, '_fields'):
        return float(times[0]), float(times[1])
    fields = times._asdict() if hasattr(times, '_asdict') else dict(times)
    ignored = _NON_BUSY_FIELDS
    if 'interrupt' in fields and 'dpc' in fields:
        ignored = ignored | _WINDOWS_OVERLAP_FIELDS
    busy = sum(float(value or 0) for key, value in fields.items() if key not in ignored)
    idle = float(fields.get('idle') or 0) + float(fields.get('iowait') or 0)
    return busy, busy + idle


def disk_observations(book, devices, at):
    """Per-device disk series for one poll.

    Byte rates stay first. Latency is still the mean service time of operations
    that finished inside this interval, and it is omitted when that mean is
    undefined. Completion counts and IOPS use the actual gap, never a nominal
    period. Time totals are stored only for the same intervals as their paired
    completion counts. A token shared by two physical disks breaks the pair, so
    their counters are not subtracted from each other.
    """
    rows = [_disk_item(item) for item in devices]
    tokens = rate_tokens((name, identity, holder) for name, _counters, identity, holder in rows)
    points = []
    present = []
    for name, counters, _identity, _holder in rows:
        parsed = _split_disk_counters(counters)
        if parsed is None:
            continue
        base, optional, inflight = parsed
        target = f'disk:{name}'
        present.append(target)
        pair = book.advance(target, at, base, identity=tokens.get(name), optional=optional)
        if pair is None:
            if inflight is not None:
                points.append(Observation('disk.in_flight', inflight, None, target, name))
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
        points.extend(_direction_work('read', delta['read_count'], delta['read_time'], elapsed, target, name))
        points.extend(_direction_work('write', delta['write_count'], delta['write_time'], elapsed, target, name))
        points.append(Observation('disk.coverage_seconds', elapsed, None, target, name))
        if inflight is not None:
            points.append(Observation('disk.in_flight', inflight, None, target, name))
        optional_deltas = book.optional_deltas(target)
        points.extend(_queue_and_utilization(optional_deltas, elapsed, target, name))
        points.extend(_extra_pair(optional_deltas, 'discard', target, name))
        points.extend(_extra_pair(optional_deltas, 'flush', target, name))
    book.drop_absent('disk:', present)
    return tuple(points)


def parse_diskstats(text):
    """``(name, counters)`` rows from one ``/proc/diskstats`` document.

    ``None`` means ``text`` is not a document. An empty document is an empty
    list. A short or non-numeric device is skipped rather than filled with
    zeros. Times stay in milliseconds. Sectors become bytes at 512 bytes per
    sector. Discard and flush are added only with their own complete field
    groups. A duplicate name keeps the first row.
    """
    if not isinstance(text, str):
        return None
    devices = []
    seen = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 14:
            continue
        name = fields[2]
        if not name or name in seen:
            continue
        base = _diskstat_group(fields, (
            ('read_count', 3),
            ('read_sectors', 5),
            ('read_time', 6),
            ('write_count', 7),
            ('write_sectors', 9),
            ('write_time', 10),
        ))
        if base is None:
            continue
        counters = {
            'read_count': base['read_count'],
            'read_bytes': base['read_sectors'] * DISKSTATS_SECTOR_BYTES,
            'read_time': base['read_time'],
            'write_count': base['write_count'],
            'write_bytes': base['write_sectors'] * DISKSTATS_SECTOR_BYTES,
            'write_time': base['write_time'],
        }
        for key, index in (('in_flight', 11), ('io_time', 12), ('weighted_time', 13)):
            number = _diskstat_int(fields, index)
            if number is not None:
                counters[key] = number
        if len(fields) >= 18:
            discard = _diskstat_group(fields, (('discard_count', 14), ('discard_time', 17)))
            if discard is not None:
                counters.update(discard)
        if len(fields) >= 20:
            flush = _diskstat_group(fields, (('flush_count', 18), ('flush_time', 19)))
            if flush is not None:
                counters.update(flush)
        seen.add(name)
        devices.append((name, counters))
    return devices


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
    """Health and the counters one ``smartctl -j -a`` document actually contains.

    A missing field is omitted. It is not stored as zero. Vendor raw attributes
    are not reused as another manufacturer's counter.
    """
    if not isinstance(payload, dict):
        return ()
    device = payload.get('device') if isinstance(payload.get('device'), dict) else {}
    name = _device_name(device.get('name')) or _device_name(fallback_name)
    if name is None:
        return ()
    target = target_id or f'smart:{name}'
    label = display or name
    protocol = _smart_protocol(payload)
    nvme = payload.get('nvme_smart_health_information_log')
    nvme = nvme if isinstance(nvme, dict) else {}
    stats = _statistic_values(payload)
    points = []
    health = _smart_health(payload)
    if health is not None:
        _smart_append(
            points, 'smart.passed', health, protocol, 'smart_status.passed', target, label,
            cumulative=False)
    elif nvme:
        warning = _whole(nvme.get('critical_warning'))
        if warning is not None and 0 <= warning <= 255:
            _smart_append(
                points, 'smart.passed', 1.0 if warning == 0 else 0.0, 'nvme', 'critical_warning',
                target, label, cumulative=False)
    _smart_count(points, 'smart.reallocated', _ata_raw(payload, 5), 'ata', 'ata:5', target, label)
    _smart_count(points, 'smart.pending', _ata_raw(payload, 197), 'ata', 'ata:197', target, label)
    if 'media_errors' in nvme:
        _smart_count(
            points, 'smart.media_errors', _finite(nvme.get('media_errors')), 'nvme', 'media_errors',
            target, label)
    crc = _emit_stat(
        points, stats, 'number of interface crc errors', 'smart.crc_errors',
        'statistics:interface-crc', target, label)
    if 'number of reported uncorrectable errors' in stats:
        _emit_stat(
            points, stats, 'number of reported uncorrectable errors', 'smart.uncorrectable',
            'statistics:uncorrectable', target, label)
    else:
        _smart_count(
            points, 'smart.uncorrectable', _ata_raw(payload, 198), 'ata', 'ata:198', target, label)
    if not _emit_stat(
            points, stats, 'number of resets between command acceptance and command completion',
            'smart.command_timeouts', 'statistics:command-resets', target, label):
        _emit_stat(
            points, stats, 'number of resets between cmd acceptance and completion',
            'smart.command_timeouts', 'statistics:command-resets', target, label)
    _smart_phy(points, payload, target, label, crc_present=crc)
    _smart_power(points, payload, nvme, stats, target, label)
    _smart_temperature(points, payload, nvme, protocol, target, label)
    _smart_wear(points, nvme, stats, target, label)
    if 'unsafe_shutdowns' in nvme:
        _emit_whole(
            points, 'smart.unsafe_shutdowns', nvme.get('unsafe_shutdowns'), 'nvme',
            'unsafe_shutdowns', target, label)
    _smart_self_test(points, payload, protocol, target, label)
    return tuple(points)


def _disk_item(item):
    name, counters = item[0], item[1]
    identity = item[2] if len(item) >= 3 else None
    holder = item[3] if len(item) >= 4 else None
    return name, counters, identity, holder


def _split_disk_counters(counters):
    base = _counter_map(counters, DISK_KEYS)
    if base is None:
        return None
    optional = {}
    if isinstance(counters, dict):
        for key in DISK_OPTIONAL_KEYS:
            if key not in counters:
                continue
            number = _finite(counters[key])
            if number is None or number < 0:
                continue
            optional[key] = number
    inflight = None
    if isinstance(counters, dict) and 'in_flight' in counters:
        number = _finite(counters['in_flight'])
        if number is not None and number >= 0:
            inflight = number
    return base, optional, inflight


def _direction_work(direction, count, time_ms, elapsed, target, name):
    points = [
        Observation(f'disk.{direction}_completions', count, None, target, name),
        Observation(f'disk.{direction}_operations_per_second', count / elapsed, None, target, name),
    ]
    if _service_pair(count, time_ms):
        points.append(Observation(f'disk.{direction}_time_seconds', time_ms / 1000.0, None, target, name))
        points.append(Observation(f'disk.{direction}_time_completions', count, None, target, name))
    return points


def _service_pair(count, time_ms):
    """Count and time from one interval can be summed together later.

    Both zero is a real idle pair. A positive count with positive time is the
    service pair. A count that moved while time stayed at zero, or time that
    moved without completions, is not a pair: the missing side is omitted
    instead of stored as zero.
    """
    return (count == 0 and time_ms == 0) or (count > 0 and time_ms > 0)


def _queue_and_utilization(deltas, elapsed, target, name):
    points = []
    if 'weighted_time' in deltas:
        seconds = deltas['weighted_time'] / 1000.0
        points.extend((
            Observation('disk.weighted_time_seconds', seconds, None, target, name),
            Observation('disk.queue_coverage_seconds', elapsed, None, target, name),
            Observation('disk.average_queue', seconds / elapsed, None, target, name),
        ))
    if 'io_time' in deltas:
        seconds = deltas['io_time'] / 1000.0
        points.extend((
            Observation('disk.io_time_seconds', seconds, None, target, name),
            Observation('disk.io_coverage_seconds', elapsed, None, target, name),
            # The counter is not scaled by parallelism. A value above 1 is the
            # counter's own reading and is stored as-is.
            Observation('disk.utilization', seconds / elapsed, None, target, name),
        ))
    return points


def _extra_pair(deltas, kind, target, name):
    count_key = f'{kind}_count'
    time_key = f'{kind}_time'
    if count_key not in deltas:
        return []
    count = deltas[count_key]
    points = [Observation(f'disk.{kind}_completions', count, None, target, name)]
    if time_key not in deltas:
        return points
    time_ms = deltas[time_key]
    if _service_pair(count, time_ms):
        points.append(Observation(f'disk.{kind}_time_seconds', time_ms / 1000.0, None, target, name))
        points.append(Observation(f'disk.{kind}_time_completions', count, None, target, name))
    return points


def _identity_token(value):
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or len(token) > 256 or any(char in token for char in '\x00\r\n'):
        return None
    return token


def _optional_counters(optional):
    if not isinstance(optional, dict):
        return {}
    values = {}
    for key, value in optional.items():
        number = _finite(value)
        if number is None or number < 0:
            continue
        values[key] = number
    return values


def _optional_delta_map(previous, current):
    deltas = {}
    for key, value in current.items():
        if key not in previous or value < previous[key]:
            continue
        deltas[key] = value - previous[key]
    return deltas


def _diskstat_group(fields, indexes):
    values = {}
    for key, index in indexes:
        number = _diskstat_int(fields, index)
        if number is None:
            return None
        values[key] = number
    return values


def _diskstat_int(fields, index):
    if index >= len(fields):
        return None
    text = fields[index]
    if not isinstance(text, str) or not text.isdigit():
        return None
    return float(int(text))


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


_TEMPERATURE_MIN = -40
_TEMPERATURE_MAX = 150


def _smart_protocol(payload):
    device = payload.get('device') if isinstance(payload.get('device'), dict) else {}
    protocol = device.get('protocol')
    if isinstance(protocol, str):
        folded = protocol.strip().lower()
        if folded in {'ata', 'nvme', 'scsi'}:
            return folded
    if isinstance(payload.get('nvme_smart_health_information_log'), dict):
        return 'nvme'
    return 'ata'


def _statistic_values(payload):
    root = payload.get('ata_device_statistics')
    pages = root.get('pages') if isinstance(root, dict) else None
    if not isinstance(pages, list):
        return {}
    found = {}
    for page in pages:
        if not isinstance(page, dict):
            continue
        table = page.get('table')
        if not isinstance(table, list):
            continue
        for row in table:
            if not isinstance(row, dict) or not isinstance(row.get('name'), str):
                continue
            key = ' '.join(row['name'].lower().split())
            if key and key not in found:
                found[key] = row.get('value')
    return found


def _smart_append(points, metric, value, protocol, field, target, label, *, cumulative=True, extra=None):
    meta = {'protocol': protocol, 'field': field, 'cumulative': cumulative}
    if extra:
        meta.update(extra)
    points.append(Observation(metric, float(value), None, target, label, metadata=meta))


def _smart_invalid(points, metric, protocol, field, target, label, *, cumulative=True):
    points.append(Observation(
        metric, None, 'invalid_reading', target, label,
        metadata={'protocol': protocol, 'field': field, 'cumulative': cumulative}))


def _smart_count(points, metric, number, protocol, field, target, label):
    """Keep the historical rule for attributes 5, 197, 198 and NVMe media errors.

    A missing or negative raw value is omitted. It does not become an invalid point.
    """
    if number is None or number < 0:
        return
    _smart_append(points, metric, number, protocol, field, target, label)


def _emit_whole(points, metric, raw, protocol, field, target, label, *, cumulative=True, extra=None):
    number = _whole(raw)
    if number is None or number < 0:
        _smart_invalid(points, metric, protocol, field, target, label, cumulative=cumulative)
        return False
    _smart_append(
        points, metric, number, protocol, field, target, label, cumulative=cumulative, extra=extra)
    return True


def _emit_stat(points, stats, name, metric, field, target, label):
    if name not in stats:
        return False
    _emit_whole(points, metric, stats[name], 'ata-statistics', field, target, label)
    return True


def _smart_phy(points, payload, target, label, *, crc_present):
    root = payload.get('sata_phy_event_counters')
    table = root.get('table') if isinstance(root, dict) else None
    if not isinstance(table, list):
        return
    seen = set()
    phy_crc = None
    phy_extra = None
    allowed = set(SMART_PHY_IDS)
    for item in table:
        if not isinstance(item, dict) or 'value' not in item:
            continue
        phy_id = _whole(item.get('id'))
        if phy_id is None or phy_id not in allowed or phy_id in seen:
            continue
        seen.add(phy_id)
        field = f'phy:{phy_id:04x}'
        extra = {'overflow': True} if item.get('overflow') is True else None
        metric = smart_phy_metric(phy_id)
        if not _emit_whole(
                points, metric, item.get('value'), 'sata-phy', field, target, label, extra=extra):
            continue
        if phy_id == 1:
            phy_crc = float(_whole(item.get('value')))
            phy_extra = extra
    if not crc_present and phy_crc is not None:
        _smart_append(
            points, 'smart.crc_errors', phy_crc, 'sata-phy', 'phy:0001', target, label, extra=phy_extra)


def _smart_power(points, payload, nvme, stats, target, label):
    if 'power_on_hours' in nvme:
        _emit_whole(
            points, 'smart.power_on_hours', nvme.get('power_on_hours'), 'nvme', 'power_on_hours',
            target, label)
    else:
        pot = payload.get('power_on_time')
        if isinstance(pot, dict) and 'hours' in pot:
            _emit_whole(
                points, 'smart.power_on_hours', pot.get('hours'), 'ata', 'power_on_time.hours',
                target, label)
        elif 'power-on hours' in stats:
            _emit_whole(
                points, 'smart.power_on_hours', stats['power-on hours'], 'ata-statistics',
                'statistics:power-on-hours', target, label)
    if 'power_cycles' in nvme:
        _emit_whole(
            points, 'smart.power_cycles', nvme.get('power_cycles'), 'nvme', 'power_cycles',
            target, label)
    elif 'power_cycle_count' in payload:
        _emit_whole(
            points, 'smart.power_cycles', payload.get('power_cycle_count'), 'ata', 'power_cycle_count',
            target, label)


def _smart_temperature(points, payload, nvme, protocol, target, label):
    current = payload.get('temperature')
    if isinstance(current, dict) and 'current' in current:
        _emit_celsius(
            points, current.get('current'), protocol if protocol != 'scsi' else 'ata',
            'temperature.current', target, label)
    elif 'temperature' in nvme:
        _emit_celsius(points, nvme.get('temperature'), 'nvme', 'temperature', target, label)


def _emit_celsius(points, raw, protocol, field, target, label):
    number = _finite(raw)
    if number is None or number < _TEMPERATURE_MIN or number > _TEMPERATURE_MAX:
        _smart_invalid(
            points, 'smart.temperature_celsius', protocol, field, target, label, cumulative=False)
        return
    _smart_append(
        points, 'smart.temperature_celsius', number, protocol, field, target, label, cumulative=False)


def _smart_wear(points, nvme, stats, target, label):
    if 'percentage_used' in nvme:
        _emit_whole(
            points, 'smart.wear_used_percent', nvme.get('percentage_used'), 'nvme', 'percentage_used',
            target, label)
    elif 'percentage used endurance indicator' in stats:
        _emit_whole(
            points, 'smart.wear_used_percent', stats['percentage used endurance indicator'],
            'ata-statistics', 'statistics:wear-used', target, label)


def _smart_self_test(points, payload, protocol, target, label):
    if protocol == 'nvme':
        found = _first_self_test(('nvme', _nvme_self_tests(payload)), ('ata', _ata_self_tests(payload)))
    else:
        found = _first_self_test(('ata', _ata_self_tests(payload)), ('nvme', _nvme_self_tests(payload)))
    if found is None:
        return
    value, proto = found
    _smart_append(
        points, 'smart.self_test', value, proto, 'self-test', target, label, cumulative=False)


def _first_self_test(*groups):
    for proto, entries in groups:
        for entry in entries:
            flag = _self_test_flag(entry)
            if flag is not None:
                return flag, proto
    return None


def _ata_self_tests(payload):
    root = payload.get('ata_smart_self_test_log')
    if not isinstance(root, dict):
        return ()
    entries = []
    for key in ('standard', 'extended'):
        section = root.get(key)
        table = section.get('table') if isinstance(section, dict) else None
        if isinstance(table, list):
            entries.extend(item for item in table if isinstance(item, dict))
    return entries


def _nvme_self_tests(payload):
    root = payload.get('nvme_self_test_log')
    table = root.get('table') if isinstance(root, dict) else None
    if not isinstance(table, list):
        return ()
    return [item for item in table if isinstance(item, dict)]


def _self_test_flag(entry):
    status = entry.get('status')
    if not isinstance(status, dict):
        status = entry.get('self_test_result')
    if not isinstance(status, dict) or not isinstance(status.get('passed'), bool):
        return None
    return 1.0 if status['passed'] else 0.0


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
