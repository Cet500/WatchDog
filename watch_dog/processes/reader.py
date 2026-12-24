"""Read-only queries over the process views. The views are the public contract."""
import sqlite3

from ..storage import connect_database
from .config import PRODUCT_ID, SCHEMA_VERSION
from .storage import ProcessesStorageError, _KIND_MESSAGES, _kind


def read_latest(path, limit=1000):
    _limit(limit)
    return _rows(
        path,
        'SELECT * FROM processes_latest_v1 ORDER BY subject_kind, subject_id LIMIT ?',
        (limit,))


def read_events(path, *, subject_kind=None, subject_id=None, start=None, end=None, limit=1000):
    return _history(
        path, 'processes_events_v1', 'observed_unix',
        subject_kind=subject_kind, subject_id=subject_id, start=start, end=end, limit=limit,
        order='observed_unix, event_id', start_inclusive=True)


def read_samples(path, *, subject_kind=None, subject_id=None, start=None, end=None, limit=1000):
    return _history(
        path, 'processes_samples_v1', 'slot_start',
        subject_kind=subject_kind, subject_id=subject_id, start=start, end=end, limit=limit,
        order='subject_kind, subject_id, slot_start', end_column='slot_end')


def read_census(path, *, start=None, end=None, limit=1000):
    return _history(
        path, 'processes_census_v1', 'observed_unix',
        start=start, end=end, limit=limit, order='slot_start, instance_id', start_inclusive=True)


def read_presence(path, limit=1000):
    _limit(limit)
    return _rows(
        path,
        '''SELECT * FROM processes_presence_v1
           ORDER BY pid, identity_key LIMIT ?''',
        (limit,))


def read_gaps(path, limit=1000):
    _limit(limit)
    return _rows(
        path,
        'SELECT * FROM processes_gaps_v1 ORDER BY started_unix, id LIMIT ?',
        (limit,))


def read_cgroup_io(path, *, subject_kind=None, subject_id=None, start=None, end=None, limit=1000):
    """Per-device cgroup v2 io.stat deltas. A database written before this view returns []."""
    return _optional_history(
        path, 'processes_cgroup_io_v1',
        subject_kind=subject_kind, subject_id=subject_id, start=start, end=end, limit=limit)


def read_cgroup_io_status(path, *, subject_kind=None, subject_id=None, start=None, end=None, limit=1000):
    """One status row per collected systemd group and slot. Missing views return []."""
    return _optional_history(
        path, 'processes_cgroup_io_status_v1',
        subject_kind=subject_kind, subject_id=subject_id, start=start, end=end, limit=limit)


def read_sources(path, *, source=None, limit=1000):
    _limit(limit)
    sql = 'SELECT * FROM processes_sources_v1'
    args = []
    if source is not None:
        sql += ' WHERE source=?'
        args.append(source)
    sql += ' ORDER BY source, slot_start LIMIT ?'
    args.append(limit)
    return _rows(path, sql, args)


def open_reader(path):
    try:
        conn = connect_database(path, readonly=True)
    except sqlite3.Error as exc:
        raise ProcessesStorageError('cannot open processes database for reading') from exc
    try:
        kind = _kind(conn)
    except sqlite3.Error as exc:
        conn.close()
        raise ProcessesStorageError('cannot open processes database for reading') from exc
    if kind != 'processes':
        conn.close()
        raise ProcessesStorageError(_KIND_MESSAGES.get(kind, 'not a processes database'))
    meta = dict(conn.execute('SELECT key, value FROM metadata'))
    if meta.get('product_id') != PRODUCT_ID or meta.get('schema_version') != SCHEMA_VERSION:
        conn.close()
        raise ProcessesStorageError('unsupported processes schema')
    return conn


def _optional_history(path, view, *, subject_kind=None, subject_id=None, start=None, end=None, limit=1000):
    _limit(limit)
    conn = open_reader(path)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name=?", (view,)).fetchone()
        if not found:
            return []
    finally:
        conn.close()
    return _history(
        path, view, 'slot_start',
        subject_kind=subject_kind, subject_id=subject_id, start=start, end=end, limit=limit,
        order='subject_kind, subject_id, slot_start, device' if view == 'processes_cgroup_io_v1'
        else 'subject_kind, subject_id, slot_start',
        end_column='slot_end')


def _history(path, view, time_column, *, subject_kind=None, subject_id=None, start=None, end=None,
             limit=1000, order, end_column=None, start_inclusive=False):
    _limit(limit)
    if start is not None and end is not None and int(start) >= int(end):
        _rows(path, 'SELECT 1 FROM metadata WHERE key=?', ('product_id',))
        return []
    sql = f'SELECT * FROM {view} WHERE 1=1'
    args = []
    if subject_kind is not None:
        sql += ' AND subject_kind=?'
        args.append(subject_kind)
    if subject_id is not None:
        sql += ' AND subject_id=?'
        args.append(subject_id)
    if start is not None:
        if start_inclusive:
            sql += f' AND {time_column}>=?'
        else:
            sql += f' AND {end_column or time_column}>?'
        args.append(int(start))
    if end is not None:
        sql += f' AND {time_column}<?'
        args.append(int(end))
    sql += f' ORDER BY {order} LIMIT ?'
    args.append(limit)
    return _rows(path, sql, args)


def _limit(limit):
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 10000:
        raise ValueError('limit out of range')


def _rows(path, sql, args=()):
    conn = open_reader(path)
    try:
        return [dict(row) for row in conn.execute(sql, args)]
    finally:
        conn.close()
