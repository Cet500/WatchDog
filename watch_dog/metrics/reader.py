"""Read-only queries over the metrics views. The views are the public contract."""
import json
import sqlite3

from ..storage import connect_database
from .compact import _page_series_join, _slot_case, _slot_numbers_sql
from .config import PRODUCT_ID, SCHEMA_VERSION
from .storage import MetricsStorageError, _kind


def read_series(path):
    return _rows(path, 'SELECT * FROM metrics_series_v1 ORDER BY metric, target_id')


def read_latest(path):
    return _rows(path, 'SELECT * FROM metrics_latest_v1 ORDER BY metric, target_id')


def read_device_links(path):
    """Device, name, connection and volume associations.

    A database written before this view existed returns an empty list. History
    windows stay under their original ``target_id``.
    """
    conn = _open(path)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='metrics_device_links_v1'").fetchone()
        if not found:
            return []
        rows = conn.execute(
            '''SELECT kind, device_key, source, system_name, connection,
                      seen_from, confirmed_at, seen_until, reliable, boundary, span_id,
                      series_target, volume_id, mount_path
               FROM metrics_device_links_v1
               ORDER BY kind, system_name, seen_from, volume_id, mount_path''')
        return [dict(row) for row in rows]
    finally:
        conn.close()


def read_smart_baselines(path):
    """Reset boundaries of cumulative SMART counters.

    A database written before this view existed returns an empty list. The stored
    counter itself stays in ``metrics_history_v1`` under its original key.
    """
    conn = _open(path)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='metrics_smart_baselines_v1'"
        ).fetchone()
        if not found:
            return []
        rows = conn.execute(
            '''SELECT metric, target_id, observed_at, observed_at_utc, value, span_id, device_key, reason
               FROM metrics_smart_baselines_v1
               ORDER BY metric, target_id, observed_at''')
        return [dict(row) for row in rows]
    finally:
        conn.close()


def read_latest_details(path):
    """Latest values with optional metadata. Old readers and databases still work."""
    conn = _open(path)
    try:
        view = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='metrics_latest_details_v1'").fetchone()
        source = 'metrics_latest_details_v1' if view else 'metrics_latest_v1'
        rows = [dict(row) for row in conn.execute(f'SELECT * FROM {source} ORDER BY metric, target_id')]
    finally:
        conn.close()
    for row in rows:
        encoded = row.get('metadata')
        row['metadata'] = json.loads(encoded) if encoded is not None else None
    return rows


# Same predicate as the SQL example in the reader contract. An empty or reversed
# range (`start >= end`) matches nothing, including a window that merely covers that point.
HISTORY_RANGE_SQL = '''
SELECT bucket_start, bucket_end, bucket_start_utc, bucket_end_utc,
       bucket_seconds, min, max, sum, count, average
FROM metrics_history_v1
WHERE metric = :metric
  AND target_id = :target_id
  AND (:start IS NULL OR :end IS NULL OR :start < :end)
  AND (:start IS NULL OR bucket_end > :start)
  AND (:end IS NULL OR bucket_start < :end)
ORDER BY bucket_start, bucket_seconds
LIMIT :limit
'''


_WINDOWS_COLUMNS = (
    'metric', 'target_id', 'bucket_start', 'bucket_seconds',
    'value_min', 'value_max', 'value_sum', 'sample_count',
)
_WINDOWS_PRIMARY_KEY = ('metric', 'target_id', 'bucket_start', 'bucket_seconds')


def read_history(path, metric, target_id=None, start=None, end=None, limit=1000, newest=False, after=None):
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 10000:
        raise ValueError('limit out of range')
    if start is not None and end is not None and int(start) >= int(end):
        _rows(path, 'SELECT 1 FROM metadata WHERE key=?', ('product_id',))
        return []
    conn = _open(path)
    try:
        # Ties on the same start and width appear only without target_id. The
        # primary key already orders one target, so that path stays on the view.
        # Classic ties follow rowid. Compact ties follow the packed insertion ordinal.
        tie_by_rowid = target_id is None and _watchdog_windows_table(conn)
        tie_by_ord = target_id is None and not tie_by_rowid and _compact_windows_view(conn)
        if tie_by_rowid:
            history = 'metrics_history_v1'
            sql = (
                'SELECT metrics_history_v1.* FROM metrics_history_v1 '
                'JOIN windows ON windows.metric=metrics_history_v1.metric '
                'AND windows.target_id=metrics_history_v1.target_id '
                'AND windows.bucket_start=metrics_history_v1.bucket_start '
                'AND windows.bucket_seconds=metrics_history_v1.bucket_seconds '
                'WHERE metrics_history_v1.metric=?'
            )
        elif tie_by_ord:
            history = 'metrics_history_v1'
            sql = (
                'SELECT metrics_history_v1.* FROM metrics_history_v1 '
                'JOIN (' + _packed_ord_sql() + ') AS packed '
                'ON packed.metric=metrics_history_v1.metric '
                'AND packed.target_id=metrics_history_v1.target_id '
                'AND packed.bucket_start=metrics_history_v1.bucket_start '
                'AND packed.bucket_seconds=metrics_history_v1.bucket_seconds '
                'WHERE metrics_history_v1.metric=?'
            )
        else:
            history = ''
            sql = 'SELECT * FROM metrics_history_v1 WHERE metric=?'
        args = [metric]
        if target_id is not None:
            sql += ' AND target_id=?'
            args.append(target_id)
        if start is not None and end is not None:
            sql += ' AND ? < ?'
            args.extend((int(start), int(end)))
        if start is not None:
            sql += f' AND {history}.bucket_end>?' if history else ' AND bucket_end>?'
            args.append(int(start))
        if end is not None:
            sql += f' AND {history}.bucket_start<?' if history else ' AND bucket_start<?'
            args.append(int(end))
        if after is not None:
            after_start, after_width = after
            if history:
                sql += (
                    ' AND (metrics_history_v1.bucket_start>? OR '
                    '(metrics_history_v1.bucket_start=? AND metrics_history_v1.bucket_seconds>?))'
                )
            else:
                sql += ' AND (bucket_start>? OR (bucket_start=? AND bucket_seconds>?))'
            args.extend((int(after_start), int(after_start), int(after_width)))
        direction = 'DESC' if newest else 'ASC'
        if tie_by_rowid:
            sql += (
                f' ORDER BY metrics_history_v1.bucket_start {direction}, '
                f'metrics_history_v1.bucket_seconds {direction}, windows.rowid {direction} LIMIT ?'
            )
        elif tie_by_ord:
            sql += (
                f' ORDER BY metrics_history_v1.bucket_start {direction}, '
                f'metrics_history_v1.bucket_seconds {direction}, packed.ord {direction} LIMIT ?'
            )
        else:
            sql += f' ORDER BY bucket_start {direction}, bucket_seconds {direction} LIMIT ?'
        args.append(limit)
        rows = [dict(row) for row in conn.execute(sql, args)]
    finally:
        conn.close()
    if newest:
        rows.reverse()
    return rows


def _packed_ord_sql():
    """One page walk per packed table: series join, then CROSS JOIN of slots."""
    slots = _slot_numbers_sql()
    ordinal = f'CAST({_slot_case("p", "ord")} AS INTEGER)'
    parts = []
    for table in ('window_hot', 'window_cold'):
        parts.append(
            'SELECT k.metric AS metric, k.target_id AS target_id, '
            'p.base_start + s.slot * p.stride AS bucket_start, '
            'p.bucket_seconds AS bucket_seconds, '
            f'{ordinal} AS ord '
            f'FROM series_keys AS k JOIN {table} AS p ON {_page_series_join(table)} '
            f'CROSS JOIN {slots} AS s '
            'WHERE (p.present & (1 << s.slot)) != 0'
        )
    return ' UNION ALL '.join(parts)


def _compact_windows_view(conn):
    """True when windows is the packed compact view."""
    found = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='windows'").fetchone()
    if found is None or found[0] != 'view':
        return False
    hot = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='window_hot'").fetchone()
    return hot is not None


def _watchdog_windows_table(conn):
    """True when windows is the WatchDog rowid table behind metrics_history_v1."""
    found = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='windows'").fetchone()
    if found is None:
        return False
    sql = found['sql'] or ''
    if 'WITHOUT ROWID' in sql.upper():
        return False
    info = list(conn.execute('PRAGMA table_info(windows)'))
    columns = tuple(row['name'] for row in info)
    if columns != _WINDOWS_COLUMNS:
        return False
    keyed = tuple(row['name'] for row in sorted(info, key=lambda row: row['pk']) if row['pk'])
    return keyed == _WINDOWS_PRIMARY_KEY


def _rows(path, sql, args=()):
    conn = _open(path)
    try:
        return [dict(row) for row in conn.execute(sql, args)]
    finally:
        conn.close()


def _open(path):
    try:
        conn = connect_database(path, readonly=True)
    except sqlite3.Error as exc:
        raise MetricsStorageError('cannot open metrics database for reading') from exc
    try:
        kind = _kind(conn)
    except sqlite3.Error as exc:
        conn.close()
        raise MetricsStorageError('cannot open metrics database for reading') from exc
    if kind != 'metrics':
        conn.close()
        raise MetricsStorageError('not a metrics database')
    meta = dict(conn.execute('SELECT key, value FROM metadata'))
    if meta.get('product_id') != PRODUCT_ID or meta.get('schema_version') != SCHEMA_VERSION:
        conn.close()
        raise MetricsStorageError('unsupported metrics schema')
    return conn
