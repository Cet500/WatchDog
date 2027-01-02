"""TOML configuration for the system-metrics collector."""
from dataclasses import dataclass
import math
from pathlib import Path
import re
import threading
import tomllib

from ..versions import COMPONENTS


class MetricsConfigError(ValueError):
    pass


PRODUCT_ID = 'watch-dog-metrics'
SCHEMA_VERSION = COMPONENTS['metrics']['storage_schema']
# SATA PHY event log identifiers defined by the specification. Vendor ids are omitted.
SMART_PHY_IDS = (
    0x0001, 0x0002, 0x0003, 0x0004, 0x0005, 0x0006, 0x0007,
    0x0008, 0x0009, 0x000A, 0x000B, 0x000D, 0x000F, 0x0010, 0x0012, 0x0013,
)


def smart_phy_metric(phy_id):
    return f'smart.phy_{phy_id:04x}'


CONFIG_FILENAME = 'watch-dog-metrics.toml'
HOST_TARGET = 'host'
GROUPS = (
    'cpu', 'memory', 'swap', 'volumes',
    'disk', 'swap_activity', 'network', 'cores', 'temperature', 'smart',
    'pressure',
)
SERIES_BY_GROUP = {
    'cpu': ('cpu.utilization',),
    'memory': ('memory.available', 'memory.used'),
    'swap': ('swap.used',),
    'volumes': (
        'volume.free', 'volume.available',
        'volume.inodes_total', 'volume.inodes_free',
        'volume.mount_rw',
        'volume.ext4_errors', 'volume.ext4_first_error_time', 'volume.ext4_last_error_time',
    ),
    'disk': (
        'disk.read_bytes_per_second', 'disk.write_bytes_per_second',
        'disk.read_latency_seconds', 'disk.write_latency_seconds',
        'disk.read_completions', 'disk.write_completions',
        'disk.read_time_seconds', 'disk.write_time_seconds',
        'disk.read_time_completions', 'disk.write_time_completions',
        'disk.read_operations_per_second', 'disk.write_operations_per_second',
        'disk.coverage_seconds',
        'disk.in_flight',
        'disk.weighted_time_seconds', 'disk.queue_coverage_seconds', 'disk.average_queue',
        'disk.io_time_seconds', 'disk.io_coverage_seconds', 'disk.utilization',
        'disk.discard_completions', 'disk.discard_time_seconds', 'disk.discard_time_completions',
        'disk.flush_completions', 'disk.flush_time_seconds', 'disk.flush_time_completions',
    ),
    'swap_activity': ('swap.in_bytes_per_second', 'swap.out_bytes_per_second'),
    'network': (
        'net.rx_bytes_per_second', 'net.tx_bytes_per_second',
        'net.rx_errors_per_second', 'net.tx_errors_per_second',
        'net.group.rx_bytes_per_second', 'net.group.tx_bytes_per_second',
    ),
    'cores': ('cpu.core.utilization',),
    'temperature': ('temperature.celsius', 'temperature.max_celsius'),
    'smart': (
        'smart.passed',
        'smart.reallocated', 'smart.pending', 'smart.media_errors',
        'smart.crc_errors', 'smart.command_timeouts', 'smart.uncorrectable',
        'smart.power_on_hours', 'smart.power_cycles',
        'smart.temperature_celsius', 'smart.wear_used_percent',
        'smart.unsafe_shutdowns', 'smart.self_test',
        *tuple(smart_phy_metric(phy_id) for phy_id in SMART_PHY_IDS),
    ),
}


def _pressure_series():
    """Twenty host PSI series. System CPU full is not one of them."""
    names = []
    for resource, modes in (
            ('cpu', ('some',)),
            ('memory', ('some', 'full')),
            ('io', ('some', 'full'))):
        for mode in modes:
            for field in ('avg10', 'avg60', 'avg300', 'total_seconds'):
                names.append(f'pressure.{resource}.{mode}.{field}')
    return tuple(names)


SERIES_BY_GROUP['pressure'] = _pressure_series()
UNITS = {
    'cpu.utilization': 'percent',
    'memory.available': 'bytes',
    'memory.used': 'bytes',
    'swap.used': 'bytes',
    'volume.free': 'bytes',
    'volume.available': 'count',
    'volume.inodes_total': 'count',
    'volume.inodes_free': 'count',
    'volume.mount_rw': 'count',
    'volume.ext4_errors': 'count',
    'volume.ext4_first_error_time': 'seconds',
    'volume.ext4_last_error_time': 'seconds',
    'disk.read_bytes_per_second': 'bytes_per_second',
    'disk.write_bytes_per_second': 'bytes_per_second',
    'disk.read_latency_seconds': 'seconds',
    'disk.write_latency_seconds': 'seconds',
    'disk.read_completions': 'count',
    'disk.write_completions': 'count',
    'disk.read_time_seconds': 'seconds',
    'disk.write_time_seconds': 'seconds',
    'disk.read_time_completions': 'count',
    'disk.write_time_completions': 'count',
    'disk.read_operations_per_second': 'per_second',
    'disk.write_operations_per_second': 'per_second',
    'disk.coverage_seconds': 'seconds',
    'disk.in_flight': 'count',
    'disk.weighted_time_seconds': 'seconds',
    'disk.queue_coverage_seconds': 'seconds',
    'disk.average_queue': 'requests',
    'disk.io_time_seconds': 'seconds',
    'disk.io_coverage_seconds': 'seconds',
    'disk.utilization': 'ratio',
    'disk.discard_completions': 'count',
    'disk.discard_time_seconds': 'seconds',
    'disk.discard_time_completions': 'count',
    'disk.flush_completions': 'count',
    'disk.flush_time_seconds': 'seconds',
    'disk.flush_time_completions': 'count',
    'swap.in_bytes_per_second': 'bytes_per_second',
    'swap.out_bytes_per_second': 'bytes_per_second',
    'net.rx_bytes_per_second': 'bytes_per_second',
    'net.tx_bytes_per_second': 'bytes_per_second',
    'net.rx_errors_per_second': 'per_second',
    'net.tx_errors_per_second': 'per_second',
    'cpu.core.utilization': 'percent',
    'temperature.celsius': 'celsius',
    'temperature.max_celsius': 'celsius',
    'net.group.rx_bytes_per_second': 'bytes_per_second',
    'net.group.tx_bytes_per_second': 'bytes_per_second',
    'smart.passed': 'count',
    'smart.reallocated': 'count',
    'smart.pending': 'count',
    'smart.media_errors': 'count',
    'smart.crc_errors': 'count',
    'smart.command_timeouts': 'count',
    'smart.uncorrectable': 'count',
    'smart.power_on_hours': 'hours',
    'smart.power_cycles': 'count',
    'smart.temperature_celsius': 'celsius',
    'smart.wear_used_percent': 'percent',
    'smart.unsafe_shutdowns': 'count',
    'smart.self_test': 'count',
}
for _phy_id in SMART_PHY_IDS:
    UNITS[smart_phy_metric(_phy_id)] = 'count'
SMART_CUMULATIVE = frozenset(
    metric for metric in SERIES_BY_GROUP['smart']
    if metric not in {'smart.passed', 'smart.temperature_celsius', 'smart.self_test'})
for _metric in SERIES_BY_GROUP['pressure']:
    UNITS[_metric] = 'seconds' if _metric.endswith('total_seconds') else 'percent'
DEFAULT_INTERVALS = {
    'cpu': 5, 'memory': 5, 'swap': 5, 'volumes': 60,
    'disk': 5, 'swap_activity': 5, 'network': 5, 'cores': 5,
    'temperature': 30, 'smart': 3600, 'pressure': 5,
}
DEFAULT_RETENTION_SECONDS = 31536000
DEFAULT_STAGE_PAIRS = (
    (0, 5),
    (14400, 10),
    (43200, 30),
    (86400, 60),
    (1296000, 300),
    (2592000, 1800),
)
_COMMON_GROUP_FIELDS = {'enabled', 'interval_seconds'}
_EXTRA_GROUP_FIELDS = {
    'volumes': {'include'},
    'disk': {'include'},
    'network': {'include', 'external', 'docker'},
    'temperature': {'exclude'},
}
GROUP_FIELDS = {
    name: _COMMON_GROUP_FIELDS | _EXTRA_GROUP_FIELDS.get(name, set())
    for name in GROUPS
}
CONFIG_FIELDS = {'storage', *GROUPS}
STORAGE_FIELDS = {'path', 'retention_seconds', 'stages'}
STAGE_FIELDS = {'start_age_seconds', 'bucket_seconds'}
_DRIVE = re.compile(r'^([A-Za-z]):(?:[\\/]+(.*))?$')


@dataclass(frozen=True)
class Stage:
    start_age_seconds: int
    bucket_seconds: int


@dataclass(frozen=True)
class GroupSpec:
    name: str
    enabled: bool
    interval_seconds: int


@dataclass(frozen=True)
class StorageSpec:
    path: Path
    retention_seconds: int
    stages: tuple[Stage, ...]


@dataclass(frozen=True)
class MetricsConfig:
    path: Path
    storage: StorageSpec
    groups: tuple[GroupSpec, ...]
    volume_include: tuple[str, ...] | None
    network_include: tuple[str, ...] | None
    disk_include: tuple[str, ...] | None = None
    network_external: tuple[str, ...] | None = None
    network_docker: tuple[str, ...] | None = None
    temperature_exclude: tuple[str, ...] = ()

    def group(self, name):
        for item in self.groups:
            if item.name == name:
                return item
        raise KeyError(name)


def whole_seconds(value, field, *, minimum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or int(value) != value:
        raise MetricsConfigError(f'{field}: whole number of seconds required')
    value = int(value)
    if value < minimum:
        raise MetricsConfigError(f'{field}: out of range')
    return value


def group_enabled_by_default(name):
    """Pressure stays off until the file sets enabled = true."""
    return name != 'pressure'


def collection_period(value, field):
    value = whole_seconds(value, field, minimum=1)
    if value > threading.TIMEOUT_MAX:
        raise MetricsConfigError(f'{field}: exceeds platform timer limit')
    return value


def effective_stages(interval_seconds, stages):
    """Raw collection step, then stages whose width is a multiple of that step."""
    selected = [Stage(0, interval_seconds)]
    last_width = interval_seconds
    last_age = 0
    for stage in stages:
        if stage.bucket_seconds % interval_seconds != 0 or stage.bucket_seconds <= last_width:
            continue
        if stage.start_age_seconds < last_age:
            continue
        selected.append(stage)
        last_width = stage.bucket_seconds
        last_age = stage.start_age_seconds
    return tuple(selected)


def default_metrics_config_path():
    path = Path.cwd() / CONFIG_FILENAME
    if not path.is_file():
        raise MetricsConfigError(
            f'default configuration not found: {path}. Create it or pass --config PATH')
    return path


def load_metrics_config(path):
    path = Path(path).resolve()
    try:
        with path.open('rb') as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise MetricsConfigError('cannot read configuration or invalid TOML') from None
    return metrics_from_mapping(data, path)


def metrics_from_mapping(data, path):
    """Validate a parsed document. `path` is the logical configuration file."""
    path = Path(path).resolve()
    if not isinstance(data, dict) or set(data) - CONFIG_FIELDS:
        raise MetricsConfigError('unknown configuration field')
    storage = _storage(data.get('storage', {}), path)
    groups = []
    for name in GROUPS:
        raw = data.get(name, {})
        if not isinstance(raw, dict) or set(raw) - GROUP_FIELDS[name]:
            raise MetricsConfigError(f'{name}: unknown field')
        enabled = raw.get('enabled', group_enabled_by_default(name))
        if not isinstance(enabled, bool):
            raise MetricsConfigError(f'{name}.enabled: boolean required')
        interval = collection_period(raw.get('interval_seconds', DEFAULT_INTERVALS[name]), f'{name}.interval_seconds')
        groups.append(GroupSpec(name, enabled, interval))
    include = _include(data.get('volumes', {}).get('include', None))
    network = data.get('network', {})
    disk = _names(data.get('disk', {}).get('include'), 'disk.include')
    excluded = _names(data.get('temperature', {}).get('exclude'), 'temperature.exclude')
    return MetricsConfig(
        path, storage, tuple(groups), include,
        _names(network.get('include'), 'network.include'), disk,
        _names(network.get('external'), 'network.external'),
        _names(network.get('docker'), 'network.docker'),
        () if excluded is None else excluded)


def _storage(raw, config_path):
    if not isinstance(raw, dict) or set(raw) - STORAGE_FIELDS:
        raise MetricsConfigError('storage: unknown field')
    relative = raw.get('path', 'data/watch-dog-metrics.sqlite3')
    if not isinstance(relative, str) or not relative.strip() or '\x00' in relative or len(relative) > 1000:
        raise MetricsConfigError('storage.path: nonempty path required')
    location = Path(relative)
    if not location.is_absolute():
        location = config_path.parent / location
    stages = _stages(raw.get('stages'))
    retention = whole_seconds(
        raw.get('retention_seconds', DEFAULT_RETENTION_SECONDS), 'storage.retention_seconds', minimum=1)
    return StorageSpec(location.resolve(), retention, stages)


def _stages(raw):
    if raw is None:
        return tuple(Stage(age, width) for age, width in DEFAULT_STAGE_PAIRS)
    if not isinstance(raw, list):
        raise MetricsConfigError('storage.stages: array required')
    stages = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - STAGE_FIELDS:
            raise MetricsConfigError('storage.stages: unknown field')
        age = whole_seconds(item.get('start_age_seconds'), 'storage.stages.start_age_seconds', minimum=0)
        width = whole_seconds(item.get('bucket_seconds'), 'storage.stages.bucket_seconds', minimum=1)
        if stages and age <= stages[-1].start_age_seconds:
            raise MetricsConfigError('storage.stages: start_age_seconds must increase')
        if stages and (width <= stages[-1].bucket_seconds or width % stages[-1].bucket_seconds != 0):
            raise MetricsConfigError('storage.stages: each bucket width must be a multiple of the previous width')
        stages.append(Stage(age, width))
    return tuple(stages)


def _names(raw, field):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise MetricsConfigError(f'{field}: array required')
    chosen = []
    seen = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip() or '\x00' in item or len(item) > 200:
            raise MetricsConfigError(f'{field}: nonempty name required')
        text = item.strip()
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        chosen.append(text)
    return tuple(chosen)


def _include(raw):
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise MetricsConfigError('volumes.include: array required')
    chosen = []
    seen = set()
    for item in raw:
        norm = _volume_token(item)
        key = norm.casefold() if len(norm) >= 3 and norm[1:3] == ':\\' else norm
        if key in seen:
            continue
        seen.add(key)
        chosen.append(norm)
    return tuple(chosen)


def _volume_token(value):
    return normalize_mount_path(value, 'volumes.include')


def normalize_mount_path(value, field):
    """Absolute local mount path. Network paths and relative paths are rejected."""
    if not isinstance(value, str) or not value.strip() or '\x00' in value or len(value) > 1000:
        raise MetricsConfigError(f'{field}: nonempty path required')
    text = value.strip()
    if text.startswith('\\\\') or text.startswith('//'):
        raise MetricsConfigError(f'{field}: network path is not a local volume')
    drive = _DRIVE.fullmatch(text)
    if drive:
        letter, rest = drive.group(1), drive.group(2) or ''
        parts = [part for part in re.split(r'[\\/]+', rest) if part not in ('', '.')]
        tail = '\\'.join(_collapse(parts, field))
        return f'{letter.upper()}:\\{tail}'
    if text.startswith('/'):
        parts = [part for part in text.split('/') if part not in ('', '.')]
        tail = '/'.join(_collapse(parts, field))
        return '/' + tail if tail else '/'
    raise MetricsConfigError(f'{field}: absolute mount path or drive letter required')


def _collapse(parts, field):
    stack = []
    for part in parts:
        if part == '..':
            if not stack:
                raise MetricsConfigError(f'{field}: path escapes its root')
            stack.pop()
        else:
            stack.append(part)
    return stack
