"""In-place Windows workstation kit for one user. No install, no source copy."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib

KIT = Path(__file__).resolve().parent
REPO = KIT.parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

NAMES = ('core', 'metrics')
COMMANDS = (
    'start', 'stop', 'restart', 'check', 'status', 'visual',
    'edit-core', 'edit-metrics', 'login-on', 'login-off', 'update',
)
LOGIN_NAME = 'watchdog-workstation.lnk'
LOGIN_MARK = 'WatchDog workstation'
LOCAL_CORE_KINDS = frozenset({'disk'})
NETWORK_CORE_KINDS = frozenset({
    'http', 'ping', 'mysql', 'redis', 'clickhouse', 'elasticsearch', 'datasaver',
})
ALLOWED_METRIC_GROUPS = frozenset({'cpu', 'memory', 'volumes'})
STOP_WAIT_SECONDS, START_WAIT_SECONDS, POLL_SECONDS, NEXT_STORE_LIMIT = 15, 8, 0.15, 99
LOCK_RETRY_ATTEMPTS, LOCK_RETRY_PAUSE = 10, 0.02
SECRET_KEYS = frozenset({'password', 'passwd', 'token', 'secret', 'api_key'})
SHORTCUT_GUIDE = 'tools/workstation/SHORTCUT.md'
C_ROOT_MESSAGE = 'Проверка Core должна смотреть только диск C:.'
METRICS_C_MESSAGE = 'Metrics должны измерять только том C:.'
NETWORK_VOLUME_MESSAGE = 'Сетевой том в профиле станции запрещён.'
STORE_PROFILE_MESSAGE = 'Путь базы станции должен оставаться внутри data текущего профиля.'
STORE_NETWORK_MESSAGE = 'Сетевой путь базы в профиле станции запрещён.'


class KitError(Exception):
    pass


def windows_c_volume_root(value):
    """True for a raw Windows C: root spelling. Does not resolve filesystem paths."""
    if not isinstance(value, str) or '\x00' in value:
        return False
    if len(value) != 3 or value[1] != ':' or value[2] not in '\\/':
        return False
    return value[0] in 'Cc'


def raw_network_path(value):
    return isinstance(value, str) and value.startswith(('\\\\', '//'))


def store_path_is_network(value):
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    return raw_network_path(stripped) or stripped.lower().startswith('file:')


def raw_store_value(value, label):
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise KitError(label + ': нужен локальный путь внутри data профиля.')
    return value.strip()


def resolved_store_path(raw, config_path):
    location = Path(raw)
    if not location.is_absolute():
        location = Path(config_path).parent / location
    return location.resolve()


def store_inside_profile_data(path, data_root):
    resolved = os.path.normcase(str(Path(path).resolve()))
    root = os.path.normcase(str(Path(data_root).resolve()))
    if resolved == root:
        return False
    try:
        common = os.path.commonpath([resolved, root])
    except ValueError:
        return False
    return os.path.normcase(common) == root


def reject_foreign_store_paths(layout, core_data=None, metrics_data=None):
    if core_data is None:
        core_data = read_toml(layout.config('core'))
    if metrics_data is None:
        metrics_data = read_toml(layout.config('metrics'))
    core_raw = raw_store_value(core_data.get('journal_path', 'data/watch-dog.sqlite3'), 'journal_path')
    storage = metrics_data.get('storage', {})
    if storage in (None, {}):
        storage = {}
    if not isinstance(storage, dict):
        raise KitError('storage.path: нужен локальный путь внутри data профиля.')
    metrics_raw = raw_store_value(storage.get('path', 'data/watch-dog-metrics.sqlite3'), 'storage.path')
    for raw, config_path in (
        (core_raw, layout.config('core')),
        (metrics_raw, layout.config('metrics')),
    ):
        if store_path_is_network(raw):
            raise KitError(STORE_NETWORK_MESSAGE)
        try:
            resolved = resolved_store_path(raw, config_path)
        except (OSError, RuntimeError, ValueError):
            raise KitError(STORE_PROFILE_MESSAGE) from None
        if store_path_is_network(str(resolved)):
            raise KitError(STORE_NETWORK_MESSAGE)
        if not store_inside_profile_data(resolved, layout.data):
            raise KitError(STORE_PROFILE_MESSAGE)


def loaded_windows_c_root(value):
    """True when a loaded Windows path is the C: root, without Path.resolve()."""
    text = str(value)
    if windows_c_volume_root(text):
        return True
    normalized = os.path.normcase(text).replace('/', '\\')
    return normalized == 'c:\\'


@dataclass
class Layout:
    repo: Path
    kit: Path
    data: Path
    startup: Path | None = None

    @property
    def state(self):
        return self.data / 'state'

    def config(self, name):
        return self.data / (name + '.toml')

    def template(self, name):
        return self.kit / (name + '.toml')

    def lock_path(self, name):
        return self.state / (name + '.lock')

    def ready_path(self, name):
        return self.state / (name + '.ready')

    def settings_path(self):
        return self.state / 'settings.id'

    def stop_path(self, name):
        return self.state / (name + '.stop')

    def log_path(self, name):
        return self.state / (name + '.log')


def default_layout():
    return Layout(repo=REPO, kit=KIT, data=REPO / 'data' / 'workstation')


def default_startup_dir():
    appdata = os.environ.get('APPDATA', '')
    if not appdata:
        raise KitError('Не найден каталог профиля пользователя для автозагрузки.')
    return Path(appdata) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup'


def _lock_handle(handle, unlock=False):
    if os.name == 'nt':
        import msvcrt
        mode = msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK
        msvcrt.locking(handle.fileno(), mode, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


class FileLock:
    """Exclusive lock on one byte. Released by the OS if the holder exits."""

    def __init__(self, path):
        self.path = Path(path)
        self.file = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open('a+b')
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            _lock_handle(handle)
        except OSError:
            handle.close()
            return False
        self.file = handle
        return True

    def acquire_retry(self, attempts=LOCK_RETRY_ATTEMPTS):
        for index in range(attempts):
            if self.acquire():
                return True
            if index + 1 < attempts:
                time.sleep(LOCK_RETRY_PAUSE)
        return False

    def release(self):
        handle, self.file = self.file, None
        if handle is None:
            return
        try:
            handle.seek(0)
            _lock_handle(handle, unlock=True)
        finally:
            handle.close()


def lock_held(path):
    path = Path(path)
    if not path.is_file():
        return False
    handle = None
    try:
        handle = path.open('r+b')
        handle.seek(0)
        _lock_handle(handle)
        handle.seek(0)
        _lock_handle(handle, unlock=True)
        return False
    except OSError:
        return True
    finally:
        if handle is not None:
            handle.close()


class Runtime:
    def __init__(self):
        self.sleep = time.sleep
        self.monotonic = time.monotonic
        self.spawn = subprocess.Popen
        self.stop_wait = STOP_WAIT_SECONDS
        self.start_wait = START_WAIT_SECONDS


def configs_present(layout):
    return layout.config('core').is_file() and layout.config('metrics').is_file()


def ensure_storage(layout):
    try:
        layout.data.mkdir(parents=True, exist_ok=True)
        layout.state.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise KitError('Не удалось открыть каталог данных станции: ' + str(layout.data)) from exc
    for name in NAMES:
        target = layout.config(name)
        if not target.is_file():
            source = layout.template(name)
            if not source.is_file():
                raise KitError('Нет шаблона ' + source.name)
            target.write_bytes(source.read_bytes())


def read_toml(path):
    try:
        with Path(path).open('rb') as handle:
            data = tomllib.load(handle)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise KitError('Не удалось прочитать TOML: ' + Path(path).name) from exc
    if not isinstance(data, dict):
        raise KitError('TOML должен быть таблицей: ' + Path(path).name)
    return data


def reject_network_targets(core_data, metrics_data):
    checks = core_data.get('checks', [])
    if not isinstance(checks, list):
        raise KitError('Core checks must be an array')
    for item in checks:
        if not isinstance(item, dict):
            raise KitError('Core check must be a table')
        kind = item.get('kind')
        enabled = item.get('enabled', True)
        if enabled and kind not in LOCAL_CORE_KINDS:
            message = ('В профиле станции нельзя включать сетевые проверки.'
                       if kind in NETWORK_CORE_KINDS else
                       'В профиле станции разрешена только локальная проверка диска C:.')
            raise KitError(message)
        if enabled and kind == 'disk':
            raw_path = item.get('path', '.')
            if raw_network_path(raw_path):
                raise KitError(NETWORK_VOLUME_MESSAGE)
            if not windows_c_volume_root(raw_path):
                raise KitError(C_ROOT_MESSAGE)
    network = metrics_data.get('network', {})
    if isinstance(network, dict) and network.get('enabled', False):
        raise KitError('В профиле станции нельзя включать сетевые метрики.')
    volumes = metrics_data.get('volumes', {})
    include = volumes.get('include') if isinstance(volumes, dict) else None
    if include and any(raw_network_path(item) for item in include):
        raise KitError(NETWORK_VOLUME_MESSAGE)
    if not isinstance(include, list) or len(include) != 1 or not windows_c_volume_root(include[0]):
        raise KitError(METRICS_C_MESSAGE)


def reject_heavy_profile(core, metrics):
    enabled = [item for item in core.checks if item.enabled]
    if len(enabled) != 1 or enabled[0].kind != 'disk':
        raise KitError('В профиле станции нужна одна проверка свободного места на C:.')
    loaded_path = enabled[0].options.get('path', '')
    # Raw C: is checked before load. Path.resolve() treats C: as a filename on POSIX.
    if os.name == 'nt' and not loaded_windows_c_root(loaded_path):
        raise KitError(C_ROOT_MESSAGE)
    if any(group.enabled and group.name not in ALLOWED_METRIC_GROUPS for group in metrics.groups):
        raise KitError('В профиле станции разрешены только CPU, память и том C:.')
    if not all(metrics.group(name).enabled for name in ALLOWED_METRIC_GROUPS):
        raise KitError('В профиле станции должны быть включены CPU, память и том C:.')
    if metrics.volume_include != ('C:\\',):
        raise KitError(METRICS_C_MESSAGE)


def load_pair(layout):
    from watch_dog.config import load_config
    from watch_dog.metrics.config import load_metrics_config
    from watch_dog.metrics.sources import require_psutil

    if not configs_present(layout):
        raise KitError('Нет рабочих конфигов. Сначала выполните check.')
    core_data = read_toml(layout.config('core'))
    metrics_data = read_toml(layout.config('metrics'))
    reject_network_targets(core_data, metrics_data)
    reject_foreign_store_paths(layout, core_data, metrics_data)
    try:
        core = load_config(layout.config('core'), require_runtime=False)
        metrics = load_metrics_config(layout.config('metrics'))
        require_psutil(metrics)
    except Exception as exc:
        raise KitError('Конфиг станции нельзя прочитать.') from exc
    reject_heavy_profile(core, metrics)
    return core, metrics


def same_store(left, right):
    left, right = Path(left), Path(right)
    if os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve())):
        return True
    try:
        return left.exists() and right.exists() and os.path.samefile(left, right)
    except OSError:
        return False


def core_store_issue(core):
    from watch_dog.journal import READABLE_SCHEMAS
    from watch_dog.storage import connect_database

    if not core.journal_path.exists():
        return None
    try:
        with closing(connect_database(core.journal_path, readonly=True)) as conn:
            meta = dict(conn.execute('SELECT key,value FROM metadata'))
    except (OSError, sqlite3.Error):
        return 'Журнал Core существует, но его нельзя прочитать. Файл сохранён.'
    if meta.get('project_id') != core.project_id or meta.get('schema_version') not in READABLE_SCHEMAS:
        return 'Журнал Core не совпадает с project_id или схемой. Файл сохранён.'
    return None


def metrics_store_issue(metrics):
    from watch_dog.metrics.config import SERIES_BY_GROUP, effective_stages
    from watch_dog.metrics.reader import _open
    from watch_dog.metrics.storage import MetricsStorageError

    path = metrics.storage.path
    if not path.exists():
        return None
    try:
        with closing(_open(path)) as conn:
            saved = {metric: (interval, json.loads(profile))
                     for metric, interval, profile in conn.execute(
                         'SELECT metric, interval_seconds, profile FROM series')}
            windows = {row[0] for row in conn.execute('SELECT DISTINCT metric FROM windows')}
    except (OSError, sqlite3.Error, MetricsStorageError, json.JSONDecodeError, ValueError):
        return 'База Metrics существует, но её нельзя прочитать. Файл сохранён.'
    for group in metrics.groups:
        if not group.enabled:
            continue
        stages = effective_stages(group.interval_seconds, metrics.storage.stages)
        expected = (group.interval_seconds, [[stage.start_age_seconds, stage.bucket_seconds] for stage in stages])
        for metric in SERIES_BY_GROUP[group.name]:
            if metric in saved and saved[metric] != expected and metric in windows:
                return 'Metrics [' + group.name + '] — история ' + metric + ' записана с другим шагом. Файл сохранён.'
    return None


def store_issues(core, metrics):
    issues = ['Core и Metrics нужны разные файлы SQLite.'] if same_store(core.journal_path, metrics.storage.path) else []
    issues.extend(item for item in (core_store_issue(core), metrics_store_issue(metrics)) if item)
    return issues


def suggested_store_path(path):
    path = Path(path)
    if not path.exists():
        return path
    for index in range(2, NEXT_STORE_LIMIT + 1):
        candidate = path.with_name(path.stem + '-' + str(index) + path.suffix)
        if not candidate.exists():
            return candidate
    raise KitError('Слишком много сохранённых копий истории.')


def inspect_stores(layout):
    core, metrics = load_pair(layout)
    issues = store_issues(core, metrics)
    blocking = [item for item in issues if item.startswith('Core и Metrics')]
    if blocking:
        raise KitError(' '.join(blocking))
    return core, metrics, [item for item in issues if item not in blocking]


def check(layout):
    ensure_storage(layout)
    core, metrics, history = inspect_stores(layout)
    if history:
        raise KitError(' '.join(history) + ' Файлы не меняются автоматически. Запустите update, затем вручную укажите другой файл базы.')
    return core, metrics


def store_path(layout, name):
    core, metrics = load_pair(layout)
    return core.journal_path if name == 'core' else metrics.storage.path


def public_options(options):
    cleaned = {}
    for key, value in dict(options or {}).items():
        lowered = str(key).lower()
        if lowered in SECRET_KEYS or 'password' in lowered:
            continue
        cleaned[key] = value
    return cleaned


def settings_id(layout):
    core, metrics = load_pair(layout)
    payload = {
        'core': {
            'project_id': core.project_id,
            'journal_path': os.path.normcase(str(core.journal_path)),
            'interval_seconds': core.interval_seconds,
            'gap_seconds': core.gap_seconds,
            'timeout_seconds': getattr(core, 'timeout_seconds', None),
            'checks': [
                {
                    'id': spec.id,
                    'kind': spec.kind,
                    'enabled': spec.enabled,
                    'interval_seconds': spec.interval_seconds,
                    'timeout_seconds': spec.timeout_seconds,
                    'options': public_options(spec.options),
                }
                for spec in core.checks
            ],
        },
        'metrics': {
            'path': os.path.normcase(str(metrics.storage.path)),
            'retention_seconds': metrics.storage.retention_seconds,
            'stages': [
                [stage.start_age_seconds, stage.bucket_seconds]
                for stage in metrics.storage.stages
            ],
            'groups': [
                [group.name, group.enabled, group.interval_seconds]
                for group in metrics.groups
            ],
            'volume_include': list(metrics.volume_include or ()),
        },
    }
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(',', ':'))
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()


def read_settings_id(layout):
    path = layout.settings_path()
    if not path.is_file():
        return None
    try:
        value = path.read_text(encoding='ascii').strip()
    except OSError:
        return None
    return value or None


def write_settings_id(layout, value):
    layout.state.mkdir(parents=True, exist_ok=True)
    layout.settings_path().write_text(value + '\n', encoding='ascii')


def active(layout, name):
    return lock_held(layout.lock_path(name))


def collector_ready(layout, name):
    return active(layout, name) and lock_held(layout.ready_path(name))


def collector_status(layout, name):
    if collector_ready(layout, name):
        return 'RUNNING'
    if active(layout, name):
        return 'STARTING'
    return 'STOPPED'


SETTINGS_DIFF = 'running with different settings, restart required'


def settings_mismatch(layout):
    if not any(active(layout, name) for name in NAMES):
        return False
    return read_settings_id(layout) != settings_id(layout)


def live_settings_issue(layout):
    if not any(active(layout, name) for name in NAMES):
        return None
    if not configs_present(layout):
        return 'missing'
    try:
        if read_settings_id(layout) != settings_id(layout):
            return 'mismatch'
    except Exception:
        return 'unreadable'
    return None


def claim_ready(ready):
    if ready.file is not None:
        return
    if not ready.acquire_retry():
        raise KitError('Не удалось подтвердить открытие базы сборщиком.')


def release_new_collectors(layout, runtime, was_ready):
    started = [name for name in NAMES if not was_ready.get(name)]
    for name in started:
        request_stop(layout, name)
    deadline = runtime.monotonic() + runtime.stop_wait
    while any(active(layout, name) for name in started):
        if runtime.monotonic() > deadline:
            break
        runtime.sleep(POLL_SECONDS)


def request_stop(layout, name):
    layout.state.mkdir(parents=True, exist_ok=True)
    layout.stop_path(name).write_text('stop\n', encoding='ascii')


def clear_stop(layout, name):
    try:
        layout.stop_path(name).unlink()
    except FileNotFoundError:
        pass


@contextmanager
def kit_guard(layout, runtime, wait):
    layout.state.mkdir(parents=True, exist_ok=True)
    lock = FileLock(layout.state / 'kit.lock')
    deadline = runtime.monotonic() + wait
    while not lock.acquire():
        if runtime.monotonic() >= deadline:
            raise KitError('Другая команда комплекта ещё выполняется.')
        runtime.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        lock.release()


def spawn_worker(layout, runtime, name):
    log = layout.log_path(name).open('ab')
    try:
        env = os.environ.copy()
        env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', PYTHONPATH=str(layout.repo))
        options = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(layout.repo), env=env)
        if os.name == 'nt':
            options['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        return runtime.spawn(
            [sys.executable, '-B', '-u', str(layout.kit / 'workstation.py'), '_worker', name,
             '--repo', str(layout.repo), '--data', str(layout.data)], **options)
    finally:
        log.close()


def start(layout, runtime, *, checked=False):
    if live_settings_issue(layout):
        raise KitError('Активные настройки не совпадают с работающим экземпляром. Выполните restart.')
    if not checked:
        check(layout)
    with kit_guard(layout, runtime, runtime.start_wait + runtime.stop_wait):
        if live_settings_issue(layout):
            raise KitError('Активные настройки не совпадают с работающим экземпляром. Выполните restart.')
        current = settings_id(layout)
        for name in NAMES:
            if active(layout, name) and not collector_ready(layout, name):
                request_stop(layout, name)
        deadline = runtime.monotonic() + runtime.stop_wait
        while any(active(layout, name) and not collector_ready(layout, name) for name in NAMES):
            if runtime.monotonic() >= deadline:
                raise KitError('Предыдущий запуск ещё не освободил блокировку.')
            runtime.sleep(POLL_SECONDS)
        was_ready = {name: collector_ready(layout, name) for name in NAMES}
        try:
            jobs = []
            for name in NAMES:
                if not was_ready[name]:
                    clear_stop(layout, name)
                    jobs.append((name, spawn_worker(layout, runtime, name)))
            deadline = runtime.monotonic() + runtime.start_wait
            while True:
                failed = pending = False
                for name, job in jobs:
                    if collector_ready(layout, name):
                        continue
                    if job.poll() is None:
                        pending = True
                    else:
                        failed = True
                if all(collector_ready(layout, name) for name in NAMES):
                    write_settings_id(layout, current)
                    return
                if failed and not pending:
                    raise KitError('Запуск не удался. Смотрите ' + str(layout.state / '*.log') + '.')
                if runtime.monotonic() >= deadline:
                    raise KitError(
                        'Запуск не подтверждён: сборщик не открыл свою базу. Смотрите '
                        + str(layout.state / '*.log') + '.')
                runtime.sleep(POLL_SECONDS)
        except BaseException:
            release_new_collectors(layout, runtime, was_ready)
            raise


def stop(layout, runtime):
    if not layout.state.exists():
        return
    with kit_guard(layout, runtime, runtime.stop_wait):
        for name in NAMES:
            request_stop(layout, name)
        deadline = runtime.monotonic() + runtime.stop_wait
        try:
            while any(active(layout, name) for name in NAMES):
                if runtime.monotonic() > deadline:
                    raise KitError('Сборщики ещё останавливаются. Повторите status позже.')
                runtime.sleep(POLL_SECONDS)
        except KeyboardInterrupt:
            left = [name for name in NAMES if active(layout, name)]
            if left:
                raise KitError(
                    'Остановка прервана. Ещё работают: ' + ', '.join(left) + '.') from None
            raise


def _status_tail(layout):
    del layout
    print('login MANUAL')
    print(' | '.join(COMMANDS))


def status(layout):
    print('WatchDog workstation')
    issue = live_settings_issue(layout)
    if not configs_present(layout):
        for name in NAMES:
            path = layout.config(name)
            print(('config ' if path.is_file() else 'config missing ') + str(path))
        for name in NAMES:
            print(name, collector_status(layout, name))
        if issue:
            print('config unavailable')
            print(SETTINGS_DIFF)
        print('journal=missing')
        _status_tail(layout)
        return
    print('config', layout.config('core'))
    print('config', layout.config('metrics'))
    for name in NAMES:
        print(name, collector_status(layout, name))
    if issue:
        if issue == 'unreadable':
            print('config unavailable')
        print(SETTINGS_DIFF)
        _status_tail(layout)
        return
    from watch_dog.config import load_config
    from watch_dog.metrics.config import load_metrics_config
    from watch_dog.metrics.reader import read_latest
    from watch_dog.reader import read_snapshot

    try:
        reject_foreign_store_paths(layout)
        core = load_config(layout.config('core'), require_runtime=False)
        snapshot = read_snapshot(core)
        metrics = load_metrics_config(layout.config('metrics'))
    except KitError:
        raise
    except Exception as exc:
        raise KitError('Конфиг станции нельзя прочитать.') from exc
    print(snapshot.get('project_id', core.project_id), 'journal=' + str(snapshot.get('journal_state')))
    observations = []
    inode_note = False
    for row in snapshot.get('checks', []):
        result = row.get('last_result') or {}
        observations.append(row['observation_state'])
        print(row['check_id'], row['observation_state'], result.get('status', '--'), result.get('reason_code', '--'))
        if result.get('reason_code') == 'inodes_unsupported':
            inode_note = True
    if 'stale' in observations:
        print('observation stale')
    elif 'fresh' in observations:
        print('observation fresh')
    if inode_note or os.name == 'nt':
        print('inodes unsupported on Windows, not an error')
    print('storage', core.journal_path)
    print('storage', metrics.storage.path)
    if metrics.storage.path.exists():
        try:
            rows = read_latest(metrics.storage.path)
        except Exception:
            print('Metrics unreadable')
        else:
            print('Metrics', sum(row['state'] == 'ok' for row in rows), 'available,', len(rows), 'total')
    _status_tail(layout)


def visual(layout):
    from watch_dog.cli import main as cli
    from watch_dog.metrics.config import load_metrics_config

    ensure_storage(layout)
    reject_foreign_store_paths(layout)
    metrics = load_metrics_config(layout.config('metrics'))
    return cli(['visual', '--config', str(layout.config('core')), '--metrics', str(metrics.storage.path)])


def edit(layout, name):
    from watch_dog.cli import main as cli
    ensure_storage(layout)
    return cli(['config-edit', name, '--config', str(layout.config(name))])


def startup_dir(layout):
    return Path(layout.startup if layout.startup is not None else default_startup_dir())


def login_path(layout):
    return startup_dir(layout) / LOGIN_NAME


def login_target():
    return str(Path(sys.executable).resolve())


def login_arguments(layout):
    return subprocess.list2cmdline([
        '-B', str(layout.kit / 'workstation.py'), 'start',
        '--repo', str(layout.repo), '--data', str(layout.data)])


def login_workdir(layout):
    return str(Path(layout.repo).resolve())


def login_folder_hint(layout):
    if layout.startup is not None:
        return str(Path(layout.startup))
    return 'shell:startup'


def login_recipe(layout):
    return {
        'folder': login_folder_hint(layout),
        'name': LOGIN_NAME,
        'target': login_target(),
        'arguments': login_arguments(layout),
        'workdir': login_workdir(layout),
        'description': LOGIN_MARK,
        'window': 'minimized',
    }


def print_login_recipe(layout):
    recipe = login_recipe(layout)
    print('login MANUAL')
    print('folder', recipe['folder'])
    print('name', recipe['name'])
    print('target', recipe['target'])
    print('arguments', recipe['arguments'])
    print('workdir', recipe['workdir'])
    print('description', recipe['description'])
    print('window', recipe['window'])
    print('guide', SHORTCUT_GUIDE)


def login_on(layout):
    print_login_recipe(layout)
    print('Комплект ярлык не создаёт и в автозагрузку не пишет.')
    print('Создайте ярлык вручную по полям выше.')


def login_off(layout):
    print('login MANUAL')
    print('Комплект ярлык не удаляет.')
    print('Если ярлык', LOGIN_NAME, 'создавали сами, удалите его вручную из', login_folder_hint(layout))
    print('guide', SHORTCUT_GUIDE)


def update(layout, runtime):
    del runtime
    if not configs_present(layout):
        raise KitError('Нет рабочих конфигов. Сначала выполните check.')
    core, metrics, history = inspect_stores(layout)
    if not history:
        print('Настройки совместимы с историей. Файлы не изменены.')
        return []
    print('История несовместима с текущими настройками.')
    print('Файлы не переписаны, сборщики не останавливались.')
    for item in history:
        print(item)
    if core_store_issue(core):
        print('Вручную укажите другой журнал Core:')
        print(' ', layout.config('core'))
        print('  journal_path =', json.dumps(suggested_store_path(core.journal_path).name, ensure_ascii=False))
        print('Старый файл оставьте:', core.journal_path)
    if metrics_store_issue(metrics):
        print('Вручную укажите другую базу Metrics:')
        print(' ', layout.config('metrics'))
        print('  path =', json.dumps(suggested_store_path(metrics.storage.path).name, ensure_ascii=False))
        print('Старый файл оставьте:', metrics.storage.path)
    print('После правки выполните:')
    print('  python -B tools\\workstation\\workstation.py check')
    raise KitError('Совместимость не восстановлена: назначьте другой файл базы вручную.')


def watch_stop(layout, name, stop_event, lock):
    while not stop_event.is_set():
        if layout.stop_path(name).is_file() or lock.file is None:
            stop_event.set()
            return
        time.sleep(POLL_SECONDS)


def run_core_worker(config, stop_event, ready):
    from watch_dog.runner import run_daemon

    run_daemon(config, stop_event, on_ready=lambda: claim_ready(ready))


def run_worker(layout, name):
    if name not in NAMES:
        raise KitError('unknown worker')
    ensure_storage(layout)
    lock = FileLock(layout.lock_path(name))
    if not lock.acquire_retry():
        return 0
    ready = FileLock(layout.ready_path(name))
    if layout.stop_path(name).is_file():
        lock.release()
        return 0
    stop_event = threading.Event()
    watcher = threading.Thread(target=watch_stop, args=(layout, name, stop_event, lock), daemon=True)
    watcher.start()
    code = 0
    try:
        reject_foreign_store_paths(layout)
        if name == 'core':
            from watch_dog.config import load_config
            run_core_worker(load_config(layout.config('core')), stop_event, ready)
        else:
            from watch_dog.metrics.__main__ import (
                MetricsStore, PsutilHost, SystemClock, load_metrics_config, read_volumes,
                require_psutil, run_metrics)
            config = load_metrics_config(layout.config('metrics'))
            require_psutil(config)
            with MetricsStore(config) as store:
                claim_ready(ready)
                run_metrics(config, stop_event, host=PsutilHost(), volumes=read_volumes,
                            clock=SystemClock(), store=store, combine_fast=True)
    except Exception as exc:
        code = 1
        try:
            with layout.log_path(name).open('a', encoding='utf-8') as log:
                log.write('WatchDog worker: ' + str(exc) + '\n')
        except OSError:
            pass
    finally:
        stop_event.set()
        watcher.join(timeout=1)
        clear_stop(layout, name)
        ready.release()
        lock.release()
    return code


def parse_layout(args):
    layout, rest, index = default_layout(), [], 0
    flags = {'--repo': 'repo', '--data': 'data', '--kit': 'kit', '--startup': 'startup'}
    while index < len(args):
        item = args[index]
        if item in flags and index + 1 < len(args):
            setattr(layout, flags[item], Path(args[index + 1]))
            index += 2
            continue
        rest.append(item)
        index += 1
    return layout, rest


def main(argv=None, layout=None, runtime=None):
    args = list(sys.argv[1:] if argv is None else argv)
    runtime = runtime or Runtime()
    if layout is None:
        layout, args = parse_layout(args)
    if args and args[0] == '_worker':
        if len(args) < 2:
            raise KitError('worker name required')
        return run_worker(layout, args[1])
    command = args[0].lower() if args else 'status'
    if command not in COMMANDS:
        raise KitError(' | '.join(COMMANDS))
    actions = {
        'check': lambda: (check(layout), print('Конфиги и базы согласованы.'), 0)[-1],
        'restart': lambda: (check(layout), stop(layout, runtime), start(layout, runtime, checked=True), status(layout), 0)[-1],
        'stop': lambda: (stop(layout, runtime), status(layout), 0)[-1],
        'start': lambda: (start(layout, runtime), status(layout), 0)[-1],
        'status': lambda: (status(layout), 0)[-1],
        'visual': lambda: visual(layout),
        'edit-core': lambda: edit(layout, 'core'),
        'edit-metrics': lambda: edit(layout, 'metrics'),
        'login-on': lambda: (login_on(layout), 0)[-1],
        'login-off': lambda: (login_off(layout), 0)[-1],
        'update': lambda: (update(layout, runtime), 0)[-1],
    }
    return actions[command]()


def run_cli(argv=None):
    try:
        return main(argv)
    except KitError as exc:
        print('WatchDog: ' + str(exc), file=sys.stderr)
        return 1
    except Exception:
        if argv is None and '_worker' in sys.argv:
            raise
        print('WatchDog: команда не выполнена.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(run_cli())
