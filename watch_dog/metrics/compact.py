"""Packed window pages for metrics history.

Hot samples of many series share one rowid table, so a poll rewrites a few
leaves instead of a separate primary-key tail per series. Repeated slot updates
change the row body only: the unique key ``(series_id, bucket_seconds)`` stays
put, so that index is not dirtied on every poll. Lookups stay on that key and
on the rowid of the found page; the hot table holds at most one live page per
series width. Every ``HOT_SLOTS`` aligned samples a block is sealed into
``window_cold``. Slots stay discrete: a hole is not a value, and each slot
keeps its own min, max, sum and count.

``windows`` is a SQL view over those pages, so ``metrics_history_v1`` and a
plain ``SELECT`` from ``windows`` still return one row per stored sample.
REAL columns keep the IEEE value; nothing is re-encoded as JSON.

A classic file is rewritten in short batches only when the opener asks for
``layout='compact'``. The classic ``windows`` table stays the source of truth
until the last swap transaction. An interrupted pack is discarded on the next
open so a classic writer cannot leave packed pages behind a changed table.
Rollback rebuilds that table from packed slots in ``ord`` order through SQL,
without loading the history into Python. The same swap transaction recreates
``metrics_history_v1``, so a reader after COMMIT still sees the public history.

Rollup, closed-range checks, retention and SMART look up packed pages by
series, width and ``base_start``. Work stays proportional to the widths and
the pages that overlap the requested range, not to the length of history.

A current slot at or after the newest parent end cannot be closed, so the
page search is skipped. Parent ends stay in a connection map that inserts
update and deletes or rollback drop. A metric-wide child minimum walks cold
pages in ``base_start`` order and stops once a later page cannot beat the
best start already found.
"""
import math
import sqlite3


LAYOUT_NAME = 'compact-pages-v2'
MIGRATE_NAME = 'compact-migrating-v2'
HOT_SLOTS = 8
SERIES_BLOCK = 8
COPY_BATCH = 2000
_SLOT_FIELDS = ('value_min', 'value_max', 'value_sum', 'sample_count', 'ord')
# sqlite3.Connection has no __dict__ on CPython 3.14, so the insertion counter
# cannot live on the connection. The map is keyed by id(conn) and dropped on
# close or rollback, then rebuilt from the packed pages.
_ORD = {}
# Page and series lookups stay in this map only while the connection is inside
# a transaction. Commit, rollback and close drop it so a later reader cannot
# see a page that SQLite already discarded.
_CACHE = {}
# Newest end per stored width. Unlike ``_CACHE``, this map survives commit so a
# later poll can reject an uncovered current slot without rereading pages.
# Rollback, delete, migration and close drop it; the next check rebuilds from
# the packed pages that SQLite still holds.
_CLOSED = {}
_OPS = {'page_fetch': 0, 'slot_decode': 0, 'full_scan': 0}
_PAGE_META = 'series_id, bucket_seconds, base_start, stride, present'
_PAGE_VALUES = (
    _PAGE_META + ', '
    + ', '.join(
        f'min{index}, max{index}, sum{index}, cnt{index}'
        for index in range(HOT_SLOTS))
)
_INT_MIN = -2**63
_FLOAT_MAX = 1.7976931348623157e308
_CLASSIC_WINDOWS = '''CREATE TABLE windows(
            metric TEXT NOT NULL,
            target_id TEXT NOT NULL,
            bucket_start INTEGER NOT NULL,
            bucket_seconds INTEGER NOT NULL,
            value_min REAL NOT NULL,
            value_max REAL NOT NULL,
            value_sum REAL NOT NULL,
            sample_count INTEGER NOT NULL CHECK(sample_count > 0),
            PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds))'''


def reset_ops():
    """Clear packed-page work counters. Tests use them to bound history growth."""
    for key in _OPS:
        _OPS[key] = 0


def ops():
    return dict(_OPS)


def _note_page():
    _OPS['page_fetch'] += 1


def _note_scan():
    _OPS['full_scan'] += 1


class CompactError(RuntimeError):
    pass


def _slot_columns():
    columns = []
    for index in range(HOT_SLOTS):
        columns.extend((
            f'min{index} REAL',
            f'max{index} REAL',
            f'sum{index} REAL',
            f'cnt{index} INTEGER',
            f'ord{index} INTEGER',
        ))
    return ',\n        '.join(columns)


_PAGE_COLUMNS = _slot_columns()
_HOT_VALUE_COLUMNS = (
    'series_id', 'bucket_seconds', 'base_start', 'stride', 'present',
) + tuple(
    f'{field}{index}'
    for index in range(HOT_SLOTS)
    for field in ('min', 'max', 'sum', 'cnt', 'ord')
)
_HOT_PK = ('series_id', 'bucket_seconds')

TABLES = (
    '''CREATE TABLE IF NOT EXISTS series_keys(
        series_id INTEGER PRIMARY KEY,
        metric TEXT NOT NULL,
        target_id TEXT NOT NULL,
        UNIQUE(metric, target_id))''',
    f'''CREATE TABLE IF NOT EXISTS window_hot(
        series_id INTEGER NOT NULL,
        bucket_seconds INTEGER NOT NULL,
        base_start INTEGER NOT NULL,
        stride INTEGER NOT NULL,
        present INTEGER NOT NULL,
        {_PAGE_COLUMNS},
        PRIMARY KEY(series_id, bucket_seconds)
    )''',
    f'''CREATE TABLE IF NOT EXISTS window_cold(
        base_start INTEGER NOT NULL,
        bucket_seconds INTEGER NOT NULL,
        series_id INTEGER NOT NULL,
        stride INTEGER NOT NULL,
        present INTEGER NOT NULL,
        {_PAGE_COLUMNS},
        PRIMARY KEY(base_start, bucket_seconds, series_id)
    ) WITHOUT ROWID''',
    f'''CREATE INDEX IF NOT EXISTS window_cold_by_series
       ON window_cold((series_id / {SERIES_BLOCK}), bucket_seconds, base_start, series_id)''',
)
_COLD_TABLE = 'window_cold'
_COLD_INDEX = 'window_cold_by_series'
_COLD_INDEX_CREATE = (
    f'CREATE INDEX {_COLD_INDEX} ON {_COLD_TABLE}'
    f'((series_id / {SERIES_BLOCK}), bucket_seconds, base_start, series_id)'
)
_COLD_COLUMNS = (
    'base_start', 'bucket_seconds', 'series_id', 'stride', 'present',
    *(
        name
        for index in range(HOT_SLOTS)
        for name in (f'min{index}', f'max{index}', f'sum{index}', f'cnt{index}', f'ord{index}')
    ),
)
_COLD_PK = ('base_start', 'bucket_seconds', 'series_id')


def _series_match(column='series_id'):
    """Equality that can seek the cold series-block index and keep the series."""
    return (
        f'{column} / {SERIES_BLOCK} = ? / {SERIES_BLOCK} AND {column}=?'
    )


def _series_join(left, right):
    """Join equality that keeps neighbouring series in one index block."""
    return (
        f'({left} / {SERIES_BLOCK}) = ({right} / {SERIES_BLOCK}) AND {left} = {right}'
    )


def _series_args(series_id, *rest):
    series_id = int(series_id)
    return (series_id, series_id, *rest)


def _page_series_join(table):
    """Hot pages seek the rowid primary key; cold pages seek the blocked index."""
    if table == 'window_hot':
        return 'p.series_id = k.series_id'
    return _series_join('p.series_id', 'k.series_id')


def _slot_numbers_sql():
    """Eight slot indexes as a constant table. CROSS JOIN expands a page once."""
    return (
        '(SELECT 0 AS slot'
        + ''.join(f' UNION ALL SELECT {slot}' for slot in range(1, HOT_SLOTS))
        + ')'
    )


def _slot_case(alias, prefix):
    arms = ' '.join(
        f'WHEN {slot} THEN {alias}.{prefix}{slot}' for slot in range(HOT_SLOTS))
    return f'CASE s.slot {arms} END'


def _windows_branch(table):
    """One page walk per table: series join first, then CROSS JOIN of slots."""
    return (
        'SELECT k.metric AS metric, k.target_id AS target_id, '
        'p.base_start + s.slot * p.stride AS bucket_start, '
        'p.bucket_seconds AS bucket_seconds, '
        f'CAST({_slot_case("p", "min")} AS REAL) AS value_min, '
        f'CAST({_slot_case("p", "max")} AS REAL) AS value_max, '
        f'CAST({_slot_case("p", "sum")} AS REAL) AS value_sum, '
        f'CAST({_slot_case("p", "cnt")} AS INTEGER) AS sample_count '
        f'FROM series_keys AS k JOIN {table} AS p ON {_page_series_join(table)} '
        f'CROSS JOIN {_slot_numbers_sql()} AS s '
        'WHERE (p.present & (1 << s.slot)) != 0'
    )


def _windows_view_sql():
    return (
        'CREATE VIEW windows AS\n'
        + _windows_branch('window_hot')
        + '\nUNION ALL\n'
        + _windows_branch('window_cold')
    )


WINDOWS_VIEW = _windows_view_sql()
METRICS_HISTORY_VIEW = '''CREATE VIEW metrics_history_v1 AS
        SELECT metric, target_id, bucket_start,
               bucket_start + bucket_seconds AS bucket_end, bucket_seconds,
               strftime('%Y-%m-%dT%H:%M:%SZ', bucket_start, 'unixepoch') AS bucket_start_utc,
               strftime('%Y-%m-%dT%H:%M:%SZ', bucket_start + bucket_seconds, 'unixepoch') AS bucket_end_utc,
               value_min AS "min", value_max AS "max", value_sum AS "sum",
               sample_count AS "count", CAST(value_sum AS REAL) / sample_count AS average
        FROM windows'''
WINDOWS_TRIGGERS = (
    'DROP TRIGGER IF EXISTS windows_instead_insert',
    'DROP TRIGGER IF EXISTS windows_instead_delete',
    'DROP TRIGGER IF EXISTS windows_instead_update',
    '''CREATE TRIGGER windows_instead_insert INSTEAD OF INSERT ON windows
       BEGIN
         SELECT wd_pack_window(
           NEW.metric, NEW.target_id, NEW.bucket_start, NEW.bucket_seconds,
           NEW.value_min, NEW.value_max, NEW.value_sum, NEW.sample_count);
       END''',
    '''CREATE TRIGGER windows_instead_delete INSTEAD OF DELETE ON windows
       BEGIN
         SELECT wd_delete_window(
           OLD.metric, OLD.target_id, OLD.bucket_start, OLD.bucket_seconds);
       END''',
    '''CREATE TRIGGER windows_instead_update INSTEAD OF UPDATE ON windows
       BEGIN
         SELECT RAISE(ABORT, 'windows rows are replaced by delete and insert');
       END''',
)


def layout_token(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone()
    return None if row is None else row['value']


def detect_layout(conn):
    """Return ``classic``, ``migrating`` or ``compact``. Refuse a mixed file."""
    token = layout_token(conn)
    objects = {
        (row[0], row[1])
        for row in conn.execute("SELECT type, name FROM sqlite_master WHERE name IN "
                                "('windows', 'window_hot', 'window_cold', 'series_keys')")}
    tables = {name for kind, name in objects if kind == 'table'}
    views = {name for kind, name in objects if kind == 'view'}
    packed_names = {'window_hot', 'window_cold', 'series_keys'}
    packed = bool(tables & packed_names)
    packed_complete = packed_names <= tables
    windows_table = 'windows' in tables
    windows_view = 'windows' in views
    if token is None:
        if packed or windows_view:
            raise CompactError('unsupported metrics layout')
        return 'classic'
    if token == MIGRATE_NAME:
        if not windows_table:
            raise CompactError('unsupported metrics layout')
        return 'migrating'
    # Compact is usable only when every packed table is present. A leftover
    # sibling table must not make a damaged file look openable, and CREATE
    # TABLE IF NOT EXISTS must not rebuild a dropped page on the next open.
    if token != LAYOUT_NAME or not packed_complete or not windows_view or windows_table:
        raise CompactError('unsupported metrics layout')
    return 'compact'


def register(conn):
    conn.create_function('wd_pack_window', 8, lambda *args: _sql_pack(conn, args))
    conn.create_function('wd_delete_window', 4, lambda *args: _sql_delete(conn, args))


def install_compact_schema(conn):
    for statement in TABLES:
        conn.execute(statement)
    ensure_hot_rowid(conn)
    ensure_cold_series_index(conn)
    _ensure_ord(conn)


def _cell(row, key, index):
    if isinstance(row, sqlite3.Row):
        return row[key]
    return row[index]


def _hot_listed(conn):
    """Return the ``PRAGMA table_list`` row for ``window_hot``, or ``None``."""
    for row in conn.execute('PRAGMA table_list'):
        if _cell(row, 'name', 1) == 'window_hot' and _cell(row, 'type', 2) == 'table':
            return row
    return None


def _hot_pk_columns(conn):
    keyed = []
    for row in conn.execute('PRAGMA table_info(window_hot)'):
        pk = int(_cell(row, 'pk', 5))
        if pk:
            keyed.append((pk, _cell(row, 'name', 1)))
    keyed.sort()
    return tuple(name for _pk, name in keyed)


def _windows_type(conn):
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()
    if row is None:
        return None
    return row['type'] if isinstance(row, sqlite3.Row) else row[0]


def _index_columns(conn, name):
    quoted = '"' + str(name).replace('"', '""') + '"'
    columns = []
    for row in conn.execute(f'PRAGMA index_info({quoted})'):
        columns.append(_cell(row, 'name', 2))
    return tuple(columns)


def _hot_pk_index_ready(conn):
    """True when the hot primary key is a full unique index, not a partial one."""
    found = False
    for row in conn.execute('PRAGMA index_list(window_hot)'):
        if _cell(row, 'origin', 3) != 'pk':
            continue
        unique = int(_cell(row, 'unique', 2))
        partial = int(_cell(row, 'partial', 4))
        if unique != 1 or partial != 0:
            return False
        if _index_columns(conn, _cell(row, 'name', 1)) != _HOT_PK:
            return False
        found = True
    return found


def _hot_table_ready(conn):
    """True when ``window_hot`` is a rowid table keyed by series and width.

    Readiness comes from ``PRAGMA table_list``, ``table_info`` and
    ``index_list``. The CREATE SQL text is not consulted, so a CHECK string
    cannot hide or fake WITHOUT ROWID storage.
    """
    listed = _hot_listed(conn)
    if listed is None:
        return False
    if int(_cell(listed, 'wr', 4)) != 0:
        return False
    if _hot_pk_columns(conn) != _HOT_PK:
        return False
    return _hot_pk_index_ready(conn)


def _hot_column_names(conn):
    names = []
    for row in conn.execute('PRAGMA table_xinfo(window_hot)'):
        hidden = int(_cell(row, 'hidden', 6))
        if hidden:
            continue
        names.append(_cell(row, 'name', 1))
    return tuple(names)


def _assert_hot_rebuild_source(conn):
    """Refuse a rebuild that would drop unknown hot columns, indexes or triggers."""
    actual = set(_hot_column_names(conn))
    expected = set(_HOT_VALUE_COLUMNS)
    if actual != expected:
        raise CompactError('packed hot table has unknown fields')
    for row in conn.execute('PRAGMA index_list(window_hot)'):
        origin = _cell(row, 'origin', 3)
        unique = int(_cell(row, 'unique', 2))
        partial = int(_cell(row, 'partial', 4))
        columns = _index_columns(conn, _cell(row, 'name', 1))
        if origin == 'pk' and unique == 1 and partial == 0 and columns == _HOT_PK:
            continue
        raise CompactError('packed hot table has unknown indexes')
    trigger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='window_hot' LIMIT 1"
    ).fetchone()
    if trigger is not None:
        raise CompactError('packed hot table has unknown triggers')


def _drop_compact_windows_objects(conn):
    """Drop compact public objects. Leave a classic ``windows`` table untouched."""
    if _windows_type(conn) == 'table':
        return
    conn.execute('DROP VIEW IF EXISTS metrics_history_v1')
    conn.execute('DROP TRIGGER IF EXISTS windows_instead_insert')
    conn.execute('DROP TRIGGER IF EXISTS windows_instead_delete')
    conn.execute('DROP TRIGGER IF EXISTS windows_instead_update')
    conn.execute('DROP VIEW IF EXISTS windows')


def ensure_hot_rowid(conn):
    """Rebuild a Compact 5 or unpacked hot table as a keyed rowid table.

    Compact 5 stores the live page in a WITHOUT ROWID primary-key tree, so a
    slot update rewrites that key leaf. A prototype rowid table without the
    unique key makes ``series_id`` lookups scan. The rebuilt table keeps the
    implicit rowid as the record address and restores
    ``PRIMARY KEY(series_id, bucket_seconds)`` so uniqueness and indexed
    lookup stay in SQLite. Public ``windows`` rows stay the same. The rebuild
    runs in the caller's transaction and refuses an external call that is not
    already inside one. Extra hot columns, indexes or triggers stop the
    rebuild before any drop. A classic ``windows`` table is not dropped: that
    table remains the source of truth until the compact swap.
    """
    if _hot_listed(conn) is None or _hot_table_ready(conn):
        return
    _assert_hot_rebuild_source(conn)
    if not conn.in_transaction:
        raise CompactError('packed hot rebuild requires a transaction')
    forget_cache(conn)
    forget_bounds(conn)
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='window_hot_rowid'").fetchone() is not None:
        raise CompactError('packed hot rebuild is blocked')
    _drop_compact_windows_objects(conn)
    conn.execute(
        f'''CREATE TABLE window_hot_rowid(
            series_id INTEGER NOT NULL,
            bucket_seconds INTEGER NOT NULL,
            base_start INTEGER NOT NULL,
            stride INTEGER NOT NULL,
            present INTEGER NOT NULL,
            {_PAGE_COLUMNS},
            PRIMARY KEY(series_id, bucket_seconds)
        )''')
    columns = ', '.join(_HOT_VALUE_COLUMNS)
    try:
        conn.execute(f'INSERT INTO window_hot_rowid({columns}) SELECT {columns} FROM window_hot')
    except sqlite3.IntegrityError as exc:
        raise CompactError('packed windows contain a duplicate') from exc
    conn.execute('DROP TABLE window_hot')
    conn.execute('ALTER TABLE window_hot_rowid RENAME TO window_hot')


def _sql_text(row, key='sql', index=0):
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return row[key]
    return row[index]


def _compact_sql(sql):
    if not sql:
        return ''
    return ''.join(str(sql).split()).lower().rstrip(';')


def _allowed_cold_index_kind(sql):
    """Return ``c5``, ``da`` or ``None`` for a stored cold-series index statement."""
    compact = _compact_sql(sql)
    allowed = {
        f'createindex{_COLD_INDEX}on{_COLD_TABLE}(series_id,bucket_seconds,base_start)': 'c5',
        f'createindexifnotexists{_COLD_INDEX}on{_COLD_TABLE}(series_id,bucket_seconds,base_start)': 'c5',
        (
            f'createindex{_COLD_INDEX}on{_COLD_TABLE}'
            f'((series_id/{SERIES_BLOCK}),bucket_seconds,base_start,series_id)'
        ): 'da',
        (
            f'createindexifnotexists{_COLD_INDEX}on{_COLD_TABLE}'
            f'((series_id/{SERIES_BLOCK}),bucket_seconds,base_start,series_id)'
        ): 'da',
    }
    return allowed.get(compact)


def _named_index(conn, name):
    row = conn.execute(
        "SELECT tbl_name, sql FROM sqlite_master WHERE type='index' AND name=?",
        (name,)).fetchone()
    if row is None:
        return None
    table = row['tbl_name'] if isinstance(row, sqlite3.Row) else row[0]
    sql = row['sql'] if isinstance(row, sqlite3.Row) else row[1]
    return table, sql


def _window_cold_schema_known(conn):
    """True when ``window_cold`` matches the packed Compact 5 / DA table."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (_COLD_TABLE,)).fetchone()
    sql = _sql_text(row)
    if not sql or 'WITHOUT ROWID' not in sql.upper():
        return False
    info = list(conn.execute(f'PRAGMA table_info({_COLD_TABLE})'))
    names = tuple(
        item['name'] if isinstance(item, sqlite3.Row) else item[1]
        for item in info)
    if names != _COLD_COLUMNS:
        return False
    keyed = []
    for item in info:
        pk = int(item['pk'] if isinstance(item, sqlite3.Row) else item[5])
        name = item['name'] if isinstance(item, sqlite3.Row) else item[1]
        if pk:
            keyed.append((pk, name))
    keyed.sort()
    return tuple(name for _pk, name in keyed) == _COLD_PK


def _drop_owned_cold_series_index(conn):
    """Drop ``window_cold_by_series`` only when it belongs to ``window_cold``."""
    found = _named_index(conn, _COLD_INDEX)
    if found is None:
        return
    table, sql = found
    if table != _COLD_TABLE:
        raise CompactError('cold series index belongs to another table')
    if _allowed_cold_index_kind(sql) is None:
        raise CompactError('unsupported packed cold series index')
    conn.execute(f'DROP INDEX {_COLD_INDEX}')


def _ensure_cold_series_index_body(conn):
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found = _named_index(conn, _COLD_INDEX)
    if _COLD_TABLE not in tables:
        if found is not None:
            raise CompactError('cold series index belongs to another table')
        return
    if not _window_cold_schema_known(conn):
        raise CompactError('unsupported packed cold table')
    if found is None:
        conn.execute(_COLD_INDEX_CREATE)
        return
    table, sql = found
    if table != _COLD_TABLE:
        raise CompactError('cold series index belongs to another table')
    kind = _allowed_cold_index_kind(sql)
    if kind is None:
        raise CompactError('unsupported packed cold series index')
    if kind == 'da':
        return
    _drop_owned_cold_series_index(conn)
    conn.execute(_COLD_INDEX_CREATE)


def ensure_cold_series_index(conn):
    """Replace a Compact 5 series index with the blocked expression index.

    Compact 5 stores ``window_cold_by_series(series_id, bucket_seconds, base_start)``.
    ``CREATE INDEX IF NOT EXISTS`` leaves that definition in place, so an opener
    rebuilds the secondary index when the stored SQL is the known Compact 5 form.
    The ``window_cold`` table, its rows and its primary key stay unchanged.
    Unknown table or index DDL is refused. ``DROP INDEX`` runs only after the
    stored name is confirmed to belong to ``window_cold``. The rebuild runs in
    the caller's transaction, or in a short transaction of its own so a failure
    between ``DROP INDEX`` and ``CREATE INDEX`` restores the previous index.
    """
    started = False
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
        started = True
    try:
        _ensure_cold_series_index_body(conn)
        if started:
            conn.execute('COMMIT')
    except BaseException:
        if started:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
        raise


def install_history_view(conn):
    """Publish ``metrics_history_v1`` over the current ``windows`` table or view."""
    conn.execute('DROP VIEW IF EXISTS metrics_history_v1')
    conn.execute(METRICS_HISTORY_VIEW)


def install_windows_view(conn):
    # Same transaction as the view rebuild, so a crash cannot leave compact
    # pages without the public ``windows`` view. A classic file still stores
    # ``windows`` as a table; that object must stay in place.
    if _windows_type(conn) == 'table':
        raise CompactError('classic windows table is still in place')
    ensure_hot_rowid(conn)
    ensure_cold_series_index(conn)
    conn.execute('DROP VIEW IF EXISTS metrics_history_v1')
    conn.execute('DROP VIEW IF EXISTS windows')
    conn.execute(WINDOWS_VIEW)
    for statement in WINDOWS_TRIGGERS:
        conn.execute(statement)
    register(conn)
    install_history_view(conn)


def begin_migration(conn):
    install_compact_schema(conn)
    conn.execute(
        '''INSERT INTO metadata(key, value) VALUES('layout', ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
        (MIGRATE_NAME,))
    conn.execute(
        '''INSERT INTO metadata(key, value) VALUES('window_ord', '0')
           ON CONFLICT(key) DO NOTHING''')
    conn.execute(
        '''INSERT INTO metadata(key, value) VALUES('layout_copy', '0')
           ON CONFLICT(key) DO UPDATE SET value=excluded.value''')


def _copy_cursor(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key='layout_copy'").fetchone()
    if row is None:
        return 0
    try:
        cursor = int(row['value'])
    except (TypeError, ValueError) as exc:
        raise CompactError('compact copy cursor is corrupt') from exc
    if cursor < 0:
        raise CompactError('compact copy cursor is corrupt')
    return cursor


def _set_copy_cursor(conn, rowid):
    conn.execute(
        '''INSERT INTO metadata(key, value) VALUES('layout_copy', ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
        (str(int(rowid)),))


def copy_classic_batch(conn, limit=COPY_BATCH):
    """Copy up to ``limit`` classic rows that are not packed yet. Return copied count."""
    last = _copy_cursor(conn)
    copied = 0
    advanced = last
    cursor = conn.execute(
        '''SELECT rowid, metric, target_id, bucket_start, bucket_seconds,
                  value_min, value_max, value_sum, sample_count
           FROM windows
           WHERE rowid > ?
           ORDER BY rowid''',
        (last,))
    try:
        for row in cursor:
            advanced = int(row['rowid'])
            if has_window(
                    conn, row['metric'], row['target_id'],
                    int(row['bucket_start']), int(row['bucket_seconds'])):
                continue
            try:
                append_window(
                    conn, row['metric'], row['target_id'], int(row['bucket_start']),
                    int(row['bucket_seconds']), row['value_min'], row['value_max'],
                    row['value_sum'], int(row['sample_count']), ordinal=int(row['rowid']))
            except (CompactError, sqlite3.IntegrityError, TypeError, ValueError) as exc:
                raise CompactError('classic window is corrupt') from exc
            copied += 1
            if copied >= limit:
                break
    finally:
        cursor.close()
    if advanced != last:
        _set_copy_cursor(conn, advanced)
    return copied


def classic_pending(conn):
    classic = conn.execute('SELECT COUNT(*) FROM windows').fetchone()[0]
    return int(classic) - _packed_count(conn)


def finish_migration(conn):
    forget_cache(conn)
    forget_bounds(conn)
    if classic_pending(conn) != 0:
        raise CompactError('classic windows remain after compact copy')
    previous_temp = int(conn.execute('PRAGMA temp_store').fetchone()[0])
    conn.execute('PRAGMA temp_store=FILE')
    try:
        _assert_packed_integrity(conn)
    finally:
        conn.execute(f'PRAGMA temp_store={previous_temp}')
    conn.execute('DROP VIEW IF EXISTS metrics_history_v1')
    conn.execute('DROP TABLE windows')
    install_windows_view(conn)
    conn.execute(
        '''INSERT INTO metadata(key, value) VALUES('layout', ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
        (LAYOUT_NAME,))
    conn.execute("DELETE FROM metadata WHERE key='layout_copy'")


def abort_migration(conn):
    """Drop a partial pack and keep the classic windows table."""
    forget_cache(conn)
    forget_bounds(conn)
    # DROP TABLE removes indexes that belong to the packed tables. Dropping the
    # index by name would also remove a same-named index of a foreign table.
    for name in ('window_hot', 'window_cold', 'series_keys'):
        conn.execute(f'DROP TABLE IF EXISTS {name}')
    conn.execute("DELETE FROM metadata WHERE key IN ('layout', 'window_ord', 'layout_copy')")


def restore_classic(conn):
    """Rebuild the classic rowid table from packed pages. Used for rollback.

    Classic retention walks equal starts by rowid. Insert packed slots in
    ``ord`` order so a later migrate keeps the same ties. The history stays in
    SQLite: Python does not load or sort the window list. The caller holds the
    transaction, so a crash or a corrupt page leaves the compact file intact.
    """
    forget_cache(conn)
    forget_bounds(conn)
    if detect_layout(conn) != 'compact':
        raise CompactError('metrics layout is not compact')
    previous_temp = int(conn.execute('PRAGMA temp_store').fetchone()[0])
    conn.execute('PRAGMA temp_store=FILE')
    try:
        _assert_packed_integrity(conn)
        packed = _packed_count(conn)
        conn.execute('DROP TRIGGER IF EXISTS windows_instead_insert')
        conn.execute('DROP TRIGGER IF EXISTS windows_instead_delete')
        conn.execute('DROP TRIGGER IF EXISTS windows_instead_update')
        conn.execute('DROP VIEW IF EXISTS metrics_history_v1')
        conn.execute('DROP VIEW windows')
        conn.execute(_CLASSIC_WINDOWS)
        try:
            conn.execute(
                f'''INSERT INTO windows(
                       metric, target_id, bucket_start, bucket_seconds,
                       value_min, value_max, value_sum, sample_count)
                   SELECT metric, target_id, bucket_start, bucket_seconds,
                          value_min, value_max, value_sum, sample_count
                   FROM ({_packed_slots_sql()}) AS packed
                   ORDER BY packed.ord, packed.metric, packed.target_id,
                            packed.bucket_start, packed.bucket_seconds''')
        except sqlite3.IntegrityError as exc:
            raise CompactError('packed windows cannot rebuild the classic table') from exc
        restored = int(conn.execute('SELECT COUNT(*) FROM windows').fetchone()[0])
        if restored != packed:
            raise CompactError('classic restore did not copy every window')
        conn.execute('DROP TABLE window_hot')
        conn.execute('DROP TABLE window_cold')
        conn.execute('DROP TABLE series_keys')
        conn.execute("DELETE FROM metadata WHERE key IN ('layout', 'window_ord', 'layout_copy')")
        install_history_view(conn)
    finally:
        conn.execute(f'PRAGMA temp_store={previous_temp}')


def list_windows(conn):
    rows = []
    for item in _iter_slots(conn):
        rows.append(item)
    rows.sort(key=lambda row: (
        row['metric'], row['target_id'], row['bucket_start'], row['bucket_seconds']))
    return rows


def append_window(conn, metric, target_id, bucket_start, bucket_seconds,
                  value_min, value_max, value_sum, count, ordinal=None):
    bucket_start = _whole(bucket_start, 'window time is not a whole number')
    bucket_seconds = _whole(bucket_seconds, 'window width must be positive')
    if bucket_seconds <= 0:
        raise sqlite3.IntegrityError('window width must be positive')
    entry = (
        _real(value_min), _real(value_max), _real(value_sum), _count(count),
        _next_ord(conn) if ordinal is None else int(ordinal),
    )
    if ordinal is not None:
        _note_ord(conn, ordinal)
    series_id = _ensure_series(conn, metric, target_id)
    if bucket_start % bucket_seconds != 0:
        if _slot_taken(conn, series_id, bucket_start, bucket_seconds):
            raise sqlite3.IntegrityError('window already exists')
        _insert_cold_single(conn, series_id, bucket_seconds, bucket_start, entry)
        _closed_note_insert(conn, metric, target_id, bucket_start, bucket_seconds)
        return
    base, index = _grid(bucket_start, bucket_seconds)
    hot = _hot_row(conn, series_id, bucket_seconds)
    if hot is not None and int(hot['base_start']) == base:
        if int(hot['present']) & (1 << index):
            raise sqlite3.IntegrityError('window already exists')
        _put_page(conn, 'window_hot', hot, index, entry)
        if index == HOT_SLOTS - 1:
            _seal(conn, series_id, bucket_seconds)
        _closed_note_insert(conn, metric, target_id, bucket_start, bucket_seconds)
        return
    if hot is not None and base > int(hot['base_start']):
        _seal(conn, series_id, bucket_seconds)
        hot = None
    if hot is not None and base < int(hot['base_start']):
        _put_cold_grid(conn, series_id, bucket_seconds, base, index, entry)
        _closed_note_insert(conn, metric, target_id, bucket_start, bucket_seconds)
        return
    if _cold_meta(conn, base, bucket_seconds, series_id) is not None:
        _put_cold_grid(conn, series_id, bucket_seconds, base, index, entry)
        _closed_note_insert(conn, metric, target_id, bucket_start, bucket_seconds)
        return
    _insert_hot(conn, series_id, bucket_seconds, base, bucket_seconds, index, entry)
    if index == HOT_SLOTS - 1:
        _seal(conn, series_id, bucket_seconds)
    _closed_note_insert(conn, metric, target_id, bucket_start, bucket_seconds)


def has_window(conn, metric, target_id, bucket_start, bucket_seconds):
    series_id = _series_id(conn, metric, target_id)
    if series_id is None:
        return False
    return _slot_taken(conn, series_id, bucket_start, bucket_seconds)


def covers_slot(conn, metric, target_id, slot, interval, widest):
    slot = int(slot)
    interval = int(interval)
    widest = int(widest)
    closed_end = _closed_end_bound(conn, metric, target_id, interval)
    if closed_end is None or slot >= closed_end:
        return False
    series_id = _series_id(conn, metric, target_id)
    if series_id is None:
        return False
    for width in _series_widths(conn, series_id):
        if width <= interval:
            continue
        begin_lo = slot - widest + 1
        cover_lo = slot - width + 1
        if begin_lo < cover_lo:
            begin_lo = cover_lo
        if _width_has_begin(conn, series_id, width, begin_lo, slot + 1, slot, width):
            return True
    return False


def latest_before(conn, metric, target_id, slot):
    """Newest stored window with ``bucket_start < slot``.

    Classic ``ORDER BY bucket_start DESC LIMIT 1`` has no width clause. Equal
    starts keep the wider parent, matching a reverse primary-key walk.
    """
    series_id = _series_id(conn, metric, target_id)
    if series_id is None:
        return None
    slot = int(slot)
    best = None
    for width in _series_widths(conn, series_id):
        found = _latest_width_before(conn, series_id, width, slot)
        if found is None:
            continue
        begin, entry = found
        key = (begin, width)
        if best is None or key > best[0]:
            best = (key, entry)
    if best is None:
        return None
    (begin, _width), entry = best
    return {
        'value_min': entry[0],
        'value_max': entry[1],
        'value_sum': entry[2],
        'sample_count': entry[3],
        'bucket_start': begin,
    }


def has_metric_windows(conn, target_id, metrics):
    if not metrics:
        return False
    binds = ','.join('?' for _ in metrics)
    series = conn.execute(
        f'SELECT series_id FROM series_keys WHERE target_id=? AND metric IN ({binds})',
        (target_id, *metrics)).fetchall()
    for row in series:
        if _series_has_slots(conn, int(row['series_id'])):
            return True
    return False


def window_targets(conn, metric):
    cache = _txn_cache(conn)
    if cache is not None and metric in cache['targets']:
        return list(cache['targets'][metric])
    found = [
        row['target_id']
        for row in conn.execute(
            '''SELECT k.target_id AS target_id
               FROM series_keys AS k
               WHERE k.metric=?
                 AND (
                   EXISTS (
                     SELECT 1 FROM window_hot AS h
                     WHERE h.series_id=k.series_id
                       AND h.present!=0)
                   OR EXISTS (
                     SELECT 1 FROM window_cold AS c
                     WHERE ''' + _series_join('c.series_id', 'k.series_id') + '''
                       AND c.present!=0)
                 )
               ORDER BY k.target_id''',
            (metric,))
    ]
    if cache is not None:
        cache['targets'][metric] = tuple(found)
    return found


def min_child_start(conn, metric, target, width, start, before=None):
    series_id = _series_id(conn, metric, target)
    if series_id is None:
        return None
    return _min_width_start(conn, series_id, int(width), int(start), before)


def first_child_start(conn, metric, target, width):
    series_id = _series_id(conn, metric, target)
    if series_id is None:
        return None
    return _min_width_start(conn, series_id, int(width), None, None)


def metric_min_start(conn, metric, width, start=None, before=None):
    """Oldest child start of ``width`` for any target of ``metric``."""
    width = int(width)
    if width <= 0:
        return None
    start_bound = None if start is None else int(start)
    before_bound = None if before is None else int(before)
    best = None
    cursor = conn.execute(
        f'''SELECT h.series_id AS series_id, h.bucket_seconds AS bucket_seconds,
                   h.base_start AS base_start, h.stride AS stride, h.present AS present
            FROM window_hot AS h
            JOIN series_keys AS k ON k.series_id = h.series_id
            WHERE k.metric=? AND h.bucket_seconds=?''',
        (metric, width))
    try:
        for row in cursor:
            _note_page()
            for _index, begin in _page_begins(row):
                if start_bound is not None and begin < start_bound:
                    continue
                if before_bound is not None and begin >= before_bound:
                    continue
                if best is None or begin < best:
                    best = begin
    finally:
        cursor.close()
    lo = _INT_MIN if start_bound is None else _overlap_lo(start_bound, width)
    sql = f'''SELECT c.series_id AS series_id, c.bucket_seconds AS bucket_seconds,
                     c.base_start AS base_start, c.stride AS stride, c.present AS present
              FROM window_cold AS c
              JOIN series_keys AS k ON {_series_join('k.series_id', 'c.series_id')}
              WHERE k.metric=? AND c.bucket_seconds=? AND c.base_start>=?'''
    args = [metric, width, lo]
    if before_bound is not None:
        sql += ' AND c.base_start<?'
        args.append(before_bound)
    sql += ' ORDER BY c.base_start, c.series_id'
    cursor = conn.execute(sql, args)
    try:
        for row in cursor:
            base = int(row['base_start'])
            # Later pages start at or after ``best``, so they cannot hold an
            # older child. Pages that share this base still need a look: a hole
            # on one series does not hide an earlier slot on another.
            if best is not None and base >= best:
                break
            _note_page()
            for _index, begin in _page_begins(row):
                if start_bound is not None and begin < start_bound:
                    continue
                if before_bound is not None and begin >= before_bound:
                    continue
                if best is None or begin < best:
                    best = begin
    finally:
        cursor.close()
    return best


def metric_child_groups(conn, metric, width, start, end):
    """Aggregate child slots of one metric in ``[start, end)`` by target.

    Targets come back in ``target_id`` order, matching the per-target walk
    that inserts parents and assigns packed ordinals.
    """
    start = int(start)
    end = int(end)
    width = int(width)
    if end <= start or width <= 0:
        return []
    grouped = {}
    lo = _overlap_lo(start, width)
    hot = conn.execute(
        f'''SELECT k.target_id AS target_id, h.series_id AS series_id,
                   h.bucket_seconds AS bucket_seconds, h.base_start AS base_start,
                   h.stride AS stride, h.present AS present,
                   {', '.join(f'h.min{index}, h.max{index}, h.sum{index}, h.cnt{index}' for index in range(HOT_SLOTS))}
            FROM window_hot AS h
            JOIN series_keys AS k ON k.series_id = h.series_id
            WHERE k.metric=? AND h.bucket_seconds=?''',
        (metric, width))
    cold = conn.execute(
        f'''SELECT k.target_id AS target_id, c.series_id AS series_id,
                   c.bucket_seconds AS bucket_seconds, c.base_start AS base_start,
                   c.stride AS stride, c.present AS present,
                   {', '.join(f'c.min{index}, c.max{index}, c.sum{index}, c.cnt{index}' for index in range(HOT_SLOTS))}
            FROM window_cold AS c
            JOIN series_keys AS k ON {_series_join('k.series_id', 'c.series_id')}
            WHERE k.metric=? AND c.bucket_seconds=? AND c.base_start>=? AND c.base_start<?
            ORDER BY c.base_start, k.target_id''',
        (metric, width, lo, end))
    try:
        for cursor in (hot, cold):
            for row in cursor:
                _note_page()
                target = row['target_id']
                mapped = _as_dict(row)
                if not _page_may_overlap(mapped, start, end):
                    continue
                for begin, entry in _page_values(mapped):
                    if start <= begin < end:
                        grouped.setdefault(target, []).append(entry)
    finally:
        hot.close()
        cold.close()
    groups = []
    for target in sorted(grouped):
        parts = grouped[target]
        groups.append({
            'target_id': target,
            'value_min': min(item[0] for item in parts),
            'value_max': max(item[1] for item in parts),
            'value_sum': sum(item[2] for item in parts),
            'sample_count': sum(item[3] for item in parts),
        })
    return groups


def child_span(conn, metric, target, width, start, end):
    series_id = _series_id(conn, metric, target)
    if series_id is None:
        return None
    start = int(start)
    end = int(end)
    width = int(width)
    parts = []
    for row in _width_pages_between(conn, series_id, width, start, end, values=True):
        for begin, entry in _page_values(row):
            if start <= begin < end:
                parts.append(entry)
    if not parts:
        return None
    return {
        'value_min': min(item[0] for item in parts),
        'value_max': max(item[1] for item in parts),
        'value_sum': sum(item[2] for item in parts),
        'sample_count': sum(item[3] for item in parts),
    }


def expired_rows(conn, metric, target, cutoff):
    found = []
    head = expired_head(conn, metric, target, cutoff)
    while head is not None:
        start, width, ordinal = head
        found.append((start, ordinal, width))
        head = expired_after(conn, metric, target, start, ordinal, cutoff)
    return found


def expired_head(conn, metric, target, cutoff):
    """Oldest window with ``bucket_start < cutoff`` as ``(start, width, ordinal)``."""
    series_id = _series_id(conn, metric, target)
    if series_id is None:
        return None
    cutoff = int(cutoff)
    best = None
    for width in _series_widths(conn, series_id):
        found = _min_width_start(conn, series_id, width, None, cutoff)
        if found is None:
            continue
        if best is None or found < best:
            best = found
    if best is None:
        return None
    return _expired_choice(conn, series_id, best, None)


def expired_after(conn, metric, target, start, ordinal, cutoff):
    """Next expired window after ``(start, ordinal)`` in insertion order."""
    series_id = _series_id(conn, metric, target)
    if series_id is None:
        return None
    start = int(start)
    ordinal = int(ordinal)
    cutoff = int(cutoff)
    same = _expired_choice(conn, series_id, start, ordinal)
    if same is not None:
        return same
    nxt = None
    for width in _series_widths(conn, series_id):
        found = _min_width_start(conn, series_id, width, start + 1, cutoff)
        if found is None:
            continue
        if nxt is None or found < nxt:
            nxt = found
    if nxt is None:
        return None
    return _expired_choice(conn, series_id, nxt, None)


def delete_window(conn, metric, target_id, bucket_start, bucket_seconds):
    return delete_window_range(
        conn, metric, target_id, int(bucket_seconds),
        int(bucket_start), int(bucket_start) + 1) == 1


def delete_window_range(conn, metric, target_id, bucket_seconds, start, end):
    start = int(start)
    end = int(end)
    bucket_seconds = int(bucket_seconds)
    if end <= start or bucket_seconds <= 0:
        return 0
    series_id = _series_id(conn, metric, target_id)
    if series_id is None:
        return 0
    removed = 0
    for table, row in _width_table_pages_between(
            conn, series_id, bucket_seconds, start, end):
        present = int(row['present'])
        changed = False
        for index, begin in _page_begins(row):
            if start <= begin < end:
                present &= ~(1 << index)
                changed = True
                removed += 1
        if changed:
            _write_present(conn, table, row, present)
    if removed:
        _closed_note_delete(conn, metric, target_id)
    return removed


def min_width_start(conn, metric, width):
    best = None
    for target in window_targets(conn, metric):
        found = first_child_start(conn, metric, target, width)
        if found is None:
            continue
        if best is None or found < best:
            best = found
    return best


def _sql_pack(conn, args):
    try:
        append_window(conn, *args)
    except CompactError as exc:
        forget_ord(conn)
        raise sqlite3.IntegrityError(str(exc)) from exc
    except Exception:
        forget_ord(conn)
        raise
    return 1


def _sql_delete(conn, args):
    metric, target_id, bucket_start, bucket_seconds = args
    try:
        delete_window(conn, metric, target_id, bucket_start, bucket_seconds)
    except Exception:
        forget_cache(conn)
        forget_bounds(conn)
        raise
    return 1


def _packed_slots_sql():
    parts = []
    for table in ('window_hot', 'window_cold'):
        for slot in range(HOT_SLOTS):
            parts.append(
                'SELECT k.metric AS metric, k.target_id AS target_id, '
                f'p.base_start + {slot} * p.stride AS bucket_start, '
                'p.bucket_seconds AS bucket_seconds, '
                f'p.min{slot} AS value_min, p.max{slot} AS value_max, '
                f'p.sum{slot} AS value_sum, p.cnt{slot} AS sample_count, '
                f'p.ord{slot} AS ord '
                f'FROM series_keys AS k JOIN {table} AS p ON {_page_series_join(table)} '
                f'WHERE (p.present & {1 << slot}) != 0'
            )
    return ' UNION ALL '.join(parts)


def _assert_packed_integrity(conn):
    """Refuse packed pages that cannot rebuild a classic windows table."""
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'series_keys', 'window_hot', 'window_cold'} <= tables:
        raise CompactError('packed metrics pages are missing')
    slots = _packed_slots_sql()
    for table in ('window_hot', 'window_cold'):
        join = (
            'k.series_id = p.series_id' if table == 'window_hot'
            else _series_join('k.series_id', 'p.series_id'))
        if conn.execute(
                f'''SELECT 1 FROM {table} AS p
                    LEFT JOIN series_keys AS k ON {join}
                    WHERE k.series_id IS NULL LIMIT 1''').fetchone() is not None:
            raise CompactError('packed page has no series')
        if conn.execute(
                f'''SELECT 1 FROM {table}
                    WHERE typeof(present) != 'integer' OR present < 1 OR present > 255
                       OR typeof(bucket_seconds) != 'integer' OR bucket_seconds <= 0
                       OR typeof(stride) != 'integer' OR stride != bucket_seconds
                       OR typeof(base_start) != 'integer'
                    LIMIT 1''').fetchone() is not None:
            raise CompactError('packed page metadata is corrupt')
        if table == 'window_hot':
            if conn.execute(
                    '''SELECT 1 FROM window_hot
                       GROUP BY series_id, bucket_seconds
                       HAVING COUNT(*) > 1 LIMIT 1''').fetchone() is not None:
                raise CompactError('packed windows contain a duplicate')
            aligned = (
                f'''SELECT 1 FROM {table}
                    WHERE base_start % bucket_seconds != 0
                       OR base_start % ({HOT_SLOTS} * bucket_seconds) != 0
                    LIMIT 1''')
        else:
            aligned = (
                f'''SELECT 1 FROM {table}
                    WHERE NOT (
                        (base_start % bucket_seconds = 0
                         AND base_start % ({HOT_SLOTS} * bucket_seconds) = 0)
                        OR (base_start % bucket_seconds != 0 AND present = 1)
                    )
                    LIMIT 1''')
        if conn.execute(aligned).fetchone() is not None:
            raise CompactError('packed page grid is corrupt')
        for slot in range(HOT_SLOTS):
            if conn.execute(
                    f'''SELECT 1 FROM {table}
                        WHERE (present & {1 << slot}) != 0 AND (
                            min{slot} IS NULL OR max{slot} IS NULL OR sum{slot} IS NULL
                            OR cnt{slot} IS NULL OR ord{slot} IS NULL
                            OR typeof(min{slot}) NOT IN ('integer', 'real')
                            OR typeof(max{slot}) NOT IN ('integer', 'real')
                            OR typeof(sum{slot}) NOT IN ('integer', 'real')
                            OR typeof(cnt{slot}) != 'integer' OR cnt{slot} <= 0
                            OR typeof(ord{slot}) != 'integer' OR ord{slot} < 1
                            OR min{slot} > {_FLOAT_MAX} OR min{slot} < -{_FLOAT_MAX}
                            OR max{slot} > {_FLOAT_MAX} OR max{slot} < -{_FLOAT_MAX}
                            OR sum{slot} > {_FLOAT_MAX} OR sum{slot} < -{_FLOAT_MAX}
                        )
                        LIMIT 1''').fetchone() is not None:
                raise CompactError('packed window slot is corrupt')
    if conn.execute(
            f'''SELECT 1 FROM ({slots}) AS packed
                GROUP BY metric, target_id, bucket_start, bucket_seconds
                HAVING COUNT(*) > 1 LIMIT 1''').fetchone() is not None:
        raise CompactError('packed windows contain a duplicate')
    if conn.execute(
            f'''SELECT 1 FROM ({slots}) AS packed
                GROUP BY ord HAVING COUNT(*) > 1 LIMIT 1''').fetchone() is not None:
        raise CompactError('packed window ordinal is corrupt')
    packed = int(conn.execute(f'SELECT COUNT(*) FROM ({slots}) AS packed').fetchone()[0])
    if packed != _packed_count(conn):
        raise CompactError('packed window count is corrupt')


def _packed_count(conn):
    total = 0
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'window_hot' not in tables:
        return 0
    for table in ('window_hot', 'window_cold'):
        _note_scan()
        for row in conn.execute(f'SELECT present FROM {table}'):
            total += int(row['present']).bit_count()
    return total


def _iter_slots(conn):
    names = {
        int(row['series_id']): (row['metric'], row['target_id'])
        for row in conn.execute('SELECT series_id, metric, target_id FROM series_keys')}
    for table in ('window_hot', 'window_cold'):
        _note_scan()
        for row in conn.execute(f'SELECT * FROM {table}'):
            _note_page()
            metric, target = names[int(row['series_id'])]
            width = _stored_width(row['bucket_seconds'])
            for begin, entry in _page_slots(row):
                yield {
                    'metric': metric,
                    'target_id': target,
                    'bucket_start': begin,
                    'bucket_seconds': width,
                    'value_min': entry[0],
                    'value_max': entry[1],
                    'value_sum': entry[2],
                    'sample_count': entry[3],
                    'ord': entry[4],
                }


def _locate(conn, metric, target_id, bucket_start, bucket_seconds):
    series_id = _series_id(conn, metric, target_id)
    if series_id is None:
        return None
    return _locate_series(conn, series_id, bucket_start, bucket_seconds)


def _locate_series(conn, series_id, bucket_start, bucket_seconds):
    found = _locate_slot(conn, series_id, bucket_start, bucket_seconds, full=True)
    if found is None:
        return None
    row, index = found
    return _slot_entry(row, index, ordinal=True)


def _slot_taken(conn, series_id, bucket_start, bucket_seconds):
    return _locate_slot(conn, series_id, bucket_start, bucket_seconds) is not None


def _locate_slot(conn, series_id, bucket_start, bucket_seconds, full=False):
    bucket_start = int(bucket_start)
    bucket_seconds = int(bucket_seconds)
    if bucket_seconds <= 0:
        return None
    hot_get = _hot_row if full else _hot_meta
    cold_get = _cold_row if full else _cold_meta
    if bucket_start % bucket_seconds != 0:
        row = cold_get(conn, bucket_start, bucket_seconds, series_id)
        if row is None or (int(row['present']) & 1) == 0:
            return None
        return row, 0
    base, index = _grid(bucket_start, bucket_seconds)
    hot = hot_get(conn, series_id, bucket_seconds)
    if hot is not None and int(hot['base_start']) == base:
        if int(hot['present']) & (1 << index):
            return hot, index
        return None
    cold = cold_get(conn, base, bucket_seconds, series_id)
    if cold is None or (int(cold['present']) & (1 << index)) == 0:
        return None
    return cold, index


def _series_has_slots(conn, series_id):
    cache = _txn_cache(conn)
    series_id = int(series_id)
    if cache is not None and series_id in cache['has_slots']:
        return cache['has_slots'][series_id]
    found = conn.execute(
        'SELECT 1 FROM window_hot WHERE series_id=? AND present!=0 LIMIT 1',
        (series_id,)).fetchone()
    if found is None:
        found = conn.execute(
            f'SELECT 1 FROM window_cold WHERE {_series_match()} AND present!=0 LIMIT 1',
            _series_args(series_id)).fetchone()
    present = found is not None
    if cache is not None:
        cache['has_slots'][series_id] = present
    return present


def _stored_width(value):
    """Return a stored width. INTEGER affinity can keep REAL or BLOB; do not coerce."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CompactError('packed page metadata is corrupt')
    return value


def _next_cold_width(conn, series_id, after=None):
    """Next stored cold width of one series. SQLite can seek the blocked index."""
    if after is None:
        row = conn.execute(
            f'''SELECT bucket_seconds FROM window_cold
                WHERE {_series_match()}
                ORDER BY bucket_seconds LIMIT 1''',
            _series_args(series_id)).fetchone()
    else:
        after = _stored_width(after)
        row = conn.execute(
            f'''SELECT bucket_seconds FROM window_cold
                WHERE {_series_match()} AND bucket_seconds>?
                ORDER BY bucket_seconds LIMIT 1''',
            _series_args(series_id, after)).fetchone()
    if row is None:
        return None
    width = _stored_width(row[0])
    if after is not None and width <= after:
        raise CompactError('packed page metadata is corrupt')
    return width


def _series_widths(conn, series_id):
    cache = _txn_cache(conn)
    series_id = int(series_id)
    if cache is not None and series_id in cache['widths']:
        return list(cache['widths'][series_id])
    widths = {
        _stored_width(row[0])
        for row in conn.execute(
            'SELECT bucket_seconds FROM window_hot WHERE series_id=?',
            (series_id,))}
    # A series has few widths and many cold pages. DISTINCT would walk every
    # matching index leaf; each LIMIT 1 lookup stops at the next width.
    width = _next_cold_width(conn, series_id)
    steps = 0
    while width is not None:
        widths.add(width)
        nxt = _next_cold_width(conn, series_id, width)
        if nxt is not None and nxt <= width:
            raise CompactError('packed page metadata is corrupt')
        width = nxt
        steps += 1
        if steps > 1024:
            raise CompactError('packed page metadata is corrupt')
    ordered = tuple(sorted(widths))
    if cache is not None:
        cache['widths'][series_id] = ordered
    return list(ordered)


def _overlap_lo(start, width):
    width = int(width)
    start = int(start)
    if width <= 0:
        return start
    lo = start - (HOT_SLOTS - 1) * width
    return lo if lo > _INT_MIN else _INT_MIN


def _page_slots(row):
    return [item for _index, item in _page_slots_with_index(row)]


def _page_values(row):
    return [item for _index, item in _page_values_with_index(row)]


def _page_begins(row):
    present = int(row['present'])
    base = int(row['base_start'])
    stride = int(row['stride'])
    found = []
    for index in range(HOT_SLOTS):
        if present & (1 << index) == 0:
            continue
        found.append((index, base + index * stride))
    return found


def _slot_entry(row, index, *, ordinal=False):
    _OPS['slot_decode'] += 1
    entry = (
        float(row[f'min{index}']), float(row[f'max{index}']),
        float(row[f'sum{index}']), int(row[f'cnt{index}']),
    )
    if not ordinal:
        return entry
    return entry + (int(row[f'ord{index}'] or 0),)


def _page_values_with_index(row):
    found = []
    for index, begin in _page_begins(row):
        found.append((index, (begin, _slot_entry(row, index))))
    return found


def _page_slots_with_index(row):
    found = []
    for index, begin in _page_begins(row):
        found.append((index, (begin, _slot_entry(row, index, ordinal=True))))
    return found


def _width_pages_between(conn, series_id, width, start, end, values=False):
    return [row for _table, row in _width_table_pages_between(
        conn, series_id, width, start, end, values=values)]


def _width_table_pages_between(conn, series_id, width, start, end, values=False):
    start = int(start)
    end = int(end)
    width = int(width)
    series_id = int(series_id)
    lo = _overlap_lo(start, width)
    cache = _txn_cache(conn)
    range_key = (series_id, width, lo, end)
    if cache is not None and range_key in cache['ranges']:
        cached_rows, kind = cache['ranges'][range_key]
        if not values or kind != 'meta':
            return [(table, row) for table, row in cached_rows]
    found = []
    hot = _hot_row(conn, series_id, width) if values else _hot_meta(conn, series_id, width)
    if hot is not None and _page_may_overlap(hot, start, end):
        found.append(('window_hot', hot))
    columns = _PAGE_VALUES if values else _PAGE_META
    cursor = conn.execute(
        f'''SELECT {columns} FROM window_cold
           WHERE {_series_match()} AND bucket_seconds=? AND base_start>=? AND base_start<?
           ORDER BY base_start''',
        _series_args(series_id, width, lo, end))
    try:
        for row in cursor:
            _note_page()
            mapped = _as_dict(row)
            if cache is not None and not values:
                cache['cold'][(int(mapped['base_start']), width, series_id)] = mapped
            if _page_may_overlap(mapped, start, end):
                found.append(('window_cold', mapped))
    finally:
        cursor.close()
    if cache is not None:
        cache['ranges'][range_key] = (tuple(found), 'values' if values else 'meta')
    return found


def _page_may_overlap(row, start, end):
    base = int(row['base_start'])
    stride = int(row['stride'])
    last = base + (HOT_SLOTS - 1) * stride
    return last >= int(start) and base < int(end)


def _page_start_limit(row):
    """Latest start a page could hold, including a hole after the last slot."""
    return int(row['base_start']) + (HOT_SLOTS - 1) * int(row['stride'])


def _min_width_start(conn, series_id, width, start, before):
    width = int(width)
    if width <= 0:
        return None
    before_bound = None if before is None else int(before)
    start_bound = None if start is None else int(start)
    best = None
    hot = _hot_meta(conn, series_id, width)
    if hot is not None:
        for _index, begin in _page_begins(hot):
            if start_bound is not None and begin < start_bound:
                continue
            if before_bound is not None and begin >= before_bound:
                continue
            if best is None or begin < best:
                best = begin
    lo = _INT_MIN if start_bound is None else _overlap_lo(start_bound, width)
    sql = f'''SELECT {_PAGE_META} FROM window_cold
             WHERE {_series_match()} AND bucket_seconds=? AND base_start>=?'''
    args = [series_id, series_id, width, lo]
    if before_bound is not None:
        sql += ' AND base_start<?'
        args.append(before_bound)
    sql += ' ORDER BY base_start'
    cursor = conn.execute(sql, args)
    try:
        for row in cursor:
            # Unaligned singles sit on their own base_start, so a later page in
            # base order can still hold an earlier start than a holey grid page.
            # Starts on a page are >= base_start: once that base cannot beat
            # ``best``, later pages cannot either.
            if best is not None and int(row['base_start']) >= best:
                break
            _note_page()
            page_best = None
            for _index, begin in _page_begins(row):
                if start_bound is not None and begin < start_bound:
                    continue
                if before_bound is not None and begin >= before_bound:
                    continue
                if page_best is None or begin < page_best:
                    page_best = begin
            if page_best is None:
                continue
            if best is None or page_best < best:
                best = page_best
    finally:
        cursor.close()
    return best


def _latest_width_before(conn, series_id, width, slot):
    best = None
    hot = _hot_row(conn, series_id, width)
    if hot is not None:
        for begin, entry in _page_values(hot):
            if begin < slot and (best is None or begin > best[0]):
                best = (begin, entry)
    cursor = conn.execute(
        f'''SELECT {_PAGE_VALUES} FROM window_cold
           WHERE {_series_match()} AND bucket_seconds=? AND base_start<?
           ORDER BY base_start DESC''',
        _series_args(series_id, width, slot))
    try:
        for row in cursor:
            # A lower base_start can still hold a later start than an unaligned
            # page that sorts first in reverse base order.
            if best is not None and _page_start_limit(row) <= best[0]:
                break
            _note_page()
            page_best = None
            for begin, entry in _page_values(row):
                if begin < slot and (page_best is None or begin > page_best[0]):
                    page_best = (begin, entry)
            if page_best is None:
                continue
            if best is None or page_best[0] > best[0]:
                best = page_best
    finally:
        cursor.close()
    return best


def _width_has_begin(conn, series_id, width, begin_lo, begin_hi, slot, parent_width):
    for row in _width_pages_between(conn, series_id, width, begin_lo, begin_hi):
        for _index, begin in _page_begins(row):
            if begin_lo <= begin < begin_hi and begin + parent_width > slot:
                return True
    return False


def _expired_choice(conn, series_id, start, after_ordinal):
    chosen = None
    for width in _series_widths(conn, series_id):
        entry = _locate_series(conn, series_id, start, width)
        if entry is None:
            continue
        ordinal = int(entry[4])
        if after_ordinal is not None and ordinal <= int(after_ordinal):
            continue
        if chosen is None or ordinal < chosen[2]:
            chosen = (int(start), int(width), ordinal)
    return chosen


def _put_page(conn, table, row, index, entry):
    present = int(row['present'])
    if present & (1 << index):
        raise sqlite3.IntegrityError('window already exists')
    present |= 1 << index
    assignments = ', '.join(
        [f'min{index}=?', f'max{index}=?', f'sum{index}=?', f'cnt{index}=?', f'ord{index}=?', 'present=?'])
    values = [entry[0], entry[1], entry[2], entry[3], entry[4], present]
    series_id = int(row['series_id'])
    if table == 'window_hot':
        _update_hot(conn, row, assignments, values)
        _invalidate_series(conn, series_id)
        return
    conn.execute(
        f'''UPDATE window_cold SET {assignments}
            WHERE base_start=? AND bucket_seconds=? AND {_series_match()}''',
        (*values, int(row['base_start']), int(row['bucket_seconds']), series_id, series_id))
    _invalidate_series(conn, series_id)


def _put_cold_grid(conn, series_id, bucket_seconds, base, index, entry):
    row = _cold_row(conn, base, bucket_seconds, series_id)
    if row is None:
        _insert_page(conn, 'window_cold', series_id, bucket_seconds, base, bucket_seconds, index, entry)
        return
    _put_page(conn, 'window_cold', row, index, entry)


def _insert_hot(conn, series_id, bucket_seconds, base, stride, index, entry):
    if _hot_row(conn, series_id, bucket_seconds) is not None:
        raise sqlite3.IntegrityError('window already exists')
    _insert_page(conn, 'window_hot', series_id, bucket_seconds, base, stride, index, entry)


def _insert_cold_single(conn, series_id, bucket_seconds, base, entry):
    _insert_page(conn, 'window_cold', series_id, bucket_seconds, base, bucket_seconds, 0, entry)


def _insert_page(conn, table, series_id, bucket_seconds, base, stride, index, entry):
    columns = ['series_id', 'bucket_seconds', 'base_start', 'stride', 'present']
    values = [series_id, bucket_seconds, base, stride, 1 << index]
    for slot in range(HOT_SLOTS):
        columns.extend((f'min{slot}', f'max{slot}', f'sum{slot}', f'cnt{slot}', f'ord{slot}'))
        if slot == index:
            values.extend(entry)
        else:
            values.extend((None, None, None, None, None))
    marks = ','.join('?' for _ in values)
    conn.execute(
        f'INSERT INTO {table}({", ".join(columns)}) VALUES({marks})', values)
    _invalidate_series(conn, series_id)


def _write_present(conn, table, row, present):
    series_id = int(row['series_id'])
    if present == 0:
        if table == 'window_hot':
            _delete_hot(conn, row)
        else:
            conn.execute(
                f'''DELETE FROM window_cold
                   WHERE base_start=? AND bucket_seconds=? AND {_series_match()}''',
                (int(row['base_start']), int(row['bucket_seconds']), series_id, series_id))
        _invalidate_series(conn, series_id)
        return
    if table == 'window_hot':
        _update_hot(conn, row, 'present=?', (present,))
        _invalidate_series(conn, series_id)
        return
    conn.execute(
        f'''UPDATE window_cold SET present=?
           WHERE base_start=? AND bucket_seconds=? AND {_series_match()}''',
        (present, int(row['base_start']), int(row['bucket_seconds']), series_id, series_id))
    _invalidate_series(conn, series_id)


def _seal(conn, series_id, bucket_seconds):
    hot = _hot_row(conn, series_id, bucket_seconds)
    if hot is None:
        return
    base = int(hot['base_start'])
    stride = int(hot['stride'])
    present = int(hot['present'])
    if present:
        cold = _cold_row(conn, base, bucket_seconds, series_id)
        if cold is None:
            columns = ['series_id', 'bucket_seconds', 'base_start', 'stride', 'present']
            values = [series_id, bucket_seconds, base, stride, present]
            for slot in range(HOT_SLOTS):
                columns.extend((f'min{slot}', f'max{slot}', f'sum{slot}', f'cnt{slot}', f'ord{slot}'))
                values.extend((
                    hot[f'min{slot}'], hot[f'max{slot}'], hot[f'sum{slot}'],
                    hot[f'cnt{slot}'], hot[f'ord{slot}']))
            marks = ','.join('?' for _ in values)
            conn.execute(
                f'INSERT INTO window_cold({", ".join(columns)}) VALUES({marks})', values)
            _invalidate_series(conn, series_id)
        else:
            merged = int(cold['present'])
            current = cold
            for index, (_begin, entry) in _page_slots_with_index(hot):
                if merged & (1 << index):
                    raise sqlite3.IntegrityError('window already exists')
                _put_page(conn, 'window_cold', current, index, entry)
                merged |= 1 << index
                current = dict(current)
                current['present'] = merged
                current[f'min{index}'] = entry[0]
                current[f'max{index}'] = entry[1]
                current[f'sum{index}'] = entry[2]
                current[f'cnt{index}'] = entry[3]
                current[f'ord{index}'] = entry[4]
    _delete_hot(conn, hot)
    _invalidate_series(conn, series_id)


def _grid(bucket_start, stride):
    index = (bucket_start // stride) % HOT_SLOTS
    base = bucket_start - index * stride
    return base, index


def _hot_rowid(row):
    if row is None:
        return None
    value = row['rowid'] if isinstance(row, dict) or isinstance(row, sqlite3.Row) else None
    if value is None:
        return None
    return int(value)


def _update_hot(conn, row, assignments, values):
    rowid = _hot_rowid(row)
    if rowid is not None:
        conn.execute(f'UPDATE window_hot SET {assignments} WHERE rowid=?', (*values, rowid))
        return
    conn.execute(
        f'UPDATE window_hot SET {assignments} WHERE series_id=? AND bucket_seconds=?',
        (*values, int(row['series_id']), int(row['bucket_seconds'])))


def _delete_hot(conn, row):
    rowid = _hot_rowid(row)
    if rowid is not None:
        conn.execute('DELETE FROM window_hot WHERE rowid=?', (rowid,))
        return
    conn.execute(
        'DELETE FROM window_hot WHERE series_id=? AND bucket_seconds=?',
        (int(row['series_id']), int(row['bucket_seconds'])))


def _ensure_series(conn, metric, target_id):
    found = _series_id(conn, metric, target_id)
    if found is not None:
        return found
    conn.execute(
        'INSERT INTO series_keys(metric, target_id) VALUES(?, ?)', (metric, target_id))
    series_id = int(conn.execute('SELECT last_insert_rowid()').fetchone()[0])
    cache = _txn_cache(conn)
    if cache is not None:
        cache['series'][(metric, target_id)] = series_id
        cache['series_rev'][series_id] = (metric, target_id)
        cache['has_slots'][series_id] = False
        cache['widths'][series_id] = ()
        cache['targets'].pop(metric, None)
    return series_id


def _series_id(conn, metric, target_id):
    cache = _txn_cache(conn)
    key = (metric, target_id)
    if cache is not None and key in cache['series']:
        return cache['series'][key]
    row = conn.execute(
        'SELECT series_id FROM series_keys WHERE metric=? AND target_id=?',
        (metric, target_id)).fetchone()
    series_id = None if row is None else int(row['series_id'])
    if cache is not None:
        cache['series'][key] = series_id
        if series_id is not None:
            cache['series_rev'][series_id] = key
    return series_id


def _hot_meta(conn, series_id, bucket_seconds):
    return _cached_hot(conn, series_id, bucket_seconds, full=False)


def _hot_row(conn, series_id, bucket_seconds):
    return _cached_hot(conn, series_id, bucket_seconds, full=True)


def _cached_hot(conn, series_id, bucket_seconds, full):
    series_id = int(series_id)
    bucket_seconds = int(bucket_seconds)
    cache = _txn_cache(conn)
    key = (series_id, bucket_seconds)
    if cache is not None and key in cache['hot']:
        cached = cache['hot'][key]
        if cached is None or not full or 'ord0' in cached:
            return cached
    columns = '*' if full else _PAGE_META
    row = conn.execute(
        f'SELECT rowid AS rowid, {columns} FROM window_hot WHERE series_id=? AND bucket_seconds=?',
        (series_id, bucket_seconds)).fetchone()
    mapped = None
    if row is not None:
        _note_page()
        mapped = _as_dict(row)
    if cache is not None:
        previous = cache['hot'].get(key)
        if previous is not None and mapped is not None and not full and 'ord0' in previous:
            return previous
        cache['hot'][key] = mapped
    return mapped


def _cold_meta(conn, base, bucket_seconds, series_id):
    return _cached_cold(conn, base, bucket_seconds, series_id, full=False)


def _cold_row(conn, base, bucket_seconds, series_id):
    return _cached_cold(conn, base, bucket_seconds, series_id, full=True)


def _cached_cold(conn, base, bucket_seconds, series_id, full):
    series_id = int(series_id)
    bucket_seconds = int(bucket_seconds)
    base = int(base)
    cache = _txn_cache(conn)
    key = (base, bucket_seconds, series_id)
    if cache is not None and key in cache['cold']:
        cached = cache['cold'][key]
        if cached is None or not full or 'ord0' in cached:
            return cached
    columns = '*' if full else _PAGE_META
    row = conn.execute(
        f'''SELECT {columns} FROM window_cold
           WHERE base_start=? AND bucket_seconds=? AND {_series_match()}''',
        (base, bucket_seconds, series_id, series_id)).fetchone()
    mapped = None
    if row is not None:
        _note_page()
        mapped = _as_dict(row)
    if cache is not None:
        previous = cache['cold'].get(key)
        if previous is not None and mapped is not None and not full and 'ord0' in previous:
            return previous
        cache['cold'][key] = mapped
    return mapped


def forget_ord(conn):
    """Drop the cached insertion counter for this connection."""
    if conn is not None:
        _ORD.pop(id(conn), None)
        forget_cache(conn)
        forget_bounds(conn)


def forget_cache(conn):
    """Drop transaction-scoped packed-page lookups for this connection."""
    if conn is not None:
        _CACHE.pop(id(conn), None)


def forget_bounds(conn):
    """Drop closed-range parent-end bounds for this connection."""
    if conn is not None:
        _CLOSED.pop(id(conn), None)


def _closed_map(conn):
    key = id(conn)
    cache = _CLOSED.get(key)
    if cache is None:
        cache = {}
        _CLOSED[key] = cache
    return cache


def _closed_end_bound(conn, metric, target_id, interval):
    cache = _closed_map(conn)
    key = (metric, target_id)
    entry = cache.get(key)
    if entry is None or not entry.get('ready'):
        entry = _rebuild_closed_entry(conn, metric, target_id)
        cache[key] = entry
    best = None
    interval = int(interval)
    for width in list(entry['ends']):
        if width <= interval:
            continue
        end = _closed_width_end(conn, entry, width)
        if end is None:
            continue
        if best is None or end > best:
            best = end
    return best


_CLOSED_UNSET = object()


def _rebuild_closed_entry(conn, metric, target_id):
    series_id = _series_id(conn, metric, target_id)
    ends = {}
    if series_id is not None:
        for width in _series_widths(conn, series_id):
            ends[int(width)] = _CLOSED_UNSET
    return {'series_id': series_id, 'ends': ends, 'ready': True}


def _closed_width_end(conn, entry, width):
    width = int(width)
    current = entry['ends'].get(width, _CLOSED_UNSET)
    if current is not _CLOSED_UNSET:
        return current
    series_id = entry.get('series_id')
    if series_id is None:
        entry['ends'][width] = None
        return None
    start = _max_width_start(conn, series_id, width)
    end = None if start is None else int(start) + width
    entry['ends'][width] = end
    return end


def _closed_note_insert(conn, metric, target_id, start, width):
    cache = _CLOSED.get(id(conn))
    if cache is None:
        return
    entry = cache.get((metric, target_id))
    if entry is None or not entry.get('ready'):
        return
    width = int(width)
    end = int(start) + width
    if width not in entry['ends']:
        entry['ends'][width] = end
        return
    previous = entry['ends'][width]
    # An unread width stays unread: this insert may be older than a parent
    # already stored, so the next check must rebuild the true maximum end.
    if previous is _CLOSED_UNSET:
        return
    if previous is None or end > previous:
        entry['ends'][width] = end


def _closed_note_delete(conn, metric, target_id):
    cache = _CLOSED.get(id(conn))
    if cache is not None:
        cache.pop((metric, target_id), None)


def _max_width_start(conn, series_id, width):
    width = int(width)
    best = None
    hot = _hot_meta(conn, series_id, width)
    if hot is not None:
        for _index, begin in _page_begins(hot):
            if best is None or begin > best:
                best = begin
    cursor = conn.execute(
        f'''SELECT {_PAGE_META} FROM window_cold
           WHERE {_series_match()} AND bucket_seconds=?
           ORDER BY base_start DESC''',
        _series_args(series_id, width))
    try:
        for row in cursor:
            if best is not None and _page_start_limit(row) <= best:
                break
            _note_page()
            page_best = None
            for _index, begin in _page_begins(row):
                if page_best is None or begin > page_best:
                    page_best = begin
            if page_best is None:
                continue
            if best is None or page_best > best:
                best = page_best
    finally:
        cursor.close()
    return best


def _txn_cache(conn):
    """Return the lookup cache only while ``conn`` holds an open transaction."""
    if conn is None or not conn.in_transaction:
        if conn is not None:
            _CACHE.pop(id(conn), None)
        return None
    key = id(conn)
    cache = _CACHE.get(key)
    if cache is None:
        cache = {
            'series': {},
            'series_rev': {},
            'widths': {},
            'hot': {},
            'cold': {},
            'ranges': {},
            'targets': {},
            'has_slots': {},
        }
        _CACHE[key] = cache
    return cache


def _as_dict(row):
    if row is None or isinstance(row, dict):
        return row
    return {key: row[key] for key in row.keys()}


def _invalidate_series(conn, series_id, metric=None):
    cache = _CACHE.get(id(conn)) if conn is not None else None
    if cache is None:
        return
    series_id = int(series_id)
    cache['widths'].pop(series_id, None)
    cache['has_slots'].pop(series_id, None)
    for key in [item for item in cache['hot'] if item[0] == series_id]:
        cache['hot'].pop(key, None)
    for key in [item for item in cache['cold'] if item[2] == series_id]:
        cache['cold'].pop(key, None)
    for key in [item for item in cache['ranges'] if item[0] == series_id]:
        cache['ranges'].pop(key, None)
    if metric is None:
        metric_target = cache['series_rev'].get(series_id)
        metric = None if metric_target is None else metric_target[0]
    if metric is None:
        cache['targets'].clear()
    else:
        cache['targets'].pop(metric, None)


def _ensure_ord(conn):
    key = id(conn)
    if key not in _ORD:
        _ORD[key] = _max_ord(conn)
    return key


def _max_ord(conn):
    best = 0
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    maxima = ', '.join(f'MAX(ord{index})' for index in range(HOT_SLOTS))
    for table in ('window_hot', 'window_cold'):
        if table not in tables:
            continue
        _note_scan()
        row = conn.execute(f'SELECT {maxima} FROM {table}').fetchone()
        if row is None:
            continue
        for value in row:
            if value is not None and int(value) > best:
                best = int(value)
    return best


def _next_ord(conn):
    key = _ensure_ord(conn)
    _ORD[key] += 1
    return _ORD[key]


def _note_ord(conn, ordinal):
    key = _ensure_ord(conn)
    if int(ordinal) > _ORD[key]:
        _ORD[key] = int(ordinal)


def _real(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise sqlite3.IntegrityError('window value is not a finite number')
    number = float(value)
    if not math.isfinite(number):
        raise sqlite3.IntegrityError('window value is not a finite number')
    return number


def _count(value):
    number = _whole(value, 'window count must be positive')
    if number <= 0:
        raise sqlite3.IntegrityError('window count must be positive')
    return number


def _whole(value, message):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise sqlite3.IntegrityError(message)
    number = int(value)
    if number != value:
        raise sqlite3.IntegrityError(message)
    return number
