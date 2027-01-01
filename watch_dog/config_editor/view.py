"""Rows the editor can show. Field names come from the module loaders."""

from dataclasses import dataclass
import json

from ..config import ALIGNED_INTERVALS, CHECK_FIELDS, CONFIG_FIELDS, EXPORT_FIELDS, KINDS
from ..metrics.config import GROUP_FIELDS, GROUPS, STAGE_FIELDS, STORAGE_FIELDS
from ..processes.config import (
    CENSUS_FIELDS, CENSUS_MODES, CGROUP_IO_FIELDS, CONFIG_FIELDS as PROCESS_FIELDS, DOCKER_FIELDS,
    RULE_FIELDS, SCHEDULE_FIELDS, STORAGE_FIELDS as PROCESS_STORAGE,
)
from .document import _plain, source_defaults


_BOOLEANS = {
    'enabled', 'tls', 'roundtrip', 'require_usable', 'require_complete', 'strict_body_limit',
    'require_rw', 'ext4_errors', 'split_utc_hour',
}
_SEQUENCES = {
    'argv', 'env', 'destinations', 'integrity_methods', 'restore_methods',
    'include', 'exclude', 'external', 'docker',
}
_CORE_INTS = {'port', 'db', 'allowed_redirects', 'min_free_inodes'}
_ROOT_ORDER = (
    'project_id', 'journal_path', 'interval_seconds', 'gap_seconds', 'timeout_seconds', 'log_path',
    'split_utc_hour',
)
_PROCESS_ROOT = ('project_id', 'host_id')
_LOCKED = {'id', 'kind', 'project_id'}


@dataclass(frozen=True)
class Row:
    key: str
    label: str
    action: str
    pointer: tuple = ()
    value_kind: str = ''
    deletable: bool = False
    detail: str = ''


def overview_rows(session):
    if session.module == 'core':
        return _core_overview(session)
    if session.module == 'metrics':
        return _metrics_overview(session)
    return _process_overview(session)


def section_rows(session, spec):
    kind = spec[0]
    if kind == 'check':
        return _check_rows(session, spec[1])
    if kind == 'export':
        return _table_fields(session, 'export', EXPORT_FIELDS, ('instance_id', 'root', 'period_seconds'))
    if kind == 'group':
        return _table_fields(session, spec[1], GROUP_FIELDS[spec[1]], ('enabled', 'interval_seconds'))
    if kind == 'storage':
        fields = STORAGE_FIELDS - {'stages'} if session.module == 'metrics' else PROCESS_STORAGE
        order = ('path', 'retention_seconds') if session.module == 'metrics' else (
            'path', 'snapshot_retention_seconds', 'event_retention_seconds', 'sample_retention_seconds')
        return _table_fields(session, 'storage', fields, order)
    if kind == 'stage':
        return _indexed_fields(session, ('storage', 'stages', spec[1]), STAGE_FIELDS, ('start_age_seconds', 'bucket_seconds'))
    if kind == 'schedule':
        if spec[1] == 'census':
            return _table_fields(
                session, spec[1], CENSUS_FIELDS,
                ('enabled', 'mode', 'interval_seconds', 'timeout_seconds'))
        return _table_fields(session, spec[1], SCHEDULE_FIELDS, ('enabled', 'interval_seconds', 'timeout_seconds'))
    if kind == 'docker':
        return _table_fields(session, 'docker', DOCKER_FIELDS, ('enabled', 'interval_seconds', 'timeout_seconds', 'max_inflight'))
    if kind == 'cgroup_io':
        return _table_fields(session, 'cgroup_io', CGROUP_IO_FIELDS, ('enabled',))
    if kind == 'rule':
        return _indexed_fields(session, ('rules', spec[1]), RULE_FIELDS, ('id', 'enabled', 'systemd_unit', 'executable'))
    return []


def add_rows(session):
    doc = session.doc
    if session.module == 'core':
        rows = [Row(f'kind:{name}', f'Check {name}', 'add-kind', ('kind', name)) for name in sorted(KINDS)]
        if 'export' in doc:
            rows.append(Row('open:export', 'Open export', 'open-existing', ('section', 'export')))
        else:
            rows.append(Row('add:export', 'Add export', 'add-section', ('section-name', 'export')))
        return rows
    if session.module == 'metrics':
        rows = [Row('add:stage', 'Storage stage', 'add-stage', ('stage',))]
        if 'storage' not in doc:
            rows.append(Row('add:storage', 'Add storage', 'add-section', ('section-name', 'storage')))
        for name in GROUPS:
            if name in doc:
                rows.append(Row(f'open:{name}', f'Open {name}', 'open-existing', ('section', 'group', name)))
            else:
                rows.append(Row(f'add:{name}', f'Add {name}', 'add-group', ('group', name)))
        return rows
    rows = [Row('add:rule', 'New rule', 'add-rule', ('rule',))]
    for name in ('storage', 'tracked', 'census', 'docker'):
        if name in doc:
            origin = ('section', 'docker') if name == 'docker' else (
                ('section', 'storage') if name == 'storage' else ('section', 'schedule', name))
            rows.append(Row(f'open:{name}', f'Open {name}', 'open-existing', origin))
        else:
            rows.append(Row(f'add:{name}', f'Add {name}', 'add-section', ('section-name', name)))
    if 'cgroup_io' in doc:
        rows.append(Row('open:cgroup_io', 'Open cgroup_io', 'open-existing', ('section', 'cgroup_io')))
    else:
        rows.append(Row('add:cgroup_io', 'Add cgroup_io', 'add-section', ('section-name', 'cgroup_io')))
    return rows


_ENV_FIELDS = frozenset({'password_env', 'env'})
_HINTS = {
    'project_id': ('Name stored with the observations.', 'Имя, которое сохраняется вместе с наблюдениями.'),
    'journal_path': ('SQLite file for check results.', 'Файл SQLite с результатами проверок.'),
    'interval_seconds': (
        'Seconds between runs. A check with no value inherits the general interval. With any override, use 5, 10, 30, 60, 300, 600, 1800, or 3600.',
        'Секунды между запусками. Пустое значение у проверки наследует общий интервал. Если у проверки свой интервал, допустимы 5, 10, 30, 60, 300, 600, 1800 и 3600.',
    ),
    'max_body_bytes': (
        'Read depth in bytes, or auto. auto keeps the deadline; a long response may use traffic.',
        'Глубина чтения в байтах или auto. У auto остаётся дедлайн, а долгий ответ может расходовать трафик.',
    ),
    'strict_body_limit': (
        'When on, a body longer than the depth is response_too_large. Off by default; requires a finite depth.',
        'Если включено, тело длиннее глубины даёт response_too_large. По умолчанию выключено; нужна конечная глубина.',
    ),
    'allowed_redirects': (
        'How many HTTP redirects to follow. 0 means a redirect is unexpected_redirect.',
        'Сколько HTTP-редиректов можно пройти. 0 — редирект даёт unexpected_redirect.',
    ),
    'gap_seconds': ('After this long a result is stale.', 'Через сколько секунд результат считается устаревшим.'),
    'timeout_seconds': ('Maximum time for one check.', 'Максимальное время одной проверки.'),
    'log_path': ('Optional text log.', 'Необязательный текстовый журнал.'),
    'split_utc_hour': (
        'Split intervals at each UTC hour. Off by default.',
        'Делить интервалы в начале часа UTC. По умолчанию выкл.',
    ),
    'id': ('Unique name of this block.', 'Уникальное имя этого блока.'),
    'kind': ('Chosen when the check is added and cannot be changed.', 'Выбирается при добавлении проверки и больше не меняется.'),
    'enabled': ('Turn this block on or off.', 'Включить или выключить этот блок.'),
    'warn_after_ms': ('Warn when a check is slower than this, in milliseconds.', 'Предупреждать, если проверка медленнее, в миллисекундах.'),
    'url': ('Address to request.', 'Адрес запроса.'),
    'expected': ('Text the response must contain.', 'Текст, который должен быть в ответе.'),
    'username': ('Account name. The password stays in the environment.', 'Имя учётной записи. Пароль остаётся в окружении.'),
    'password_env': ('Name of the environment variable that holds the password.', 'Имя переменной окружения, в которой лежит пароль.'),
    'ca_file': ('Certificates used to verify the server.', 'Сертификаты для проверки сервера.'),
    'host': ('Server address.', 'Адрес сервера.'),
    'port': ('Server port.', 'Порт сервера.'),
    'user': ('Account name.', 'Имя учётной записи.'),
    'database': ('Database name.', 'Имя базы.'),
    'db': ('Redis database number.', 'Номер базы Redis.'),
    'tls': ('Use TLS for the connection.', 'Использовать TLS для соединения.'),
    'roundtrip': ('Also write and read a temporary key.', 'Дополнительно записать и прочитать временный ключ.'),
    'index': ('Elasticsearch index or pattern.', 'Индекс или шаблон Elasticsearch.'),
    'path': ('File or directory to watch.', 'Файл или каталог для наблюдения.'),
    'min_free_bytes': ('Warn when fewer bytes are free.', 'Предупреждать, когда свободно меньше байтов.'),
    'min_free_pct': ('Warn when the free share falls below this percent.', 'Предупреждать, когда свободная доля ниже этого процента.'),
    'min_free_inodes': (
        'Warn when fewer inodes are free. No tree walk and no write probe. Windows has no inode count, so the result is unknown.',
        'Предупреждать, когда свободно меньше inode. Без обхода дерева и пробной записи. На Windows счётчика нет, результат unknown.',
    ),
    'volume': (
        'Expected volume id at path, such as fs:<uuid>. The parent after unmount does not match.',
        'Ожидаемый идентификатор тома в path, например fs:<uuid>. Родитель после размонтирования не подходит.',
    ),
    'require_rw': (
        'Require the rw flag of this mount. It does not try to write or fsync.',
        'Требовать флаг rw этой точки. Запись и fsync не выполняются.',
    ),
    'ext4_errors': (
        'Report growth of the ext4 error counter. A stable count is not a new event.',
        'Сообщать о росте счётчика ошибок ext4. Стабильное значение не новое событие.',
    ),
    'max_age_seconds': (
        'Reject a heartbeat or command result older than this. Command checks need observed_at.',
        'Отклонять heartbeat или ответ команды старше этого возраста. Команде нужен observed_at.',
    ),
    'argv': (
        'Program and arguments, one on each line. A new command stub reports unknown until you replace it.',
        'Программа и аргументы, по одному на строку. Новая заготовка команды даёт unknown, пока вы её не замените.',
    ),
    'env': ('Names of environment variables to pass through.', 'Имена переменных окружения, которые нужно передать.'),
    'cwd': ('Working directory for the command.', 'Рабочий каталог команды.'),
    'instance_id': ('Export identity.', 'Идентификатор экспорта.'),
    'root': ('Directory that contains the export.', 'Каталог, в котором лежит экспорт.'),
    'period_seconds': ('How often the export is expected.', 'Как часто ожидается экспорт.'),
    'clock_skew_seconds': ('Allowed clock difference.', 'Допустимая разница часов.'),
    'stale_export_seconds': ('Warn when the export is older than this.', 'Предупреждать, когда экспорт старше этого.'),
    'stale_backup_seconds': ('Warn when the backup is older than this.', 'Предупреждать, когда резервная копия старше этого.'),
    'destinations': ('Backup destinations, one on each line.', 'Назначения резервных копий, по одному на строку.'),
    'host_id': ('Name of this machine in process history.', 'Имя этой машины в истории процессов.'),
    'retention_seconds': ('How long metrics are kept.', 'Сколько хранить метрики.'),
    'start_age_seconds': (
        'Age in seconds. Changing stored stages may require a new database.',
        'Возраст в секундах. Смена ступеней может потребовать новую базу.',
    ),
    'bucket_seconds': (
        'Bucket width in seconds. A new width may require a new database.',
        'Ширина окна в секундах. Для смены шага может понадобиться новая база.',
    ),
    'snapshot_retention_seconds': ('How long process snapshots are kept.', 'Сколько хранить снимки процессов.'),
    'event_retention_seconds': ('How long process events are kept.', 'Сколько хранить события процессов.'),
    'sample_retention_seconds': ('How long process samples are kept.', 'Сколько хранить выборки процессов.'),
    'max_inflight': ('How many Docker requests may run at once.', 'Сколько запросов к Docker может идти сразу.'),
    'systemd_unit': ('systemd unit to track.', 'Модуль systemd для наблюдения.'),
    'executable': ('Executable path to track.', 'Путь к программе для наблюдения.'),
    'mode': (
        'scanner: timer walk. subscriber: kernel events. mixed: only differences.',
        'scanner: обход по таймеру. subscriber: события ядра. mixed: только отличия.',
    ),
}

_BODY_CHOICES = ('default', 'auto', 'number')
_CHOICE_HINTS = {
    'default': (
        'Use the standard read depth of 65536 bytes. Longer bodies use the prefix unless strict_body_limit is on.',
        'Стандартная глубина чтения: 65536 байт. Более длинное тело идёт по префиксу, пока не включён strict_body_limit.',
    ),
    'auto': (
        'The deadline still applies. A long response may use traffic. Cannot combine with strict_body_limit.',
        'Дедлайн ограничен. Длительный ответ может расходовать трафик. Нельзя сочетать со strict_body_limit.',
    ),
    'number': (
        'Enter a positive read depth in bytes.',
        'Ввести положительную глубину чтения в байтах.',
    ),
    'scanner': (
        'Full walk on each interval, the same as before.',
        'Полный обход по интервалу, как раньше.',
    ),
    'subscriber': (
        'Kernel events. Full walk at start, after a loss, and on request.',
        'События ядра. Полный обход при старте, после потери и по запросу.',
    ),
    'mixed': (
        'Kernel events, plus a scheduled walk that records only differences.',
        'События ядра и плановый обход; в историю попадают только отличия.',
    ),
}


def field_hint(name, lang='en', module='core'):
    if name == 'id' and module == 'processes':
        pair = ('a-z, 0-9, hyphen except first. Up to 63 characters. docker-engine is reserved.',
                'a-z, 0-9, дефис после первого знака. До 63 знаков. docker-engine зарезервирован.')
    elif name == 'interval_seconds' and module == 'metrics':
        pair = ('Seconds between polls (1+). Changing a stored period needs a new database.',
                'Интервал опроса от 1 с. Для смены шага у ряда с данными нужна новая база.')
    elif name == 'interval_seconds' and module == 'processes':
        pair = ('Seconds between polls. Use a positive whole number.',
                'Интервал опроса в секундах. Укажите целое число от 1.')
    elif name == 'path' and module in ('metrics', 'processes'):
        pair = (
            'SQLite database file. Relative paths start in the config directory.',
            'Файл базы SQLite. Относительный путь считается от папки конфигурации.',
        )
    else:
        pair = _HINTS.get(str(name))
    if not pair:
        return ''
    return pair[1] if lang == 'ru' else pair[0]


def field_choices(module, name):
    if module == 'processes' and name == 'mode':
        return CENSUS_MODES
    if module == 'core' and name == 'interval_seconds':
        return ALIGNED_INTERVALS
    if module == 'core' and name == 'max_body_bytes':
        return _BODY_CHOICES
    return ()


def choice_hint(value, lang='en'):
    if isinstance(value, int) and not isinstance(value, bool):
        if lang == 'ru':
            return f'Свой интервал {value} с. Удаление поля возвращает общий интервал.'
        return f'Own interval of {value}s. Deleting the field returns to the general interval.'
    pair = _CHOICE_HINTS.get(str(value))
    if not pair:
        return ''
    return pair[1] if lang == 'ru' else pair[0]


def value_style(name, shown):
    if shown == '(not set)':
        return 'missing'
    if str(name) in _BOOLEANS and shown == 'yes':
        return 'add'
    if str(name) in _BOOLEANS and shown == 'no':
        return 'remove'
    if str(name) in _ENV_FIELDS:
        return 'env'
    return 'value'


def value_kind(module, key):
    if module == 'processes' and key == 'mode':
        return 'choice'
    if key in _BOOLEANS:
        return 'bool'
    if key in _SEQUENCES:
        return 'toml'
    if module == 'core' and key in _CORE_INTS:
        return 'int'
    if module != 'core' and (key.endswith('_seconds') or key == 'max_inflight'):
        return 'int'
    if module == 'core' and (
        key.endswith('_seconds') or key.endswith('_ms') or key in ('min_free_pct', 'min_free_bytes')
    ):
        return 'number'
    return 'str'


def scalar_items(value):
    """Scalar list items, without JSON brackets or quotes."""
    plain = _plain(value)
    if isinstance(plain, bool) or not isinstance(plain, list):
        return None
    if any(isinstance(item, (list, dict)) for item in plain):
        return None
    return [describe_value(item) for item in plain]


def describe_value(value):
    plain = _plain(value)
    if isinstance(plain, bool):
        return 'yes' if plain else 'no'
    if isinstance(plain, (list, dict)):
        return json.dumps(plain, ensure_ascii=False)
    return '' if plain is None else str(plain)


def _header(rows, key, title):
    if rows:
        rows.append(Row(f'{key}:gap', '', 'gap'))
    rows.append(Row(key, title, 'header'))


def _core_overview(session):
    rows = []
    _header(rows, 'h:root', 'General')
    rows.extend(_root_fields(session, [name for name in _ROOT_ORDER if name in CONFIG_FIELDS]))
    _header(rows, 'h:checks', 'Checks')
    checks = session.doc.get('checks') or []
    for index, item in enumerate(checks):
        ident = describe_value(item.get('id', ''))
        kind = describe_value(item.get('kind', ''))
        disabled = 'enabled' in item and _plain(item.get('enabled')) is False
        label = f'[{kind}]  {ident}'
        if disabled:
            label = f'{label}  off'
        rows.append(Row(
            f'check:{index}:{ident}', label, 'open',
            ('item', 'checks', index), deletable=True, detail=label,
        ))
    if 'export' in session.doc:
        _header(rows, 'h:export', 'Export')
        rows.append(Row('export', 'export', 'open', ('table', 'export'), deletable=True, detail='export'))
    return rows


def _source_row(session, key, name):
    defaults = source_defaults(session.module, name)
    values = session.doc.get(name, {})
    enabled = _plain(values.get('enabled', defaults['enabled']))
    interval = values.get('interval_seconds', defaults['interval_seconds'])
    label = f'{name}  {describe_value(interval)}s' if enabled else f'{name}  off'
    if name not in session.doc:
        return Row(key, f'{label} (default)', 'default', ('table', name))
    return Row(key, label, 'open', ('table', name), deletable=True, detail=label)


def _metrics_overview(session):
    rows = []
    _header(rows, 'h:storage', 'Storage')
    defaults = source_defaults(session.module, 'storage')
    if 'storage' in session.doc:
        rows.append(Row('storage', 'storage', 'open', ('table', 'storage'), deletable=True, detail='storage'))
        storage = session.doc['storage']
        if 'stages' not in storage:
            rows.append(Row('stages:default', 'stages  standard scheme (default)', 'header'))
        else:
            stages = storage.get('stages') or []
            if not stages:
                rows.append(Row('stages:empty', 'stages  none', 'header'))
            for index, item in enumerate(stages):
                age = describe_value(item.get('start_age_seconds', ''))
                width = describe_value(item.get('bucket_seconds', ''))
                label = f'stage {index + 1}  {age}s / {width}s'
                rows.append(Row(
                    f'stage:{index}', label, 'open', ('item', 'storage', 'stages', index),
                    deletable=True, detail=label,
                ))
    else:
        path = describe_value(defaults.get('path', ''))
        retention = describe_value(defaults.get('retention_seconds', ''))
        rows.append(Row(
            'storage:default',
            f'storage  {path}  {retention}s (default)',
            'default', ('table', 'storage'),
        ))
        rows.append(Row('stages:default', 'stages  standard scheme (default)', 'header'))
    _header(rows, 'h:groups', 'Groups')
    for name in GROUPS:
        rows.append(_source_row(session, f'group:{name}', name))
    return rows


def _process_overview(session):
    rows = []
    _header(rows, 'h:root', 'General')
    rows.extend(_root_fields(session, [name for name in _PROCESS_ROOT if name in PROCESS_FIELDS]))
    _header(rows, 'h:storage', 'Storage')
    if 'storage' in session.doc:
        rows.append(Row('storage', 'storage', 'open', ('table', 'storage'), deletable=True, detail='storage'))
    else:
        path = describe_value(source_defaults(session.module, 'storage').get('path', ''))
        rows.append(Row('storage:default', f'storage  {path} (default)', 'default', ('table', 'storage')))
    _header(rows, 'h:schedules', 'Schedules')
    for name in ('tracked', 'census'):
        rows.append(_source_row(session, f'schedule:{name}', name))
    _header(rows, 'h:docker', 'Docker')
    rows.append(_source_row(session, 'docker', 'docker'))
    _header(rows, 'h:cgroup_io', 'Cgroup I/O' if 'cgroup_io' in session.doc else 'Cgroup I/O  off (default)')
    if 'cgroup_io' in session.doc:
        enabled = _plain(session.doc['cgroup_io'].get('enabled', False))
        rows.append(Row(
            'cgroup_io', 'cgroup_io' if enabled else 'cgroup_io  off', 'open', ('table', 'cgroup_io'),
            deletable=True, detail='cgroup_io',
        ))
    _header(rows, 'h:rules', 'Rules')
    for index, item in enumerate(session.doc.get('rules') or []):
        ident = describe_value(item.get('id', ''))
        label = ident if _plain(item.get('enabled', True)) else f'{ident}  off'
        rows.append(Row(
            f'rule:{index}:{ident}', label, 'open', ('item', 'rules', index),
            deletable=True, detail=ident,
        ))
    return rows


def _root_fields(session, names):
    rows = []
    for name in names:
        present = name in session.doc
        value = session.doc.get(name) if present else None
        blank = 'no (default)' if name == 'split_utc_hour' and not present else None
        rows.append(_field_row(
            session.module, (name,), name, value, present, locked=name in _LOCKED, blank=blank,
        ))
    return rows


def _table_fields(session, table, fields, order):
    container = session.doc.get(table, {})
    defaults = source_defaults(session.module, table)
    names = [name for name in order if name in fields]
    names.extend(sorted(fields - set(names) - {'stages'}))
    return [
        _field_row(
            session.module, (table, name), name, container.get(name), name in container, locked=name in _LOCKED,
            blank=f'{describe_value(defaults[name])} (default)' if name in defaults else None,
        )
        for name in names
    ]


def _indexed_fields(session, prefix, fields, order):
    container = session.doc
    for part in prefix:
        container = container[part]
    names = [name for name in order if name in fields]
    names.extend(sorted(set(fields) - set(names)))
    rows = []
    for name in names:
        present = name in container
        locked = name in _LOCKED or prefix[0] == 'storage'
        rows.append(_field_row(
            session.module, prefix + (name,), name, container.get(name) if present else None, present, locked=locked,
        ))
    return rows


def _check_rows(session, index):
    item = session.doc['checks'][index]
    kind = str(item.get('kind', ''))
    fields = set(CHECK_FIELDS) | set(KINDS.get(kind, ()))
    order = (
        'id', 'kind', 'enabled', 'interval_seconds', 'timeout_seconds', 'warn_after_ms',
        'host', 'url', 'expected', 'max_body_bytes', 'strict_body_limit', 'allowed_redirects',
        'path', 'min_free_inodes', 'volume', 'require_rw', 'ext4_errors',
    )
    names = [name for name in order if name in fields]
    names.extend(sorted(fields - set(names)))
    rows = []
    for name in names:
        kind_override = None
        blank = None
        if name == 'interval_seconds':
            kind_override = 'choice'
            if name not in item:
                blank = f'inherits {describe_value(session.doc.get("interval_seconds", ""))}'
        elif name == 'max_body_bytes':
            kind_override = 'choice'
            if name not in item:
                blank = 'default 65536'
        elif name == 'strict_body_limit' and name not in item:
            blank = 'no'
        elif name == 'allowed_redirects' and name not in item:
            blank = '0'
        rows.append(_field_row(
            'core', ('checks', index, name), name,
            item.get(name) if name in item else None, name in item,
            locked=name in _LOCKED, kind=kind_override, blank=blank,
        ))
    return rows


def _field_row(module, parts, name, value, present, *, locked, kind=None, blank=None):
    items = scalar_items(value) if present else None
    if items is not None:
        shown = ', '.join(items)
        label = name
    else:
        shown = describe_value(value) if present else (blank or '(not set)')
        label = f'{name}  {shown}'
    pointer = ('field', *parts)
    fixed = name == 'kind' and parts[:1] == ('checks',)
    return Row(
        key='field:' + '.'.join(str(part) for part in parts),
        label=label,
        action='fixed' if fixed else 'edit',
        pointer=pointer,
        value_kind=kind or value_kind(module, name),
        deletable=present and not locked,
        detail=name if items is None else f'{name}  {shown}',
    )
