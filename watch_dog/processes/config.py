"""TOML configuration for the process and container collector."""
from dataclasses import dataclass
import math
from pathlib import Path
import re
import socket
import sys
import threading
import tomllib

from ..versions import COMPONENTS


class ProcessesConfigError(ValueError):
    pass


PRODUCT_ID = 'watch-dog-processes'
SCHEMA_VERSION = COMPONENTS['processes']['storage_schema']
CONFIG_FILENAME = 'watch-dog-processes.toml'
DEFAULT_TRACKED_SECONDS = 60
DEFAULT_CENSUS_SECONDS = 600
DEFAULT_DOCKER_SECONDS = 30
DEFAULT_SNAPSHOT_RETENTION = 30 * 86400
DEFAULT_EVENT_RETENTION = 90 * 86400
DEFAULT_SAMPLE_RETENTION = 90 * 86400
DEFAULT_TRACKED_TIMEOUT = 20
DEFAULT_CENSUS_TIMEOUT = 30
DEFAULT_DOCKER_TIMEOUT = 10
DEFAULT_MAX_INFLIGHT = 4
CONFIG_FIELDS = {'project_id', 'host_id', 'storage', 'tracked', 'census', 'docker', 'cgroup_io', 'rules'}
CGROUP_IO_FIELDS = {'enabled'}
STORAGE_FIELDS = {
    'path', 'snapshot_retention_seconds', 'event_retention_seconds', 'sample_retention_seconds',
}
SCHEDULE_FIELDS = {'enabled', 'interval_seconds', 'timeout_seconds'}
CENSUS_MODES = ('scanner', 'subscriber', 'mixed')
CENSUS_FIELDS = SCHEDULE_FIELDS | {'mode'}
DOCKER_FIELDS = SCHEDULE_FIELDS | {'max_inflight'}
RULE_FIELDS = {'id', 'enabled', 'systemd_unit', 'executable'}
_UNIT = re.compile(r'^[A-Za-z0-9:_@.+\-]+\.service$')
_RULE_ID = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')


@dataclass(frozen=True)
class StorageSpec:
    path: Path
    snapshot_retention_seconds: int
    event_retention_seconds: int
    sample_retention_seconds: int


@dataclass(frozen=True)
class ScheduleSpec:
    enabled: bool
    interval_seconds: int
    timeout_seconds: int


@dataclass(frozen=True)
class CensusSpec:
    enabled: bool
    interval_seconds: int
    timeout_seconds: int
    mode: str


@dataclass(frozen=True)
class DockerSpec:
    enabled: bool
    interval_seconds: int
    timeout_seconds: int
    max_inflight: int


@dataclass(frozen=True)
class RuleSpec:
    id: str
    enabled: bool
    systemd_unit: str | None
    executable: str | None


@dataclass(frozen=True)
class CgroupIoSpec:
    enabled: bool


@dataclass(frozen=True)
class ProcessesConfig:
    path: Path
    project_id: str
    host_id: str
    platform: str
    storage: StorageSpec
    tracked: ScheduleSpec
    census: CensusSpec
    docker: DockerSpec
    rules: tuple[RuleSpec, ...]
    cgroup_io: CgroupIoSpec = CgroupIoSpec(False)

    def enabled_rules(self):
        return tuple(rule for rule in self.rules if rule.enabled)


def whole_seconds(value, field, *, minimum=1, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or int(value) != value:
        raise ProcessesConfigError(f'{field}: whole number of seconds required')
    value = int(value)
    if maximum is None:
        maximum = threading.TIMEOUT_MAX
    if value < minimum or value > maximum:
        raise ProcessesConfigError(f'{field}: out of range')
    return value


def text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 1000 or '\x00' in value:
        raise ProcessesConfigError(f'{field}: nonempty string required')
    return value.strip()


def default_processes_config_path():
    path = Path.cwd() / CONFIG_FILENAME
    if not path.is_file():
        raise ProcessesConfigError(
            f'default configuration not found: {path}. Create it or pass --config PATH')
    return path


def load_processes_config(path, *, platform=None):
    path = Path(path).resolve()
    platform = sys.platform if platform is None else platform
    try:
        with path.open('rb') as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ProcessesConfigError('cannot read configuration or invalid TOML') from None
    return processes_from_mapping(data, path, platform=platform)


def processes_from_mapping(data, path, *, platform=None):
    """Validate a parsed document. `path` is the logical configuration file."""
    path = Path(path).resolve()
    platform = sys.platform if platform is None else platform
    if not isinstance(data, dict) or set(data) - CONFIG_FIELDS:
        raise ProcessesConfigError('unknown configuration field')
    project_id = text(data.get('project_id'), 'project_id')
    host_raw = data.get('host_id')
    host_id = text(host_raw, 'host_id') if host_raw is not None else _hostname()
    storage = _storage(data.get('storage', {}), path)
    tracked = _schedule(data.get('tracked', {}), 'tracked', DEFAULT_TRACKED_SECONDS, DEFAULT_TRACKED_TIMEOUT)
    census = _census(data.get('census', {}), platform)
    docker = _docker(data.get('docker', {}))
    cgroup_io = _cgroup_io(data.get('cgroup_io', {}))
    rules = _rules(data.get('rules', []), platform)
    if not tracked.enabled and not census.enabled and not docker.enabled:
        raise ProcessesConfigError('at least one of tracked, census, or docker must be enabled')
    return ProcessesConfig(
        path, project_id, host_id, platform, storage, tracked, census, docker, rules, cgroup_io)


def _hostname():
    name = socket.gethostname()
    if not isinstance(name, str) or not name.strip():
        raise ProcessesConfigError('host_id: nonempty string required')
    return name.strip()


def _storage(raw, config_path):
    if not isinstance(raw, dict) or set(raw) - STORAGE_FIELDS:
        raise ProcessesConfigError('storage: unknown field')
    relative = text(raw.get('path', 'data/watch-dog-processes.sqlite3'), 'storage.path')
    target = Path(relative)
    if target.is_absolute():
        resolved = target
    else:
        resolved = (config_path.parent / target).resolve()
    return StorageSpec(
        resolved,
        whole_seconds(raw.get('snapshot_retention_seconds', DEFAULT_SNAPSHOT_RETENTION), 'storage.snapshot_retention_seconds', maximum=100 * 366 * 86400),
        whole_seconds(raw.get('event_retention_seconds', DEFAULT_EVENT_RETENTION), 'storage.event_retention_seconds', maximum=100 * 366 * 86400),
        whole_seconds(raw.get('sample_retention_seconds', DEFAULT_SAMPLE_RETENTION), 'storage.sample_retention_seconds', maximum=100 * 366 * 86400),
    )


def _schedule(raw, name, default_interval, default_timeout):
    if not isinstance(raw, dict) or set(raw) - SCHEDULE_FIELDS:
        raise ProcessesConfigError(f'{name}: unknown field')
    enabled = _bool(raw.get('enabled', True), f'{name}.enabled')
    return ScheduleSpec(
        enabled,
        whole_seconds(raw.get('interval_seconds', default_interval), f'{name}.interval_seconds'),
        whole_seconds(raw.get('timeout_seconds', default_timeout), f'{name}.timeout_seconds'),
    )


def _census(raw, platform):
    if not isinstance(raw, dict) or set(raw) - CENSUS_FIELDS:
        raise ProcessesConfigError('census: unknown field')
    mode = raw.get('mode', 'scanner')
    allowed = ', '.join(CENSUS_MODES)
    if not isinstance(mode, str) or mode not in CENSUS_MODES:
        raise ProcessesConfigError(f'census.mode: expected {allowed}')
    return CensusSpec(
        _bool(raw.get('enabled', True), 'census.enabled'),
        whole_seconds(raw.get('interval_seconds', DEFAULT_CENSUS_SECONDS), 'census.interval_seconds'),
        whole_seconds(raw.get('timeout_seconds', DEFAULT_CENSUS_TIMEOUT), 'census.timeout_seconds'),
        mode,
    )


def _docker(raw):
    if not isinstance(raw, dict) or set(raw) - DOCKER_FIELDS:
        raise ProcessesConfigError('docker: unknown field')
    enabled = _bool(raw.get('enabled', True), 'docker.enabled')
    inflight = raw.get('max_inflight', DEFAULT_MAX_INFLIGHT)
    if isinstance(inflight, bool) or not isinstance(inflight, int) or not 1 <= inflight <= 32:
        raise ProcessesConfigError('docker.max_inflight: out of range')
    return DockerSpec(
        enabled,
        whole_seconds(raw.get('interval_seconds', DEFAULT_DOCKER_SECONDS), 'docker.interval_seconds'),
        whole_seconds(raw.get('timeout_seconds', DEFAULT_DOCKER_TIMEOUT), 'docker.timeout_seconds'),
        inflight,
    )


def _cgroup_io(raw):
    if not isinstance(raw, dict) or set(raw) - CGROUP_IO_FIELDS:
        raise ProcessesConfigError('cgroup_io: unknown field')
    return CgroupIoSpec(_bool(raw.get('enabled', False), 'cgroup_io.enabled'))


def _rules(raw, platform):
    if not isinstance(raw, list):
        raise ProcessesConfigError('rules must be an array')
    rules = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or set(item) - RULE_FIELDS:
            raise ProcessesConfigError(f'rules[{index}]: unknown field')
        rule_id = text(item.get('id'), f'rules[{index}].id')
        if not _RULE_ID.fullmatch(rule_id):
            raise ProcessesConfigError(f'rules[{index}].id: invalid')
        if rule_id in seen or rule_id == 'docker-engine':
            raise ProcessesConfigError(f'rules[{index}].id: duplicate')
        seen.add(rule_id)
        enabled = _bool(item.get('enabled', True), f'rules[{index}].enabled')
        unit = item.get('systemd_unit')
        executable = item.get('executable')
        if unit is not None:
            unit = text(unit, f'rules[{index}].systemd_unit')
            if not _UNIT.fullmatch(unit):
                raise ProcessesConfigError(f'rules[{index}].systemd_unit: invalid')
        if executable is not None:
            executable = text(executable, f'rules[{index}].executable')
        if enabled and platform == 'linux' and unit is None:
            raise ProcessesConfigError(f'rules[{index}]: systemd_unit is required on linux')
        if enabled and platform == 'win32' and (executable is None or not _is_absolute(executable, platform)):
            raise ProcessesConfigError(f'rules[{index}]: absolute executable path is required on windows')
        if enabled and platform == 'linux' and executable is not None and not _is_absolute(executable, platform):
            raise ProcessesConfigError(f'rules[{index}].executable: absolute path required')
        if enabled and unit is None and executable is None:
            raise ProcessesConfigError(f'rules[{index}]: a selector is required')
        rules.append(RuleSpec(rule_id, enabled, unit, executable))
    return tuple(rules)


def _is_absolute(value, platform):
    """Judge the path for the target OS, not for the machine running the check."""
    if platform == 'win32':
        return len(value) >= 3 and value[0].isalpha() and value[1] == ':' and value[2] in '\\/'
    return value.startswith('/') and not value.startswith('//')


def _bool(value, field):
    if not isinstance(value, bool):
        raise ProcessesConfigError(f'{field}: boolean required')
    return value
