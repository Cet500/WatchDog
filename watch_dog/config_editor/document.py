"""Editable TOML document. Formatting stays put until a value really changes."""

from dataclasses import dataclass
import difflib
from pathlib import Path
import sys
import tomllib

from ..config import ConfigError, config_from_mapping
from ..metrics.config import (
    DEFAULT_INTERVALS, DEFAULT_RETENTION_SECONDS, MetricsConfigError,
    group_enabled_by_default, metrics_from_mapping,
)
from ..processes.config import (
    DEFAULT_CENSUS_SECONDS, DEFAULT_CENSUS_TIMEOUT, DEFAULT_DOCKER_SECONDS,
    DEFAULT_DOCKER_TIMEOUT, DEFAULT_EVENT_RETENTION, DEFAULT_MAX_INFLIGHT,
    DEFAULT_SAMPLE_RETENTION, DEFAULT_SNAPSHOT_RETENTION, DEFAULT_TRACKED_SECONDS,
    DEFAULT_TRACKED_TIMEOUT, ProcessesConfigError, processes_from_mapping,
)
from .io import ReplaceError, SavedCleanupError, replace_bytes


class ConfigEditError(ValueError):
    pass


_CHECK_TEMPLATES = {
    'http': {'url': 'http://127.0.0.1/'},
    'ping': {'host': '127.0.0.1'},
    'mysql': {
        'host': '127.0.0.1', 'port': 3306, 'user': 'watchdog',
        'database': 'app', 'password_env': 'WATCHDOG_MYSQL_PASSWORD',
    },
    'redis': {'host': '127.0.0.1', 'port': 6379},
    'clickhouse': {'url': 'http://127.0.0.1:8123'},
    'elasticsearch': {'url': 'http://127.0.0.1:9200', 'index': 'site'},
    'disk': {'path': '.', 'min_free_pct': 10},
    'file': {'path': '.'},
    'heartbeat': {'path': 'heartbeat.json', 'max_age_seconds': 300},
    'datasaver': {
        'path': 'datasaver-health.json', 'project_id': 'project', 'instance_id': 'backup',
    },
}

_PROCESS_SECTIONS = {
    'storage': {'path': 'data/watch-dog-processes.sqlite3'},
    'tracked': {
        'enabled': True, 'interval_seconds': DEFAULT_TRACKED_SECONDS,
        'timeout_seconds': DEFAULT_TRACKED_TIMEOUT,
    },
    'census': {
        'enabled': True, 'mode': 'scanner', 'interval_seconds': DEFAULT_CENSUS_SECONDS,
        'timeout_seconds': DEFAULT_CENSUS_TIMEOUT,
    },
    'docker': {
        'enabled': True, 'interval_seconds': DEFAULT_DOCKER_SECONDS,
        'timeout_seconds': DEFAULT_DOCKER_TIMEOUT, 'max_inflight': DEFAULT_MAX_INFLIGHT,
    },
    'cgroup_io': {'enabled': False},
}


def _command_template():
    """A local adapter stub that prints Adapter v1 JSON. The editor does not run it.

    The stub reports unknown until the owner replaces argv. A placeholder ok
    would look like a successful empty check.
    """
    payload = (
        'import json,sys;json.dump({'
        '"kind":"watch_dog.probe","version":1,"status":"unknown",'
        '"reason_code":"editor_template","detail":"replace this command"'
        '},sys.stdout)'
    )
    executable = sys.executable
    template = {'argv': [executable or 'python', '-c', payload]}
    if not executable:
        # Without the current interpreter the stub stays off until the owner sets argv.
        template['enabled'] = False
    return template


def _filesystem_template():
    """Mount path and conditions that this OS can actually observe."""
    if sys.platform == 'win32':
        return {'path': 'C:\\', 'require_rw': True}
    return {'path': '/', 'min_free_inodes': 1000, 'require_rw': True}


def _check_template(kind):
    if kind == 'command':
        return _command_template()
    if kind == 'filesystem':
        return _filesystem_template()
    template = _CHECK_TEMPLATES.get(kind)
    if template is None:
        return None
    return {key: _clone(value) for key, value in template.items()}


def source_defaults(module, name):
    """Values used by omitted source sections and the editor's Add menu."""
    if module == 'metrics' and name in DEFAULT_INTERVALS:
        return {'enabled': group_enabled_by_default(name), 'interval_seconds': DEFAULT_INTERVALS[name]}
    if module == 'metrics' and name == 'storage':
        return {
            'path': 'data/watch-dog-metrics.sqlite3',
            'retention_seconds': DEFAULT_RETENTION_SECONDS,
        }
    if module == 'processes' and name == 'storage':
        return {
            'path': 'data/watch-dog-processes.sqlite3',
            'snapshot_retention_seconds': DEFAULT_SNAPSHOT_RETENTION,
            'event_retention_seconds': DEFAULT_EVENT_RETENTION,
            'sample_retention_seconds': DEFAULT_SAMPLE_RETENTION,
        }
    if module == 'processes' and name in ('tracked', 'census', 'docker', 'cgroup_io'):
        return _PROCESS_SECTIONS[name]
    return {}


def _tomlkit():
    try:
        import tomlkit
    except ImportError:
        raise ConfigEditError('install the optional config-editor extra') from None
    return tomlkit


def _new_entry(container, key):
    """Keep inline arrays inline. A regular table inside [...] is invalid TOML."""
    tomlkit = _tomlkit()
    if isinstance(container.get(key), tomlkit.items.Array):
        return tomlkit.inline_table()
    return tomlkit.table()


@dataclass
class SaveResult:
    status: str


class EditSession:
    def __init__(self, module, path, original, newline, bom, document):
        self.module = module
        self.path = Path(path)
        self.original_bytes = original
        self.newline = newline
        self.bom = bom
        self.doc = document
        self.changed = False

    @classmethod
    def open(cls, module, path):
        requested = Path(path)
        try:
            resolved = requested.resolve(strict=True)
        except OSError:
            raise ConfigEditError(
                f'configuration not found: {requested}. Pass --config PATH to an existing file') from None
        if not resolved.is_file():
            raise ConfigEditError(
                f'configuration not found: {requested}. Pass --config PATH to an existing file')
        try:
            original = resolved.read_bytes()
        except OSError:
            raise ConfigEditError(f'cannot read configuration: {resolved}') from None
        try:
            text = original.decode('utf-8')
        except UnicodeError:
            raise ConfigEditError('configuration is not UTF-8') from None
        bom = text.startswith('\ufeff')
        if bom:
            text = text[1:]
        newline = '\r\n' if b'\r\n' in original else '\n'
        tomlkit = _tomlkit()
        try:
            document = tomlkit.parse(text.replace('\r\n', '\n'))
        except Exception:
            raise ConfigEditError('invalid TOML') from None
        session = cls(module, resolved, original, newline, bom, document)
        session.baseline = tomllib.loads(session._original_text())
        session.validate()
        return session

    def validate(self):
        try:
            data = tomllib.loads(self._logic_text())
        except ValueError:
            raise ConfigEditError('invalid TOML') from None
        try:
            if self.module == 'core':
                return config_from_mapping(data, self.path, require_runtime=False)
            if self.module == 'metrics':
                return metrics_from_mapping(data, self.path)
            if self.module == 'processes':
                return processes_from_mapping(data, self.path)
        except (ConfigError, MetricsConfigError, ProcessesConfigError) as exc:
            raise ConfigEditError(_brief(exc)) from None
        raise ConfigEditError(f'unknown module: {self.module}')

    def rendered_bytes(self):
        if not self.changed:
            return self.original_bytes
        text = _tomlkit().dumps(self.doc)
        if not text.endswith('\n'):
            text += '\n'
        text = text.replace('\r\n', '\n').replace('\n', self.newline)
        if self.bom:
            text = '\ufeff' + text
        return text.encode('utf-8')

    def diff_lines(self):
        before = self._original_text().splitlines()
        after = self.rendered_bytes().decode('utf-8').splitlines()
        return list(difflib.unified_diff(
            before, after, fromfile=str(self.path), tofile=str(self.path), lineterm=''))

    def set_value(self, pointer, value):
        container, key = _locate(self.doc, pointer)
        if key == 'kind' and pointer[1:2] == ('checks',):
            if key in container and _same(container[key], value):
                return
            raise ConfigEditError('kind cannot be changed')
        if key in container and _same(container[key], value):
            return
        existed = key in container
        previous = container[key] if existed else None
        container[key] = value
        self._commit(lambda: _restore_key(container, key, existed, previous))

    def delete(self, pointer):
        kind = pointer[0]
        if kind == 'field':
            container, key = _locate(self.doc, pointer)
            if key not in container:
                return
            previous = container[key]
            del container[key]
            self._commit(lambda: container.__setitem__(key, previous))
            return
        if kind == 'item':
            container, index = _item_container(self.doc, pointer)
            previous = container[index]
            del container[index]
            self._commit(lambda: container.insert(index, previous))
            return
        if kind == 'table':
            key = pointer[1]
            if key not in self.doc:
                return
            previous = self.doc[key]
            del self.doc[key]
            self._commit(lambda: self.doc.__setitem__(key, previous))
            return
        raise ConfigEditError('nothing to delete')

    def add_check(self, kind, check_id):
        template = _check_template(kind)
        if template is None:
            raise ConfigEditError('unknown check kind')
        item = _new_entry(self.doc, 'checks')
        item.add('id', check_id)
        item.add('kind', kind)
        for key, entry in template.items():
            item.add(key, _clone(entry))
        return self._append_table('checks', item)

    def add_rule(self, rule_id):
        item = _new_entry(self.doc, 'rules')
        item.add('id', rule_id)
        item.add('enabled', True)
        if sys.platform == 'win32':
            item.add('executable', r'C:\Windows\System32\cmd.exe')
        else:
            item.add('systemd_unit', 'watchdog-example.service')
        return self._append_table('rules', item)

    def add_stage(self):
        tomlkit = _tomlkit()
        created_storage = 'storage' not in self.doc
        if created_storage:
            storage = tomlkit.table()
            storage.add('path', 'data/watch-dog-metrics.sqlite3')
            self.doc['storage'] = storage
        storage = self.doc['storage']
        created_stages = 'stages' not in storage
        if created_stages:
            inline = isinstance(storage, tomlkit.items.InlineTable)
            storage['stages'] = tomlkit.array() if inline else tomlkit.aot()
        age, width = _next_stage(storage)
        item = _new_entry(storage, 'stages')
        item.add('start_age_seconds', age)
        item.add('bucket_seconds', width)
        storage['stages'].append(item)
        index = len(storage['stages']) - 1

        def revert():
            storage['stages'].pop()
            if created_stages:
                del storage['stages']
            if created_storage:
                del self.doc['storage']

        self._commit(revert)
        return index

    def add_group(self, name):
        if name in self.doc:
            raise ConfigEditError(f'{name} already exists')
        if name not in DEFAULT_INTERVALS:
            raise ConfigEditError('unknown metrics group')
        tomlkit = _tomlkit()
        table = tomlkit.table()
        for key, value in source_defaults('metrics', name).items():
            table.add(key, value)
        self.doc[name] = table
        self._commit(lambda: self.doc.__delitem__(name))

    def add_section(self, name):
        if name in self.doc:
            raise ConfigEditError(f'{name} already exists')
        fields = _PROCESS_SECTIONS.get(name)
        if self.module == 'metrics' and name == 'storage':
            fields = source_defaults('metrics', 'storage')
        if self.module == 'core' and name == 'export':
            fields = {'instance_id': 'checks', 'root': 'exports'}
        if fields is None:
            raise ConfigEditError('unknown section')
        tomlkit = _tomlkit()
        table = tomlkit.table()
        for key, entry in fields.items():
            table.add(key, _clone(entry))
        self.doc[name] = table
        self._commit(lambda: self.doc.__delitem__(name))

    def field_change(self, pointer):
        """Return the opened value when this field no longer matches it."""
        parts = pointer[1:]
        old_present, old = _dig(self.baseline, parts)
        new_present, new = _dig(_plain(self.doc), parts)
        if old_present == new_present and (not old_present or old == new):
            return None
        return old_present, old

    def scope_changed(self, scope):
        if not scope:
            return False
        if scope[0] == 'field':
            return self.field_change(scope) is not None
        return _plain_scope(self.baseline, scope) != _plain_scope(_plain(self.doc), scope)

    def revert(self, scope):
        if not self.scope_changed(scope):
            return
        undos = []
        try:
            self._revert(scope, undos)
            self.validate()
        except Exception:
            for undo in reversed(undos):
                undo()
            raise
        self.changed = _plain(self.doc) != self.baseline

    def _revert(self, scope, undos):
        kind = scope[0]
        if kind == 'field':
            present, value = _dig(self.baseline, scope[1:])
            container, key = _locate(self.doc, scope)
            self._assign(container, key, present, value, undos)
            return
        if kind == 'root':
            keys = set(self.baseline) | set(self.doc.keys())
            for key in keys:
                old = self.baseline[key] if key in self.baseline else _MISSING
                current = self.doc[key] if key in self.doc else _MISSING
                if _container(old) or _container(current):
                    continue
                self._assign(self.doc, key, old is not _MISSING, None if old is _MISSING else old, undos)
            return
        if kind == 'table':
            name = scope[1]
            self._assign(self.doc, name, name in self.baseline, self.baseline.get(name), undos)
            return
        if kind == 'items':
            self._revert_list(self.doc, scope[1:], self.baseline, undos)
            return
        if kind == 'groups':
            from ..metrics.config import GROUPS
            names = [name for name in GROUPS if name in self.baseline or name in self.doc]
            for name in names:
                self._assign(self.doc, name, name in self.baseline, self.baseline.get(name), undos)
            return
        if kind == 'schedules':
            for name in ('tracked', 'census'):
                self._assign(self.doc, name, name in self.baseline, self.baseline.get(name), undos)
            return
        if kind == 'item':
            self._revert_item(scope[1:], undos)
            return
        raise ConfigEditError('nothing to restore')

    def _revert_item(self, parts, undos):
        index = parts[-1]
        parent_parts = parts[:-1]
        old_list = _dig_value(self.baseline, parent_parts)
        old_list = old_list if isinstance(old_list, list) else []
        container = self.doc
        for part in parent_parts:
            container = container[part]
        if index >= len(old_list):
            previous = container[index]
            del container[index]
            undos.append(lambda item=previous, at=index: container.insert(at, item))
            return
        self._replace_child(container, index, old_list[index], undos)

    def _revert_list(self, root, parts, source, undos):
        old_list = _dig_value(source, parts)
        old_list = old_list if isinstance(old_list, list) else []
        parent = root
        for part in parts[:-1]:
            parent = parent[part]
        key = parts[-1]
        if key not in parent:
            if not old_list:
                return
            parent[key] = _as_toml(old_list)
            undos.append(lambda parent=parent, key=key: parent.__delitem__(key))
            return
        current = parent[key]
        while len(current) > len(old_list):
            at = len(current) - 1
            previous = current[at]
            del current[at]
            undos.append(lambda item=previous, index=at: current.insert(index, item))
        while len(current) < len(old_list):
            current.append(_as_toml(old_list[len(current)]))
            undos.append(lambda: current.pop())
        for index, old in enumerate(old_list):
            self._replace_child(current, index, old, undos)

    def _replace_child(self, container, index, old, undos):
        current = container[index]
        if isinstance(old, dict) and isinstance(current, dict):
            self._revert_object(current, old, undos)
            return
        if _same(current, old):
            return
        previous = current
        container[index] = _as_toml(old)
        undos.append(lambda item=previous, at=index: container.__setitem__(at, item))

    def _revert_object(self, container, old, undos):
        for key in list(container.keys()):
            if key not in old:
                self._assign(container, key, False, None, undos)
        for key, value in old.items():
            self._assign(container, key, True, value, undos)

    def _assign(self, container, key, present, value, undos):
        existed = key in container
        previous = container[key] if existed else None
        if not present:
            if not existed:
                return
            del container[key]
            undos.append(lambda container=container, key=key, existed=existed, previous=previous:
                         _restore_key(container, key, existed, previous))
            return
        if existed and isinstance(value, dict) and isinstance(previous, dict):
            self._revert_object(previous, value, undos)
            return
        if existed and isinstance(value, list) and isinstance(previous, list):
            self._revert_list(container, (key,), {key: value}, undos)
            return
        if existed and _same(previous, value):
            return
        container[key] = _as_toml(value) if isinstance(value, (dict, list)) else value
        undos.append(lambda container=container, key=key, existed=existed, previous=previous:
                     _restore_key(container, key, existed, previous))

    def save(self):
        if not self.changed:
            return SaveResult('unchanged')
        self.validate()
        try:
            current = self.path.read_bytes()
        except FileNotFoundError:
            return SaveResult('missing')
        except OSError:
            raise ConfigEditError(f'cannot read configuration: {self.path}') from None
        if current != self.original_bytes:
            return SaveResult('conflict')
        payload = self.rendered_bytes()
        try:
            replace_bytes(self.path, payload, self.original_bytes)
        except SavedCleanupError as exc:
            self.original_bytes = payload
            self.baseline = tomllib.loads(self._original_text())
            self.changed = False
            raise ConfigEditError(_brief(exc)) from None
        except ReplaceError as exc:
            raise ConfigEditError(_brief(exc)) from None
        self.original_bytes = payload
        self.baseline = tomllib.loads(self._original_text())
        self.changed = False
        return SaveResult('saved')

    def reload(self):
        fresh = EditSession.open(self.module, self.path)
        self.__dict__.update(fresh.__dict__)

    def _append_table(self, key, item):
        tomlkit = _tomlkit()
        created = key not in self.doc
        if created:
            self.doc[key] = tomlkit.aot()
        self.doc[key].append(item)
        index = len(self.doc[key]) - 1

        def revert():
            self.doc[key].pop()
            if created:
                del self.doc[key]

        self._commit(revert)
        return index

    def _commit(self, revert):
        previous = self.changed
        self.changed = True
        try:
            self.validate()
        except Exception:
            revert()
            self.changed = previous
            raise

    def _logic_text(self):
        if not self.changed:
            return self._original_text().replace('\r\n', '\n')
        return _tomlkit().dumps(self.doc)

    def _original_text(self):
        text = self.original_bytes.decode('utf-8')
        if text.startswith('\ufeff'):
            text = text[1:]
        return text


def _locate(doc, pointer):
    if not pointer or pointer[0] != 'field':
        raise ConfigEditError('unknown field')
    current = doc
    parts = pointer[1:]
    if not parts:
        raise ConfigEditError('unknown field')
    try:
        for part in parts[:-1]:
            current = current[part]
    except (KeyError, IndexError, TypeError):
        raise ConfigEditError('unknown field') from None
    return current, parts[-1]


def _item_container(doc, pointer):
    # ('item', 'checks', index) or ('item', 'storage', 'stages', index)
    parts = pointer[1:]
    if len(parts) < 2 or not isinstance(parts[-1], int):
        raise ConfigEditError('nothing to delete')
    current = doc
    try:
        for part in parts[:-1]:
            current = current[part]
        index = parts[-1]
        current[index]
    except (KeyError, IndexError, TypeError):
        raise ConfigEditError('nothing to delete') from None
    return current, index


def _restore_key(container, key, existed, previous):
    if existed:
        container[key] = previous
    elif key in container:
        del container[key]


def _next_stage(storage):
    stages = storage.get('stages')
    if not stages:
        return 0, 5
    last = stages[-1]
    age = int(last['start_age_seconds'])
    width = int(last['bucket_seconds'])
    return age + max(width, 1), max(width, 1) * 2


def _clone(value):
    if isinstance(value, list):
        return list(value)
    return value


def _plain(value):
    name = type(value).__name__
    if isinstance(value, bool) or name == 'Bool':
        return bool(value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    return value


def _same(old, new):
    left, right = _plain(old), _plain(new)
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, int) and isinstance(right, int):
        return left == right
    if isinstance(left, float) and isinstance(right, float):
        return left == right
    return left == right


def _brief(exc):
    text = ' '.join(str(exc).split())
    return text[:300] if text else 'invalid configuration'


_MISSING = object()


def _container(value):
    return isinstance(value, (dict, list))


def _dig(tree, parts):
    current = tree
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and isinstance(part, int) and 0 <= part < len(current):
            current = current[part]
        else:
            return False, None
    return True, current


def _dig_value(tree, parts):
    present, value = _dig(tree, parts)
    return value if present else None


def _plain_scope(tree, scope):
    kind = scope[0]
    if kind == 'root':
        return {
            key: value for key, value in tree.items()
            if not isinstance(value, (dict, list))
        }
    if kind == 'table':
        return tree.get(scope[1], _MISSING)
    if kind == 'items':
        return _dig_value(tree, scope[1:])
    if kind == 'groups':
        from ..metrics.config import GROUPS
        return {name: tree.get(name) for name in GROUPS if name in tree}
    if kind == 'schedules':
        return {name: tree.get(name) for name in ('tracked', 'census') if name in tree}
    if kind == 'item':
        return _dig_value(tree, scope[1:])
    return None


def _as_toml(value):
    if isinstance(value, dict):
        table = _tomlkit().table()
        for key, item in value.items():
            table.add(key, _as_toml(item))
        return table
    if isinstance(value, list):
        if any(isinstance(item, dict) for item in value):
            array = _tomlkit().aot()
            for item in value:
                array.append(_as_toml(item))
            return array
        return [_as_toml(item) if isinstance(item, (dict, list)) else _clone(item) for item in value]
    return _clone(value)
