"""Read-only queries over the metrics views. The views are the public contract."""
import json
import sqlite3

from ..model import parse_stamp, utc_now
from ..storage import connect_database
from .compact import _page_series_join, _slot_case, _slot_numbers_sql
from .config import PRODUCT_ID, SCHEMA_VERSION
from .storage import LATEST_PRECISE_SELECT, MetricsStorageError, _kind

# Same future slack as the Core reader. Age comes from the observation clock.
CLOCK_SKEW_SECONDS = 300
# Two missed polls still count as current; the third period is already late.
FRESHNESS_INTERVALS = 3


def freshness_limit_seconds(interval_seconds):
    interval = interval_seconds if type(interval_seconds) is int and interval_seconds > 0 else 1
    return max(interval, FRESHNESS_INTERVALS * interval)


def _known_interval(interval_seconds):
    return type(interval_seconds) is int and interval_seconds > 0


def present_latest(row, interval_seconds, now):
    """Judge whether a stored latest row is still a current observation.

    The stored ``state`` stays the collector verdict. ``observation_state`` is
    the reader's clock check: a historical ``ok`` is not current after the
    series interval has gone stale. An unknown period is not treated as a
    one-second series and does not become ``fresh``.
    """
    item = dict(row)
    known = _known_interval(interval_seconds)
    limit = freshness_limit_seconds(interval_seconds) if known else None
    item['interval_seconds'] = interval_seconds if known else None
    item['freshness_limit_seconds'] = limit
    stamp = item.get('observed_at')
    if not stamp:
        item['age_seconds'] = None
        item['observation_state'] = 'missing'
        return item
    try:
        if now.tzinfo is None:
            raise ValueError('now must be timezone-aware')
        age = (now - parse_stamp(stamp)).total_seconds()
    except (TypeError, ValueError, OverflowError, AttributeError):
        item['age_seconds'] = None
        item['observation_state'] = 'clock_invalid'
        return item
    item['age_seconds'] = age
    if age < -CLOCK_SKEW_SECONDS:
        state = 'clock_invalid'
    elif limit is None:
        # Age is known, but freshness cannot be certified without the period.
        state = 'stale'
    elif age <= limit:
        state = 'fresh'
    else:
        state = 'stale'
    if item.get('reason') == 'excluded' and state == 'fresh':
        state = 'disabled'
    item['observation_state'] = state
    return item


def read_series(path):
    return _rows(path, 'SELECT * FROM metrics_series_v1 ORDER BY metric, target_id')


def read_latest(path):
    return _rows(path, 'SELECT * FROM metrics_latest_v1 ORDER BY metric, target_id')


def read_latest_precise(path):
    """Latest v1 fields plus optional Unix microseconds.

    ``observed_at`` is ISO UTC with six fractional digits when the stored
    microsecond stamp is an integer of the same truncated second. Otherwise
    the v1 seconds string is kept and ``observed_at_us`` is NULL.
    ``read_latest`` keeps the v1 columns. Old databases without the column
    and view are read in this same shape and are not written.
    """
    conn = _open(path)
    try:
        view = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' "
            "AND name='metrics_latest_precise_v1'").fetchone()
        if view:
            sql = ('SELECT metric, target_id, display_path, observed_at, value, unit, '
                   'reason, state, observed_at_us FROM metrics_latest_precise_v1 '
                   'ORDER BY metric, target_id')
        else:
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(latest)')}
            if 'observed_at_us' in columns:
                sql = f'SELECT * FROM ({LATEST_PRECISE_SELECT}) ORDER BY metric, target_id'
            else:
                sql = ('SELECT metric, target_id, display_path, observed_at, value, unit, '
                       'reason, state, NULL AS observed_at_us FROM metrics_latest_v1 '
                       'ORDER BY metric, target_id')
        return [dict(row) for row in conn.execute(sql)]
    finally:
        conn.close()


def read_latest_snapshot(path, now=None):
    """Latest rows with observation_state from each series clock.

    ``read_latest`` still returns the stored collector verdict. This snapshot
    adds age from ``observed_at`` and marks a silent stream stale even when
    another group in the same process is still writing. Series periods and
    latest rows are read in one deferred transaction.
    """
    now = now or utc_now()
    conn = _open(path)
    try:
        # One deferred read: interval and latest value share a WAL snapshot.
        conn.isolation_level = None
        conn.execute('BEGIN')
        series_rows = [
            dict(row) for row in conn.execute(
                'SELECT * FROM metrics_series_v1 ORDER BY metric, target_id')]
        latest_rows = _latest_detail_rows(conn)
        conn.execute('COMMIT')
    except Exception:
        try:
            conn.execute('ROLLBACK')
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    intervals = {}
    by_metric = {}
    for row in series_rows:
        interval = row.get('interval_seconds')
        target = row.get('target_id')
        if target:
            intervals[(row['metric'], target)] = interval
        by_metric.setdefault(row['metric'], interval)
    return [
        present_latest(
            row,
            intervals.get((row['metric'], row['target_id']), by_metric.get(row['metric'])),
            now)
        for row in latest_rows
    ]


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


def _latest_detail_rows(conn):
    view = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='metrics_latest_details_v1'").fetchone()
    source = 'metrics_latest_details_v1' if view else 'metrics_latest_v1'
    rows = [dict(row) for row in conn.execute(f'SELECT * FROM {source} ORDER BY metric, target_id')]
    for row in rows:
        encoded = row.get('metadata')
        row['metadata'] = json.loads(encoded) if encoded is not None else None
    return rows


def read_latest_details(path):
    """Latest values with optional metadata. Old readers and databases still work."""
    conn = _open(path)
    try:
        return _latest_detail_rows(conn)
    finally:
        conn.close()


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
