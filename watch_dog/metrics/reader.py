"""Read-only queries over the metrics views. The views are the public contract."""
import json
import sqlite3

from ..storage import connect_database
from .config import PRODUCT_ID, SCHEMA_VERSION
from .storage import MetricsStorageError, _kind


def read_series(path):
    return _rows(path, 'SELECT * FROM metrics_series_v1 ORDER BY metric, target_id')


def read_latest(path):
    return _rows(path, 'SELECT * FROM metrics_latest_v1 ORDER BY metric, target_id')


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


def read_history(path, metric, target_id=None, start=None, end=None, limit=1000, newest=False, after=None):
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 10000:
        raise ValueError('limit out of range')
    if start is not None and end is not None and int(start) >= int(end):
        _rows(path, 'SELECT 1 FROM metadata WHERE key=?', ('product_id',))
        return []
    sql = 'SELECT * FROM metrics_history_v1 WHERE metric=?'
    args = [metric]
    if target_id is not None:
        sql += ' AND target_id=?'
        args.append(target_id)
    if start is not None and end is not None:
        sql += ' AND ? < ?'
        args.extend((int(start), int(end)))
    if start is not None:
        sql += ' AND bucket_end>?'
        args.append(int(start))
    if end is not None:
        sql += ' AND bucket_start<?'
        args.append(int(end))
    if after is not None:
        after_start, after_width = after
        sql += ' AND (bucket_start>? OR (bucket_start=? AND bucket_seconds>?))'
        args.extend((int(after_start), int(after_start), int(after_width)))
    direction = 'DESC' if newest else 'ASC'
    sql += f' ORDER BY bucket_start {direction}, bucket_seconds {direction} LIMIT ?'
    args.append(limit)
    rows = _rows(path, sql, args)
    if newest:
        rows.reverse()
    return rows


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
