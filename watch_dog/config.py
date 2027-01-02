from dataclasses import dataclass
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import ssl
import tempfile
import threading
import tomllib
from urllib.parse import urlsplit


class ConfigError(ValueError):
    pass


CONFIG_FILENAME = 'watch-dog.toml'
CONFIG_FIELDS = {
    'project_id', 'journal_path', 'interval_seconds', 'gap_seconds',
    'timeout_seconds', 'checks', 'log_path', 'export', 'split_utc_hour',
}
CHECK_FIELDS = {'id', 'kind', 'enabled', 'interval_seconds', 'timeout_seconds', 'warn_after_ms'}
EXPORT_FIELDS = {'instance_id', 'root', 'period_seconds'}
# Each value divides the next, and every value is a multiple of the 5-second slot.
ALIGNED_INTERVALS = (5, 10, 30, 60, 300, 600, 1800, 3600)
DEFAULT_MAX_BODY_BYTES = 65536

KINDS = {
    'http': {
        'url', 'expected', 'username', 'password_env', 'ca_file',
        'max_body_bytes', 'strict_body_limit', 'allowed_redirects',
    },
    'ping': {'host'},
    'mysql': {'host', 'port', 'user', 'database', 'password_env', 'ca_file'},
    'redis': {'host', 'port', 'db', 'user', 'password_env', 'tls', 'ca_file', 'roundtrip'},
    'clickhouse': {'url', 'username', 'password_env', 'ca_file'},
    'elasticsearch': {'url', 'index', 'username', 'password_env', 'ca_file'},
    'disk': {'path', 'min_free_bytes', 'min_free_pct'},
    'filesystem': {'path', 'min_free_inodes', 'volume', 'require_rw', 'ext4_errors'},
    'file': {'path'},
    'heartbeat': {'path', 'max_age_seconds'},
    'command': {'argv', 'env', 'cwd', 'max_age_seconds'},
    'datasaver': {
        'path', 'project_id', 'instance_id', 'clock_skew_seconds',
        'stale_export_seconds', 'stale_backup_seconds', 'destinations',
        'integrity_methods', 'restore_methods', 'require_usable', 'require_complete',
    },
}


@dataclass(frozen=True)
class CheckSpec:
    id: str
    kind: str
    enabled: bool
    timeout_seconds: float
    warn_after_ms: float | None
    definition_id: str
    options: dict
    interval_seconds: float | None = None
    interval_explicit: bool = False


@dataclass(frozen=True)
class ExportSpec:
    instance_id: str | None
    root: Path | None
    period_seconds: float | None


@dataclass(frozen=True)
class Config:
    project_id: str
    journal_path: Path
    interval_seconds: float
    gap_seconds: float
    checks: tuple[CheckSpec, ...]
    log_path: Path | None = None
    export: ExportSpec | None = None
    aligned_schedule: bool = False
    split_utc_hour: bool = False


def check_period(config, spec):
    period = getattr(spec, 'interval_seconds', None)
    if period is None:
        return config.interval_seconds
    return period


def freshness_limit(config, spec):
    """Stale threshold. Inherited checks keep gap_seconds; an override scales it."""
    period = check_period(config, spec)
    if not getattr(spec, 'interval_explicit', False):
        return config.gap_seconds
    scaled = config.gap_seconds * period / config.interval_seconds
    return max(period, scaled)


def _require_aligned(value, field, check_id):
    if value in ALIGNED_INTERVALS:
        return
    allowed = ', '.join(str(item) for item in ALIGNED_INTERVALS)
    ident = f'; check {check_id}' if check_id else ''
    raise ConfigError(f'{field}: allowed values are {allowed}{ident}')


def _body_limit(value, field):
    if value == 'auto':
        return 'auto'
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f'{field}: positive integer or "auto" required')
    return value


def _whole_count(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f'{field}: whole number >= 0 required')
    return value


def number(value, field, minimum=0, *, zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f'{field}: finite number required')
    if value < minimum or (not zero and value == minimum):
        raise ConfigError(f'{field}: out of range')
    return value


def text(value, field):
    if not isinstance(value, str) or not value.strip() or len(value) > 1000 or '\x00' in value:
        raise ConfigError(f'{field}: nonempty string required')
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise ConfigError(f'{field}: valid UTF-8 text required') from None
    return value


def timer(value, field):
    value = number(value, field)
    if value > threading.TIMEOUT_MAX:
        raise ConfigError(f'{field}: exceeds platform timer limit')
    return value


def validate_runtime(check):
    """Validate observer prerequisites without contacting monitored services."""
    options = check.options
    if check.kind == 'command':
        cwd = Path(options['cwd'])
        if not cwd.is_dir() or not os.access(cwd, os.R_OK | os.X_OK):
            raise ConfigError(f'check {check.id}: command.cwd is not an accessible directory')
        executable = options['argv'][0]
        if Path(executable).parent != Path('.') or '/' in executable or '\\' in executable:
            executable = str(cwd / executable)
        if shutil.which(executable) is None:
            raise ConfigError(f'check {check.id}: command executable is missing or not executable')
    if 'ca_file' in options:
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=options['ca_file'])
        except (OSError, ValueError):
            raise ConfigError(f'check {check.id}: ca_file is unreadable or contains invalid certificates') from None


def validate_journal_path(path):
    # Use a real temporary write rather than trusting permission bits (ACLs,
    # read-only mounts and full disks can disagree). Never create/truncate the DB.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            with path.open('r+b'):
                pass
        with tempfile.TemporaryFile(dir=path.parent) as probe:
            probe.write(b'0')
            probe.flush()
    except (OSError, ValueError):
        raise ConfigError('journal_path: database or parent directory is not accessible for writing') from None


def validate_log_path(path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not path.is_file():
                raise OSError
            with path.open('ab'):
                pass
        else:
            with tempfile.TemporaryFile(dir=path.parent):
                pass
    except (OSError, ValueError):
        raise ConfigError('log_path: file or parent directory is not writable') from None


def same_path(left, right):
    left, right = Path(left), Path(right)
    if os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve())):
        return True
    try:
        return left.exists() and right.exists() and os.path.samefile(left, right)
    except OSError:
        return False


def reserved_log_paths(config_file, journal):
    journal = Path(journal)
    return (
        Path(config_file),
        journal,
        Path(str(journal) + '-wal'),
        Path(str(journal) + '-shm'),
        Path(str(journal) + '.lock'),
        Path(str(journal) + '.diagnostics.json'),
    )


def _name_list(value, field):
    if not isinstance(value, list) or len(value) > 16:
        raise ConfigError(f'{field}: at most 16 names')
    if field != 'destinations' and not value:
        raise ConfigError(f'{field}: nonempty list required')
    if any(not isinstance(item, str) or not item.strip() or item != item.strip() or len(item) > 200 for item in value):
        raise ConfigError(f'{field}: nonempty names required')
    if len(set(value)) != len(value):
        raise ConfigError(f'{field}: duplicate name')
    return value


def _export_spec(raw, config_path):
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - EXPORT_FIELDS:
        raise ConfigError('unknown export field')
    instance = text(raw['instance_id'], 'export.instance_id') if 'instance_id' in raw else None
    root = (config_path.parent / text(raw['root'], 'export.root')).resolve() if 'root' in raw else None
    period = number(raw['period_seconds'], 'export.period_seconds') if 'period_seconds' in raw else None
    return ExportSpec(instance, root, period)


def load_config(path, *, require_runtime=True):
    path = Path(path).resolve()
    try:
        with path.open('rb') as handle:
            data = tomllib.load(handle)
    except (OSError, ValueError):
        raise ConfigError('cannot read configuration or invalid TOML') from None
    return config_from_mapping(data, path, require_runtime=require_runtime)


def config_from_mapping(data, path, *, require_runtime=True):
    """Validate a parsed document. `path` is the logical configuration file."""
    path = Path(path).resolve()
    if set(data) - CONFIG_FIELDS:
        raise ConfigError('unknown configuration field')
    project = text(data.get('project_id'), 'project_id')
    interval = timer(data.get('interval_seconds', 300), 'interval_seconds')
    gap = number(data.get('gap_seconds', interval * 2), 'gap_seconds')
    if gap < interval:
        raise ConfigError('gap_seconds must be >= interval_seconds')
    split_utc_hour = data.get('split_utc_hour', False)
    if not isinstance(split_utc_hour, bool):
        raise ConfigError('split_utc_hour must be boolean')
    timeout = timer(data.get('timeout_seconds', 5), 'timeout_seconds')
    journal = path.parent / text(data.get('journal_path', 'data/watch-dog.sqlite3'), 'journal_path')
    log_path = (path.parent / text(data['log_path'], 'log_path')).resolve() if 'log_path' in data else None
    raw_checks = data.get('checks', [])
    if not isinstance(raw_checks, list):
        raise ConfigError('checks must be an array')
    ids, checks, explicit = set(), [], []
    for raw in raw_checks:
        if not isinstance(raw, dict):
            raise ConfigError('check must be a table')
        cid = text(raw.get('id'), 'check.id')
        kind = raw.get('kind')
        if cid in ids or not isinstance(kind,str) or kind not in KINDS:
            raise ConfigError('duplicate check id or unknown kind')
        ids.add(cid)
        if set(raw) - KINDS[kind] - CHECK_FIELDS:
            raise ConfigError(f'check {cid}: unknown field')
        enabled = raw.get('enabled', True)
        if not isinstance(enabled, bool):
            raise ConfigError('enabled must be boolean')
        deadline = timer(raw.get('timeout_seconds', timeout), 'check.timeout_seconds')
        if 'interval_seconds' in raw:
            check_interval = timer(raw['interval_seconds'], f'checks.{cid}.interval_seconds')
            explicit.append((cid, check_interval))
        else:
            check_interval = interval
        warn = raw.get('warn_after_ms')
        if warn is not None:
            number(warn, 'warn_after_ms')
            if warn / 1000 > deadline:
                raise ConfigError(f'check {cid}: warn_after_ms must not exceed timeout_seconds * 1000')
        options = {k: v for k, v in raw.items() if k in KINDS[kind]}
        if kind in ('disk', 'file', 'heartbeat', 'datasaver'):
            p = options.get('path', '.') if kind == 'disk' else options.get('path')
            options['path'] = str((path.parent / text(p, 'check.path')).resolve())
        if kind == 'filesystem':
            from .metrics.config import MetricsConfigError, normalize_mount_path
            try:
                options['path'] = normalize_mount_path(options.get('path'), f'checks.{cid}.path')
            except MetricsConfigError as exc:
                raise ConfigError(str(exc)) from None
            if 'min_free_inodes' in options:
                options['min_free_inodes'] = _whole_count(
                    options['min_free_inodes'], f'checks.{cid}.min_free_inodes')
            if 'volume' in options:
                options['volume'] = text(options['volume'], f'checks.{cid}.volume')
            for field in ('require_rw', 'ext4_errors'):
                if field in options and not isinstance(options[field], bool):
                    raise ConfigError(f'checks.{cid}.{field} must be boolean')
            watching = (
                'min_free_inodes' in options
                or 'volume' in options
                or options.get('require_rw') is True
                or options.get('ext4_errors') is True
            )
            if not watching:
                raise ConfigError(
                    f'check {cid}: filesystem check needs an explicit condition')
        if kind == 'datasaver':
            text(options.get('project_id'), 'check.project_id')
            text(options.get('instance_id'), 'check.instance_id')
            if 'clock_skew_seconds' in options:
                number(options['clock_skew_seconds'], 'clock_skew_seconds', zero=True)
            for field in ('stale_export_seconds', 'stale_backup_seconds'):
                if field in options:
                    number(options[field], field, zero=True)
            for field in ('destinations', 'integrity_methods', 'restore_methods'):
                if field in options:
                    options[field] = _name_list(options[field], field)
            for field in ('require_usable', 'require_complete'):
                if field in options and not isinstance(options[field], bool):
                    raise ConfigError(f'{field} must be boolean')
        if kind == 'command':
            argv = options.get('argv')
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x and '\x00' not in x for x in argv):
                raise ConfigError('command.argv must be a nonempty string array')
            options['cwd'] = str((path.parent / text(options.get('cwd', '.'), 'command.cwd')).resolve())
            env = options.get('env', [])
            if not isinstance(env, list) or not all(isinstance(x, str) and x.isidentifier() for x in env):
                raise ConfigError('command.env must contain environment variable names')
            if require_runtime and enabled and any(x not in os.environ for x in env):
                raise ConfigError('command.env: missing environment variable')
        if kind == 'ping':
            host = text(options.get('host'), f'checks.{cid}.host')
            if host.startswith('[') and host.endswith(']') and len(host) > 2:
                options['host'] = host[1:-1]
        if kind == 'http':
            if 'max_body_bytes' in options:
                options['max_body_bytes'] = _body_limit(options['max_body_bytes'], f'checks.{cid}.max_body_bytes')
            if 'strict_body_limit' in options:
                if not isinstance(options['strict_body_limit'], bool):
                    raise ConfigError(f'checks.{cid}.strict_body_limit must be boolean')
            if options.get('strict_body_limit') and options.get('max_body_bytes', DEFAULT_MAX_BODY_BYTES) == 'auto':
                raise ConfigError(
                    f'checks.{cid}.strict_body_limit requires a finite max_body_bytes; "auto" is not allowed',
                )
            if 'allowed_redirects' in options:
                redirects = options['allowed_redirects']
                if (
                    isinstance(redirects, bool)
                    or not isinstance(redirects, int)
                    or redirects < 0
                    or redirects > 20
                ):
                    raise ConfigError(
                        f'checks.{cid}.allowed_redirects must be an integer from 0 to 20',
                    )
        if kind in ('http', 'clickhouse', 'elasticsearch'):
            url = text(options.get('url'), 'check.url')
            u = urlsplit(url)
            if any(c.isspace() or ord(c) < 32 for c in url):
                raise ConfigError('url must not contain whitespace or control characters')
            try:
                if u.port is not None and not 1 <= u.port <= 65535:
                    raise ValueError
            except ValueError:
                raise ConfigError('url: invalid port') from None
            if u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password or u.fragment:
                raise ConfigError('url must be HTTP(S), without credentials or fragment')
            try:
                u.hostname.encode('idna')
            except UnicodeError as exc:
                raise ConfigError('url: hostname is not a valid internationalized domain name') from exc
            if u.query:
                raise ConfigError('url query is not supported; do not embed secrets in urls')
        for field in ('min_free_bytes', 'min_free_pct', 'max_age_seconds'):
            if field in options:
                number(options[field], field, zero=True)
        if options.get('min_free_pct', 0) > 100:
            raise ConfigError('min_free_pct must not exceed 100')
        for field, default in [('port', 3306 if kind == 'mysql' else 6379), ('db', 0)]:
            if kind in ('mysql', 'redis') and (field == 'port' or kind == 'redis'):
                v = options.get(field, default)
                if isinstance(v, bool) or not isinstance(v, int) or v < (1 if field == 'port' else 0) or (field == 'port' and v > 65535):
                    raise ConfigError(f'invalid {field}')
        for field in ('tls', 'roundtrip'):
            if field in options and not isinstance(options[field], bool):
                raise ConfigError(f'{field} must be boolean')
        if 'password_env' in options:
            env = text(options['password_env'], 'password_env')
            if not env.isidentifier() or (require_runtime and enabled and env not in os.environ):
                raise ConfigError('password_env: missing or invalid environment variable name')
        for field in ('expected', 'host', 'user', 'username', 'database', 'index'):
            if field in options:
                text(options[field], field)
        if 'ca_file' in options:
            options['ca_file'] = str((path.parent / text(options['ca_file'], 'ca_file')).resolve())
        if require_runtime and enabled and kind in ('mysql', 'redis'):
            module = 'pymysql' if kind == 'mysql' else 'redis'
            if importlib.util.find_spec(module) is None:
                raise ConfigError(f'{kind}: optional driver is missing; install extra {kind}')
        identity = {'check': raw, 'options': options, 'interval': interval, 'gap': gap, 'timeout': deadline}
        definition = hashlib.sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).hexdigest()
        checks.append(CheckSpec(
            cid, kind, enabled, deadline, warn, definition, options, check_interval, 'interval_seconds' in raw,
        ))
    if explicit:
        _require_aligned(interval, 'interval_seconds', None)
        for cid, check_interval in explicit:
            _require_aligned(check_interval, f'checks.{cid}.interval_seconds', cid)
    config = Config(
        project, journal.resolve(), interval, gap, tuple(checks), log_path,
        _export_spec(data.get('export'), path), bool(explicit), split_utc_hour,
    )
    if config.log_path is not None and any(same_path(config.log_path, item) for item in reserved_log_paths(path, config.journal_path)):
        raise ConfigError('log_path: overlaps the journal, its sidecars, lock, or configuration')
    if require_runtime:
        for check in checks:
            if check.enabled:
                validate_runtime(check)
        validate_journal_path(config.journal_path)
        if config.log_path is not None:
            validate_log_path(config.log_path)
    return config
