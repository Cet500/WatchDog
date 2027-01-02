"""Metrics SQLite: one writer, numeric windows, and the public views."""
from dataclasses import replace
import heapq
import json
import math
import sqlite3
import threading

from ..journal import JournalError
from ..lock import WriterLock
from ..storage import connect_database
from .config import (
    PRODUCT_ID, SCHEMA_VERSION, SERIES_BY_GROUP, SMART_CUMULATIVE, UNITS, Stage, effective_stages,
)
from .rates import is_loopback
from .retention import BATCH_PARENTS, deletable
from .identity import (
    DeviceBinding, IdentityLedger, SmartLink, VolumeLink, fold_disks, fold_smart, fold_volumes,
    smart_block_name, span_at,
)
from .compact import (
    COPY_BATCH, CompactError, LAYOUT_NAME, abort_migration, append_window as _append_packed_window,
    begin_migration, child_span as _packed_child_span, classic_pending, copy_classic_batch,
    covers_slot as _packed_covers_slot, delete_window_range as _delete_packed_range,
    detect_layout as _detect_layout, expired_after as _packed_expired_after,
    expired_head as _packed_expired_head,
    finish_migration, first_child_start as _packed_first_child, forget_cache as _forget_cache,
    forget_ord as _forget_ord,
    has_metric_windows as _packed_metric_windows,
    has_window as _packed_has_window, install_windows_view,
    latest_before as _packed_latest_before, min_child_start as _packed_min_child,
    min_width_start as _packed_min_width, register as _register_compact,
    restore_classic as _restore_classic, window_targets as _packed_window_targets,
)
from .sources import KnownMount, KnownVolume, Observation


class MetricsStorageError(RuntimeError):
    pass


_IDENTITY_TABLES = (
    '''CREATE TABLE IF NOT EXISTS device_bindings(
        binding_id INTEGER PRIMARY KEY,
        device_key TEXT NOT NULL,
        source TEXT NOT NULL,
        system_name TEXT NOT NULL,
        connection TEXT,
        seen_from INTEGER NOT NULL,
        confirmed_at INTEGER NOT NULL,
        seen_until INTEGER,
        reliable INTEGER NOT NULL,
        boundary INTEGER NOT NULL,
        span_id TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS device_volumes(
        volume_id TEXT NOT NULL,
        mount_path TEXT NOT NULL,
        device_key TEXT,
        source TEXT NOT NULL,
        system_name TEXT,
        connection TEXT,
        seen_from INTEGER NOT NULL,
        confirmed_at INTEGER NOT NULL,
        seen_until INTEGER,
        reliable INTEGER NOT NULL,
        boundary INTEGER NOT NULL,
        span_id TEXT NOT NULL,
        series_target TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS device_smart(
        series_target TEXT NOT NULL,
        device_key TEXT NOT NULL,
        source TEXT NOT NULL,
        system_name TEXT,
        connection TEXT,
        seen_from INTEGER NOT NULL,
        confirmed_at INTEGER NOT NULL,
        seen_until INTEGER,
        reliable INTEGER NOT NULL,
        boundary INTEGER NOT NULL,
        span_id TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS smart_counters(
        metric TEXT NOT NULL,
        target_id TEXT NOT NULL,
        value REAL NOT NULL,
        span_id TEXT,
        device_key TEXT,
        observed_at INTEGER NOT NULL,
        PRIMARY KEY(metric, target_id))''',
    '''CREATE TABLE IF NOT EXISTS smart_baselines(
        metric TEXT NOT NULL,
        target_id TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        value REAL NOT NULL,
        span_id TEXT,
        device_key TEXT,
        reason TEXT NOT NULL,
        PRIMARY KEY(metric, target_id, observed_at))''',
)


_SCHEMA = (
    'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)',
    '''CREATE TABLE series(
        metric TEXT PRIMARY KEY,
        unit TEXT NOT NULL,
        interval_seconds INTEGER NOT NULL,
        profile TEXT NOT NULL)''',
    '''CREATE TABLE windows(
        metric TEXT NOT NULL,
        target_id TEXT NOT NULL,
        bucket_start INTEGER NOT NULL,
        bucket_seconds INTEGER NOT NULL,
        value_min REAL NOT NULL,
        value_max REAL NOT NULL,
        value_sum REAL NOT NULL,
        sample_count INTEGER NOT NULL CHECK(sample_count > 0),
        PRIMARY KEY(metric, target_id, bucket_start, bucket_seconds))''',
    '''CREATE TABLE latest(
        metric TEXT NOT NULL,
        target_id TEXT NOT NULL,
        observed_at INTEGER,
        value REAL,
        reason TEXT,
        display_path TEXT,
        details TEXT,
        observed_at_us INTEGER,
        PRIMARY KEY(metric, target_id))''',
    '''CREATE TABLE cursors(
        group_name TEXT PRIMARY KEY,
        last_slot_start INTEGER NOT NULL)''',
    '''CREATE TABLE volume_mounts(
        target_id TEXT NOT NULL,
        mount_path TEXT NOT NULL,
        PRIMARY KEY(target_id, mount_path))''',
    *_IDENTITY_TABLES,
)
_VIEWS = (
    'DROP VIEW IF EXISTS metrics_smart_baselines_v1',
    'DROP VIEW IF EXISTS metrics_device_links_v1',
    'DROP VIEW IF EXISTS metrics_latest_details_v1',
    'DROP VIEW IF EXISTS metrics_series_v1',
    'DROP VIEW IF EXISTS metrics_latest_v1',
    'DROP VIEW IF EXISTS metrics_history_v1',
    '''CREATE VIEW metrics_series_v1 AS
        SELECT s.metric AS metric, l.target_id AS target_id, l.display_path AS display_path,
               s.unit AS unit, s.interval_seconds AS interval_seconds
        FROM series s LEFT JOIN latest l ON l.metric = s.metric''',
    '''CREATE VIEW metrics_latest_v1 AS
        SELECT l.metric AS metric, l.target_id AS target_id, l.display_path AS display_path,
               CASE WHEN l.observed_at IS NULL THEN NULL
                    ELSE strftime('%Y-%m-%dT%H:%M:%SZ', l.observed_at, 'unixepoch') END AS observed_at,
               l.value AS value, s.unit AS unit, l.reason AS reason,
               CASE WHEN l.value IS NOT NULL THEN 'ok'
                    WHEN l.reason IS NOT NULL THEN 'unavailable'
                    ELSE 'unknown' END AS state
        FROM latest l JOIN series s ON s.metric = l.metric''',
    '''CREATE VIEW metrics_latest_details_v1 AS
        SELECT p.*, l.details AS metadata
        FROM metrics_latest_v1 AS p
        JOIN latest AS l USING(metric, target_id)''',
    '''CREATE VIEW metrics_history_v1 AS
        SELECT metric, target_id, bucket_start,
               bucket_start + bucket_seconds AS bucket_end, bucket_seconds,
               strftime('%Y-%m-%dT%H:%M:%SZ', bucket_start, 'unixepoch') AS bucket_start_utc,
               strftime('%Y-%m-%dT%H:%M:%SZ', bucket_start + bucket_seconds, 'unixepoch') AS bucket_end_utc,
               value_min AS "min", value_max AS "max", value_sum AS "sum",
               sample_count AS "count", CAST(value_sum AS REAL) / sample_count AS average
        FROM windows''',
    '''CREATE VIEW metrics_device_links_v1 AS
        SELECT 'disk' AS kind, device_key, source, system_name, connection,
               seen_from, confirmed_at, seen_until, reliable, boundary, span_id,
               'disk:' || system_name AS series_target,
               NULL AS volume_id, NULL AS mount_path
        FROM device_bindings
        UNION ALL
        SELECT 'volume' AS kind, device_key, source, system_name, connection,
               seen_from, confirmed_at, seen_until, reliable, boundary, span_id,
               series_target, volume_id, mount_path
        FROM device_volumes
        UNION ALL
        SELECT 'smart' AS kind, device_key, source, system_name, connection,
               seen_from, confirmed_at, seen_until, reliable, boundary, span_id,
               series_target, NULL AS volume_id, NULL AS mount_path
        FROM device_smart''',
    '''CREATE VIEW metrics_smart_baselines_v1 AS
        SELECT metric, target_id, observed_at,
               strftime('%Y-%m-%dT%H:%M:%SZ', observed_at, 'unixepoch') AS observed_at_utc,
               value, span_id, device_key, reason
        FROM smart_baselines''',
)
# Installed only after latest.observed_at_us exists. Reads v1 columns and does
# not rewrite stored seconds. A non-integer SQLite value is not a fraction.
_PRECISE_FRACTION_OK = (
    "typeof(l.observed_at) = 'integer' "
    "AND typeof(l.observed_at_us) = 'integer' "
    "AND (l.observed_at_us - l.observed_at * 1000000) BETWEEN 0 AND 999999"
)
LATEST_PRECISE_SELECT = f'''
SELECT p.metric AS metric, p.target_id AS target_id, p.display_path AS display_path,
       CASE WHEN p.observed_at IS NULL THEN NULL
            WHEN {_PRECISE_FRACTION_OK}
            THEN substr(p.observed_at, 1, 19) || '.' ||
                 printf('%06d', l.observed_at_us - l.observed_at * 1000000) || 'Z'
            ELSE p.observed_at END AS observed_at,
       p.value AS value, p.unit AS unit, p.reason AS reason, p.state AS state,
       CASE WHEN {_PRECISE_FRACTION_OK} THEN l.observed_at_us ELSE NULL END AS observed_at_us
FROM metrics_latest_v1 AS p
JOIN latest AS l USING(metric, target_id)
'''
_KIND_MESSAGES = {
    'service': 'refusing the service journal',
    'foreign': 'not a metrics database',
    'unsupported': 'unsupported metrics schema',
}
# UPSERT of an old writer lists observed_at in SET and leaves observed_at_us
# untouched. AFTER UPDATE OF observed_at still fires when the second is unchanged.
_OBSERVED_AT_US_TRIGGER = '''
CREATE TRIGGER IF NOT EXISTS latest_observed_at_us_guard
AFTER UPDATE OF observed_at ON latest
FOR EACH ROW
WHEN OLD.observed_at_us IS NOT NULL
 AND NEW.observed_at_us IS OLD.observed_at_us
BEGIN
    UPDATE latest
       SET observed_at_us = NULL
     WHERE metric = NEW.metric
       AND target_id = NEW.target_id
       AND observed_at_us IS NOT NULL;
END
'''


def unix_microseconds(wall):
    """Unix microseconds of a wall sample. None if the stamp cannot be used.

    The fraction stays inside the same truncated second as ``int(wall)``, which
    remains the stored ``observed_at``. A storage caller that only passes whole
    seconds leaves precision unknown unless it also supplies ``observed_at_us``.
    """
    if isinstance(wall, bool) or wall is None:
        return None
    try:
        value = float(wall)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    seconds = int(value)
    # Recover the nearest microsecond without carrying into the v1 second.
    micro = min(999_999, round((value - seconds) * 1_000_000))
    return _normalize_observed_at_us(seconds * 1_000_000 + micro)


def _normalize_observed_at_us(value):
    if value is None or isinstance(value, bool):
        return None
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    return None


# Secondary indexes on windows used to be rewritten on every sample. The primary
# key (metric, target_id, bucket_start, bucket_seconds) answers the same reads
# when each statement names a metric, a target and a bucket_start bound.
_RETIRED_WINDOW_INDEXES = ('windows_by_metric_width', 'windows_by_start')
_WIDTH_BOUND_UNKNOWN = object()
WINDOW_WIDTH_MIN_SQL = (
    'SELECT MIN(bucket_start) AS bucket_start FROM windows WHERE metric=? AND bucket_seconds=?')
WINDOW_TARGET_FROM_SQL = (
    'SELECT target_id FROM windows WHERE metric=? AND target_id>=? ORDER BY target_id LIMIT 1')
WINDOW_TARGET_AFTER_SQL = (
    'SELECT target_id FROM windows WHERE metric=? AND target_id>? ORDER BY target_id LIMIT 1')
WINDOW_CHILD_MIN_SQL = (
    'SELECT bucket_start FROM windows WHERE metric=? AND target_id=? '
    'AND bucket_start>=? AND bucket_start<? AND bucket_seconds=? '
    'ORDER BY bucket_start LIMIT 1')
WINDOW_CHILD_MIN_OPEN_SQL = (
    'SELECT bucket_start FROM windows WHERE metric=? AND target_id=? '
    'AND bucket_start>=? AND bucket_seconds=? ORDER BY bucket_start LIMIT 1')
WINDOW_CHILD_FIRST_SQL = (
    'SELECT bucket_start FROM windows WHERE metric=? AND target_id=? '
    'AND bucket_seconds=? ORDER BY bucket_start LIMIT 1')
WINDOW_CHILD_SPAN_SQL = (
    'SELECT MIN(value_min) AS value_min, MAX(value_max) AS value_max, '
    'SUM(value_sum) AS value_sum, SUM(sample_count) AS sample_count FROM windows '
    'WHERE metric=? AND target_id=? AND bucket_start>=? AND bucket_start<? AND bucket_seconds=?')
WINDOW_EXPIRED_HEAD_SQL = (
    'SELECT bucket_start, bucket_seconds FROM windows WHERE metric=? AND target_id=? '
    'AND bucket_start<? ORDER BY bucket_start, bucket_seconds LIMIT 1')
WINDOW_EXPIRED_SAME_SQL = (
    'SELECT bucket_seconds FROM windows WHERE metric=? AND target_id=? '
    'AND bucket_start=? AND bucket_seconds>? ORDER BY bucket_seconds LIMIT 1')
WINDOW_EXPIRED_LATER_SQL = (
    'SELECT bucket_start, bucket_seconds FROM windows WHERE metric=? AND target_id=? '
    'AND bucket_start>? AND bucket_start<? ORDER BY bucket_start, bucket_seconds LIMIT 1')


def _width_bound_key(metric, width):
    return f'wmin:{int(width)}:{metric}'


class MetricsStore:
    def __init__(self, config, *, layout=None):
        if layout not in (None, 'classic', 'compact'):
            raise MetricsStorageError('unsupported metrics layout')
        self.config = config
        self._requested_layout = layout
        self._layout = 'classic'
        self.after_parent_insert = None
        self.before_aggregate = None
        self.conn = None
        self._lock = None
        self._write = threading.RLock()
        self._width_min = {}
        self._series_rows = None
        self._tx_depth = 0
        path = config.storage.path
        try:
            self._reject_foreign_before_lock(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._lock = WriterLock(path)
            try:
                self._lock.__enter__()
            except JournalError as exc:
                self._lock = None
                raise MetricsStorageError(str(exc)) from None
            self.conn = connect_database(path, check_same_thread=False)
            self._prepare()
        except MetricsStorageError:
            self.close()
            raise
        except CompactError as exc:
            self.close()
            raise MetricsStorageError(str(exc)) from exc
        except (sqlite3.Error, OSError) as exc:
            self.close()
            raise MetricsStorageError('cannot open metrics database') from exc

    def close(self):
        with self._write:
            if self.conn is not None:
                _forget_ord(self.conn)
                _forget_cache(self.conn)
                self.conn.close()
                self.conn = None
            lock = self._lock
            self._lock = None
        if lock is not None:
            lock.__exit__(None, None, None)

    def _ensure_open(self):
        if self.conn is None:
            raise MetricsStorageError('metrics database is closed')

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def commit_poll(self, group, slot, interval, observed_at, observations, *,
                    census_ok=True, counter_targets=None, smart_targets=None,
                    device_sightings=None, volume_placements=None, observed_at_us=None):
        self.commit_polls(((
            group, slot, interval, observed_at, observations, {
                'census_ok': census_ok,
                'counter_targets': counter_targets,
                'smart_targets': smart_targets,
                'device_sightings': device_sightings,
                'volume_placements': volume_placements,
                'observed_at_us': observed_at_us,
            }),))

    def commit_polls(self, polls):
        """Store several group polls of the same tick in one bounded transaction."""
        def work():
            self._ensure_open()
            for poll in polls:
                group, slot, interval, observed_at, observations = poll[:5]
                options = poll[5] if len(poll) > 5 else {}
                self._commit_poll_body(
                    group, slot, interval, observed_at, observations,
                    census_ok=options.get('census_ok', True),
                    counter_targets=options.get('counter_targets'),
                    smart_targets=options.get('smart_targets'),
                    device_sightings=options.get('device_sightings'),
                    volume_placements=options.get('volume_placements'),
                    observed_at_us=options.get('observed_at_us'))
        self._tx(work)

    def _commit_poll_body(self, group, slot, interval, observed_at, observations, *,
                          census_ok=True, counter_targets=None, smart_targets=None,
                          device_sightings=None, volume_placements=None, observed_at_us=None):
        if interval <= 0 or slot % interval != 0:
            raise MetricsStorageError('slot is not aligned to the collection period')
        observed_at_us = _normalize_observed_at_us(observed_at_us)
        if observed_at_us is not None and observed_at_us // 1_000_000 != observed_at:
            observed_at_us = None
        if group == 'temperature':
            points = self._temperature_poll(observations, census_ok)
        elif group == 'smart':
            points = self._annotate_smart(
                observations, census_ok, observed_at, slot, interval, smart_targets)
        else:
            points = observations
        for observation in points:
            self._observe(observation, slot, interval, observed_at, observed_at_us)
        if counter_targets is not None:
            self._reconcile_counters(
                group, observations, counter_targets, census_ok, observed_at, observed_at_us)
        if smart_targets is not None:
            self._reconcile_smart(
                observations, smart_targets, census_ok, observed_at, observed_at_us)
        failed = (not census_ok) or any(item.reason == 'enumeration_failed' for item in observations)
        if group == 'volumes' and not failed:
            self._remember_mounts(observations)
            self._retire_finished_volumes()
        if device_sightings is not None:
            self._apply_disk_identity(device_sightings, observed_at)
        if volume_placements is not None:
            self._apply_volume_identity(volume_placements, observed_at)
        self._set_cursor(group, slot)

    def insert_windows(self, rows):
        def work():
            self._ensure_open()
            for row in rows:
                self._insert_window(*row)
        self._tx(work)

    def insert_window(self, metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count):
        if count <= 0:
            raise MetricsStorageError('window count must be positive')

        def work():
            self._ensure_open()
            self._insert_window(
                metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count)
        self._tx(work)

    def cursor(self, group):
        with self._write:
            self._ensure_open()
            return self._cursor(group)

    def volume_memory(self):
        with self._write:
            self._ensure_open()
            rows = self.conn.execute(
                '''SELECT target_id, display_path, value, reason FROM latest
                   WHERE metric='volume.available' ORDER BY target_id''')
            mounts = {}
            for row in self.conn.execute(
                    'SELECT target_id, mount_path FROM volume_mounts ORDER BY mount_path'):
                mounts.setdefault(row['target_id'], []).append(row['mount_path'])
            metrics = {}
            for row in self.conn.execute(
                    '''SELECT target_id, metric FROM latest
                       WHERE metric LIKE 'volume.%' AND target_id NOT LIKE 'mount:%'
                       ORDER BY metric'''):
                metrics.setdefault(row['target_id'], []).append(row['metric'])
            remembered = []
            for row in rows:
                paths = tuple(mounts.get(row['target_id']) or ((row['display_path'],) if row['display_path'] else ()))
                remembered.append(KnownVolume(
                    row['target_id'], row['display_path'], paths, row['value'], row['reason'],
                    tuple(metrics.get(row['target_id']) or ('volume.free', 'volume.available'))))
            return tuple(remembered)

    def mount_memory(self):
        with self._write:
            self._ensure_open()
            rows = self.conn.execute(
                '''SELECT target_id, display_path, value, reason, details FROM latest
                   WHERE metric='volume.mount_rw' ORDER BY target_id''')
            remembered = []
            for row in rows:
                volume_id = None
                if row['details']:
                    try:
                        payload = json.loads(row['details'])
                    except (TypeError, ValueError):
                        payload = None
                    if isinstance(payload, dict) and isinstance(payload.get('volume_id'), str):
                        volume_id = payload['volume_id']
                remembered.append(KnownMount(
                    row['target_id'], row['display_path'], volume_id, row['value'], row['reason']))
            return tuple(remembered)

    def windows(self):
        with self._write:
            self._ensure_open()
            rows = self.conn.execute(
                '''SELECT metric, target_id, bucket_start, bucket_seconds,
                          value_min, value_max, value_sum, sample_count
                   FROM windows ORDER BY metric, target_id, bucket_start, bucket_seconds''')
            return [dict(row) for row in rows]

    def retention_seconds(self):
        with self._write:
            self._ensure_open()
            return int(self._meta('retention_seconds'))

    def rollup(self, now, *, batch_limit=BATCH_PARENTS):
        published = 0

        def work():
            nonlocal published
            self._ensure_open()
            retention = int(self._meta('retention_seconds'))
            series = list(self.conn.execute('SELECT metric, profile FROM series ORDER BY metric'))
            for row in series:
                profile = _profile(row['profile'])
                for index in range(1, len(profile)):
                    if published >= batch_limit:
                        self._delete_expired_rows(now, retention, batch_limit)
                        return
                    parent, child = profile[index], profile[index - 1]
                    published += self._rollup_stage(
                        row['metric'], child, parent, now, batch_limit - published)
            self._delete_expired_rows(now, retention, batch_limit)

        self._tx(work)
        return published

    def _prepare(self):
        kind = _kind(self.conn)
        requested = self._requested_layout
        wanted = requested or 'classic'
        if kind == 'empty':
            self._layout = wanted

            def create():
                for statement in _schema_for(self._layout):
                    self.conn.execute(statement)
                rows = [('product_id', PRODUCT_ID), ('schema_version', SCHEMA_VERSION)]
                if self._layout == 'compact':
                    rows.append(('layout', LAYOUT_NAME))
                    install_windows_view(self.conn)
                self.conn.executemany(
                    'INSERT INTO metadata(key, value) VALUES(?, ?)', rows)
                for statement in _VIEWS:
                    self.conn.execute(statement)
            self._tx(create)
        elif kind != 'metrics':
            raise MetricsStorageError(_KIND_MESSAGES[kind])
        else:
            try:
                actual = _detect_layout(self.conn)
            except CompactError as exc:
                raise MetricsStorageError(str(exc)) from exc
            if actual == 'migrating':
                # Classic remains the source of truth until the swap. Drop a
                # partial pack so a crash, or a classic writer from the previous
                # version, cannot resume from a stale copy cursor.
                self._tx(lambda: abort_migration(self.conn))
                actual = 'classic'
            try:
                if requested == 'classic' and actual == 'compact':
                    def restore():
                        _restore_classic(self.conn)
                        self._layout = 'classic'
                        self._install_views()
                    self._tx(restore)
                    actual = 'classic'
                elif requested == 'compact' and actual == 'classic':
                    self._migrate_classic()
                    actual = 'compact'
                elif requested not in (None, actual):
                    raise MetricsStorageError('metrics layout does not match the existing database')
            except CompactError as exc:
                raise MetricsStorageError(str(exc)) from exc
            self._layout = actual
            if self._layout == 'compact':
                _register_compact(self.conn)
        self.conn.execute('PRAGMA journal_mode=WAL')
        try:
            self._tx(self._ensure_extras)
            self._tx(self._install_views)
            self._sync_config()
        except CompactError as exc:
            raise MetricsStorageError(str(exc)) from exc

    def _install_views(self):
        if self._layout == 'compact':
            install_windows_view(self.conn)
        # Drop the additive view before metrics_latest_v1 so a later rollback
        # writer can still recreate the v1 views. CREATE stays read-only SQL.
        self.conn.execute('DROP VIEW IF EXISTS metrics_latest_precise_v1')
        for statement in _VIEWS:
            self.conn.execute(statement)
        columns = {row['name'] for row in self.conn.execute('PRAGMA table_info(latest)')}
        if 'observed_at_us' in columns:
            self.conn.execute('CREATE VIEW metrics_latest_precise_v1 AS ' + LATEST_PRECISE_SELECT)

    def _packed(self, fn, *args):
        try:
            return fn(self.conn, *args)
        except CompactError as exc:
            raise MetricsStorageError(str(exc)) from exc

    def _migrate_classic(self):
        """Copy classic windows into packed pages without one long write lock.

        Each batch commits on its own. The classic table stays readable until
        the final swap, so a crash leaves a file the previous layout can open
        after the migrating mark is cleared.
        """
        self.conn.execute('PRAGMA journal_mode=WAL')
        try:
            self._tx(lambda: begin_migration(self.conn))
            while True:
                copied = {'n': 0}

                def step():
                    copied['n'] = copy_classic_batch(self.conn, COPY_BATCH)

                self._tx(step)
                if copied['n'] == 0:
                    break
            pending = {'n': 1}

            def check():
                pending['n'] = classic_pending(self.conn)

            self._tx(check)
            if pending['n'] != 0:
                self._tx(lambda: abort_migration(self.conn))
                raise MetricsStorageError('compact migration did not copy every window')
            def finish():
                finish_migration(self.conn)
                self._layout = 'compact'
                self._install_views()
            self._tx(finish)
        except CompactError as exc:
            self._tx(lambda: abort_migration(self.conn))
            raise MetricsStorageError(str(exc)) from exc
        self._layout = 'compact'
        _register_compact(self.conn)

    def _sync_config(self):
        def work():
            for group in self.config.groups:
                if not group.enabled:
                    if group.name in ('disk', 'network'):
                        metrics = SERIES_BY_GROUP[group.name]
                        binds = ','.join('?' for _ in metrics)
                        self.conn.execute(
                            f"UPDATE latest SET value=NULL, reason='excluded', details=NULL "
                            f"WHERE metric IN ({binds}) AND reason IS NOT 'excluded'", metrics)
                    continue
                profile = effective_stages(group.interval_seconds, self.config.storage.stages)
                encoded = json.dumps([[stage.start_age_seconds, stage.bucket_seconds] for stage in profile])
                for metric in SERIES_BY_GROUP[group.name]:
                    current = self.conn.execute(
                        'SELECT interval_seconds, profile FROM series WHERE metric=?', (metric,)).fetchone()
                    if current is None:
                        self.conn.execute(
                            'INSERT INTO series(metric, unit, interval_seconds, profile) VALUES(?, ?, ?, ?)',
                            (metric, UNITS[metric], group.interval_seconds, encoded))
                        continue
                    if current['interval_seconds'] == group.interval_seconds and current['profile'] == encoded:
                        continue
                    if self._series_rows is not None:
                        self._series_rows.pop(metric, None)
                    stored = self.conn.execute(
                        'SELECT COUNT(*) AS n FROM windows WHERE metric=?', (metric,)).fetchone()
                    if stored['n']:
                        raise MetricsStorageError(
                            f'{metric}: collection period or stage widths differ from the stored series; '
                            'keep this database for reading and start a new one')
                    self.conn.execute(
                        'UPDATE series SET unit=?, interval_seconds=?, profile=? WHERE metric=?',
                        (UNITS[metric], group.interval_seconds, encoded, metric))
            retention = str(self.config.storage.retention_seconds)
            if self._meta_optional('retention_seconds') != retention:
                self.conn.execute(
                    '''INSERT INTO metadata(key, value) VALUES('retention_seconds', ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                    (retention,))
        self._tx(work)

    def _temperature_poll(self, observations, census_ok):
        excluded = set(self.config.temperature_exclude)
        points = {point.target_id: point for point in observations if point.metric == 'temperature.celsius'}
        absent_reason = 'missing' if census_ok else 'source_error'
        rows = self.conn.execute(
            "SELECT target_id, display_path FROM latest WHERE metric='temperature.celsius'")
        for row in rows:
            target = row['target_id']
            points.setdefault(target, Observation(
                'temperature.celsius', None, absent_reason, target, row['display_path']))
        published = []
        for point in points.values():
            if point.target_id in excluded:
                published.append(Observation(
                    'temperature.celsius', None, 'excluded', point.target_id, point.display_path))
            else:
                published.append(point)
        included = [point for point in published if point.reason != 'excluded']
        valid = [point for point in included if point.value is not None]
        winner = min(valid, key=lambda point: (-point.value, point.target_id), default=None)
        metadata = {'available': len(valid), 'total': len(included)}
        value = None
        reason = 'source_error' if not census_ok else 'unavailable' if included else 'no_sources'
        if winner is not None:
            metadata.update(sensor=winner.display_path, sensor_id=winner.target_id)
            value, reason = winner.value, None
        summary = Observation(
            'temperature.max_celsius', value, reason, 'host', 'Maximum temperature', metadata=metadata)
        return (*published, summary)

    def _reconcile_counters(self, group, observations, targets, census_ok, observed_at,
                            observed_at_us=None):
        if group == 'disk':
            prefix, include = 'disk:', self.config.disk_include
        else:
            prefix, include = 'nic:', self.config.network_include
        wanted = None if include is None else {name.casefold() for name in include}
        observed = {(point.metric, point.target_id) for point in observations}
        rows = self.conn.execute(
            """SELECT metric, target_id, reason, display_path, details FROM latest
               WHERE target_id GLOB ?""", (prefix + '*',)).fetchall()
        for row in rows:
            target = row['target_id']
            if (row['metric'], target) in observed:
                continue
            name = target.removeprefix(prefix)
            if wanted is not None:
                excluded = name.casefold() not in wanted
            else:
                excluded = (targets.get(name) is False
                            or (group == 'network' and is_loopback(name))
                            or (name not in targets and row['reason'] == 'excluded' and row['details'] is not None))
            metadata = None
            if excluded:
                reason = 'excluded'
                if wanted is None:
                    metadata = {'selection': 'automatic'}
            elif not census_ok:
                reason = 'source_error'
            elif name in targets:
                reason = 'unavailable'
            else:
                reason = 'missing'
            self._upsert_latest(
                Observation(row['metric'], None, reason, target, row['display_path'], metadata=metadata),
                observed_at, observed_at_us)

    def _annotate_smart(self, observations, census_ok, observed_at, slot, interval, targets):
        """Record which device a SMART series belongs to, and where a counter restarts.

        Cumulative series keep the absolute reading. The first reading, a decrease,
        or a different identity span is a baseline: it is not a count of new events.
        """
        ledger = self._load_ledger()
        if targets is not None:
            updated = fold_smart(ledger, targets, observed_at, census_ok=census_ok)
            if updated != ledger:
                self._save_ledger(updated)
                ledger = updated
        if not census_ok:
            return observations
        links = {
            link.series_target: link
            for link in ledger.smart if link.seen_until is None}
        annotated = []
        for observation in observations:
            link = links.get(observation.target_id)
            meta = dict(observation.metadata or {})
            if link is not None:
                meta['span_id'] = link.span_id
                meta['device_key'] = link.device_key
                meta['source'] = link.source
            already = self._has_window(
                observation.metric, observation.target_id, slot, interval)
            if (
                not already
                and observation.metric in SMART_CUMULATIVE
                and observation.reason is None
                and observation.value is not None
                and math.isfinite(observation.value)
            ):
                reason = self._smart_baseline(ledger, observation, link, slot)
                meta['baseline'] = reason is not None
                if reason is not None:
                    meta['baseline_reason'] = reason
                    self.conn.execute(
                        '''INSERT INTO smart_baselines(
                               metric, target_id, observed_at, value, span_id, device_key, reason)
                           VALUES(?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(metric, target_id, observed_at) DO NOTHING''',
                        (
                            observation.metric, observation.target_id, slot, float(observation.value),
                            None if link is None else link.span_id,
                            None if link is None else link.device_key, reason,
                        ))
                self.conn.execute(
                    '''INSERT INTO smart_counters(
                           metric, target_id, value, span_id, device_key, observed_at)
                       VALUES(?, ?, ?, ?, ?, ?)
                       ON CONFLICT(metric, target_id) DO UPDATE SET
                         value=excluded.value, span_id=excluded.span_id,
                         device_key=excluded.device_key, observed_at=excluded.observed_at
                       WHERE excluded.observed_at >= smart_counters.observed_at''',
                    (
                        observation.metric, observation.target_id, float(observation.value),
                        None if link is None else link.span_id,
                        None if link is None else link.device_key, slot,
                    ))
            annotated.append(replace(observation, metadata=meta or None))
        return tuple(annotated)

    def _smart_baseline(self, ledger, observation, link, slot):
        row = self.conn.execute(
            '''SELECT value, span_id FROM smart_counters
               WHERE metric=? AND target_id=?''',
            (observation.metric, observation.target_id)).fetchone()
        if row is not None:
            previous_value = float(row['value'])
            previous_span = row['span_id']
        else:
            previous_value, previous_span = self._legacy_smart_value(
                ledger, observation.metric, observation.target_id, slot)
        if previous_value is None:
            return 'first'
        current_span = None if link is None else link.span_id
        if previous_span is not None and previous_span != current_span:
            return 'identity'
        if float(observation.value) < previous_value:
            return 'decrease'
        return None

    def _legacy_smart_value(self, ledger, metric, target, slot):
        if self._layout == 'compact':
            row = self._packed(_packed_latest_before, metric, target, slot)
        else:
            row = self.conn.execute(
                '''SELECT value_min, value_max, sample_count, bucket_start FROM windows
                   WHERE metric=? AND target_id=? AND bucket_start < ?
                   ORDER BY bucket_start DESC LIMIT 1''',
                (metric, target, slot)).fetchone()
        if row is None or int(row['sample_count']) != 1 or float(row['value_min']) != float(row['value_max']):
            return None, None
        return float(row['value_min']), span_at(
            ledger, target, smart_block_name(target), int(row['bucket_start']))

    def _reconcile_smart(self, observations, targets, census_ok, observed_at, observed_at_us=None):
        observed = {(point.metric, point.target_id) for point in observations}
        health = {point.target_id: point.reason for point in observations if point.metric == 'smart.passed'}
        rows = self.conn.execute(
            "SELECT metric, target_id, display_path FROM latest WHERE metric GLOB 'smart.*'").fetchall()
        for row in rows:
            metric, target = row['metric'], row['target_id']
            if (metric, target) in observed:
                continue
            if not census_ok:
                reason = 'source_error'
            elif target == 'host':
                reason = 'excluded'
            elif target not in targets:
                reason = 'missing'
            else:
                reason = health.get(target) or 'unavailable'
            self._upsert_latest(
                Observation(metric, None, reason, target, row['display_path']),
                observed_at, observed_at_us)

    def _observe(self, observation, slot, interval, observed_at, observed_at_us=None):
        series = self._series_info(observation.metric)
        if series is None:
            raise MetricsStorageError(f'{observation.metric}: series is not enabled')
        if int(series['interval_seconds']) != interval:
            raise MetricsStorageError(f'{observation.metric}: interval does not match the series')
        if observation.value is None:
            self._upsert_latest(observation, observed_at, observed_at_us)
            return
        if self._range_closed(observation.metric, observation.target_id, slot, interval):
            return
        if self._has_window(observation.metric, observation.target_id, slot, interval):
            return
        self._insert_window(
            observation.metric, observation.target_id, slot, interval,
            observation.value, observation.value, observation.value, 1)
        self._upsert_latest(observation, observed_at, observed_at_us)

    def _series_info(self, metric):
        if self._series_rows is not None and metric in self._series_rows:
            return self._series_rows[metric]
        row = self.conn.execute(
            'SELECT interval_seconds, profile FROM series WHERE metric=?', (metric,)).fetchone()
        if self._series_rows is not None:
            self._series_rows[metric] = row
        return row

    def _range_closed(self, metric, target_id, slot, interval):
        row = self._series_info(metric)
        if row is None:
            return False
        widths = [stage.bucket_seconds for stage in _profile(row['profile']) if stage.bucket_seconds > interval]
        if not widths:
            return False
        widest = max(widths)
        if self._layout == 'compact':
            return self._packed(
                _packed_covers_slot, metric, target_id, slot, interval, widest)
        return self.conn.execute(
            '''SELECT 1 FROM windows
               WHERE metric=? AND target_id=? AND bucket_seconds>?
                 AND bucket_start<=? AND bucket_start>?
                 AND bucket_start + bucket_seconds>?
               LIMIT 1''',
            (metric, target_id, interval, slot, slot - widest, slot)).fetchone() is not None

    def _has_window(self, metric, target_id, bucket_start, bucket_seconds):
        if self._layout == 'compact':
            return self._packed(
                _packed_has_window, metric, target_id, bucket_start, bucket_seconds)
        return self.conn.execute(
            '''SELECT 1 FROM windows
               WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?''',
            (metric, target_id, bucket_start, bucket_seconds)).fetchone() is not None

    def _insert_window(self, metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count):
        if self._layout == 'compact':
            self._packed(
                _append_packed_window, metric, target_id, bucket_start, bucket_seconds,
                value_min, value_max, value_sum, count)
            self._note_inserted_window(metric, bucket_seconds, bucket_start)
            return
        self.conn.execute(
            '''INSERT INTO windows(
                   metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, sample_count)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)''',
            (metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count))
        self._note_inserted_window(metric, bucket_seconds, bucket_start)

    def _upsert_latest(self, observation, observed_at, observed_at_us=None):
        details = json.dumps(observation.metadata, ensure_ascii=False) if observation.metadata is not None else None
        current = self.conn.execute(
            '''SELECT observed_at, value, reason, display_path, details, observed_at_us
               FROM latest WHERE metric=? AND target_id=?''',
            (observation.metric, observation.target_id)).fetchone()
        if current is not None and current['observed_at'] is not None and observed_at < current['observed_at']:
            return
        current_us = None if current is None else current['observed_at_us']
        if (observed_at_us is not None and type(current_us) is int
                and current_us // 1_000_000 == observed_at == current['observed_at']
                and observed_at_us < current_us):
            return
        if (
            current is not None
            and current['observed_at'] == observed_at
            and current['value'] == observation.value
            and current['reason'] == observation.reason
            and current['display_path'] == observation.display_path
            and current['details'] == details
            and current_us == observed_at_us
        ):
            return
        payload = (
            observation.value, observation.reason, observation.display_path, details,
            observed_at_us, observation.metric, observation.target_id)
        if current is not None and current['observed_at'] == observed_at:
            # Same truncated second: leave observed_at out of SET so the old-writer
            # guard does not treat this rewrite as a rollback UPSERT.
            self.conn.execute(
                '''UPDATE latest SET
                     value=?, reason=?, display_path=?, details=?, observed_at_us=?
                   WHERE metric=? AND target_id=?''',
                payload)
            return
        self.conn.execute(
            '''INSERT INTO latest(
                   metric, target_id, observed_at, value, reason, display_path, details, observed_at_us)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(metric, target_id) DO UPDATE SET
                 observed_at=excluded.observed_at, value=excluded.value,
                 reason=excluded.reason, display_path=excluded.display_path, details=excluded.details,
                 observed_at_us=excluded.observed_at_us''',
            (observation.metric, observation.target_id, observed_at, observation.value,
             observation.reason, observation.display_path, details, observed_at_us))

    def _ensure_extras(self):
        columns = {row['name'] for row in self.conn.execute('PRAGMA table_info(latest)')}
        if 'details' not in columns:
            self.conn.execute('ALTER TABLE latest ADD COLUMN details TEXT')
        if 'observed_at_us' not in columns:
            self.conn.execute('ALTER TABLE latest ADD COLUMN observed_at_us INTEGER')
        # Old writers UPSERT latest without observed_at_us. The trigger lives in
        # the file so a rollback writer cannot leave a previous fraction behind,
        # including a same-second rewrite that keeps observed_at unchanged.
        self.conn.execute(_OBSERVED_AT_US_TRIGGER)
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS volume_mounts(
                   target_id TEXT NOT NULL,
                   mount_path TEXT NOT NULL,
                   PRIMARY KEY(target_id, mount_path))''')
        for statement in _IDENTITY_TABLES:
            self.conn.execute(statement)
        if self._layout != 'compact':
            self._retire_window_indexes()

    def _rollup_stage(self, metric, child, parent, now, remaining):
        """Aggregate and absorb up to `remaining` parents.

        The caller holds the write transaction, so the child read, the parent
        insert and the delete of those children stay atomic: a sample committed
        before it starts is included and a sample that arrives later sees the
        closed range.
        """
        cutoff = now - parent.start_age_seconds
        width = parent.bucket_seconds
        child_width = child.bucket_seconds
        # previous_storage returns before any parent search while cutoff < width.
        # That keeps a closed pre-epoch parent unpublished until the same clock
        # at which a non-negative parent of this width could close.
        if width <= 0 or cutoff < width or remaining <= 0:
            return 0
        upper = (cutoff // width) * width
        published = 0
        hook = self.before_aggregate
        self.before_aggregate = None
        if hook is not None:
            hook(self.conn)
        try:
            # Exact child-width bound: an empty or still-too-new stage does not
            # need the target list or a per-target minimum search.
            if self._layout == 'compact':
                bound = self._ensure_width_bound(metric, child_width)
                if bound is None or bound >= upper:
                    return 0
            targets = self._window_targets(metric)
            return self._rollup_parents(
                metric, child_width, width, cutoff, upper, remaining, targets, published)
        finally:
            self._persist_width_bound(metric, child_width)

    def _rollup_parents(self, metric, child_width, width, cutoff, upper, remaining, targets, published):
        while published < remaining:
            oldest = self._min_child_start(metric, child_width, upper, targets)
            if oldest is None:
                return published
            start = (int(oldest) // width) * width
            if start + width > cutoff:
                return published
            groups = self._child_groups(metric, child_width, start, start + width, targets)
            if not groups:
                return published
            for group in groups:
                if published >= remaining:
                    return published
                if int(group['sample_count'] or 0) <= 0:
                    return published
                target = group['target_id']
                existing = self._has_window(metric, target, start, width)
                if not existing:
                    self._insert_window(
                        metric, target, start, width,
                        float(group['value_min']), float(group['value_max']),
                        float(group['value_sum']), int(group['sample_count']))
                    if self.after_parent_insert is not None:
                        self.after_parent_insert(self.conn)
                if self._layout == 'compact':
                    removed = self._packed(
                        _delete_packed_range, metric, target, child_width, start, start + width)
                else:
                    deleted = self.conn.execute(
                        '''DELETE FROM windows
                           WHERE metric=? AND target_id=? AND bucket_seconds=?
                             AND bucket_start>=? AND bucket_start<?''',
                        (metric, target, child_width, start, start + width))
                    removed = deleted.rowcount
                if existing and removed == 0:
                    return published
                published += 1
        return published

    def _delete_expired(self, now, retention, batch_limit):
        self._tx(lambda: self._delete_expired_rows(now, retention, batch_limit))

    def _delete_expired_rows(self, now, retention, batch_limit):
        profiles = {
            row['metric']: _profile(row['profile'])
            for row in self.conn.execute('SELECT metric, profile FROM series')}
        cutoff = now - retention
        heads = []
        stored_widths = self._compact_stored_widths() if self._layout == 'compact' else {}
        for metric in profiles:
            if self._layout == 'compact':
                oldest = self._compact_metric_oldest(
                    metric, profiles[metric], stored_widths.get(metric, ()))
                if oldest is None or oldest >= cutoff:
                    continue
            for target in self._window_targets(metric):
                head = self._expired_head(metric, target, cutoff)
                if head is not None:
                    start, width, rowid = head
                    heapq.heappush(heads, (start, rowid, metric, target, width))
        doomed = []
        while heads and len(doomed) < batch_limit:
            start, rowid, metric, target, width = heapq.heappop(heads)
            if deletable(start, width, profiles.get(metric, ()), now, retention):
                doomed.append((metric, target, start, width))
            nxt = self._expired_after(metric, target, start, rowid, cutoff)
            if nxt is not None:
                heapq.heappush(heads, (nxt[0], nxt[2], metric, target, nxt[1]))
        if self._layout == 'compact':
            for metric, target_id, bucket_start, bucket_seconds in doomed:
                self._packed(
                    _delete_packed_range, metric, target_id, bucket_seconds,
                    bucket_start, bucket_start + 1)
        else:
            self.conn.executemany(
                '''DELETE FROM windows
                   WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?''',
                doomed)
        self._retire_finished_volumes()

    def _retire_window_indexes(self):
        """Drop the secondary windows indexes once their minimums are recorded.

        An existing file still has the indexes, so the minimum is an index
        lookup. The same transaction drops them. A second open finds nothing
        to drop. Opening the file with the previous code recreates the indexes.
        """
        present = {
            row[0] for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name IN (?, ?)",
                _RETIRED_WINDOW_INDEXES)}
        if 'windows_by_metric_width' in present:
            self._seed_width_bounds()
        for name in _RETIRED_WINDOW_INDEXES:
            if name in present:
                self.conn.execute(f'DROP INDEX {name}')

    def _seed_width_bounds(self):
        series = list(self.conn.execute('SELECT metric, profile FROM series'))
        for row in series:
            seen = set()
            for stage in _profile(row['profile']):
                width = int(stage.bucket_seconds)
                if width in seen:
                    continue
                seen.add(width)
                if self._layout == 'compact':
                    start = self._packed(_packed_min_width, row['metric'], width)
                else:
                    found = self.conn.execute(
                        WINDOW_WIDTH_MIN_SQL, (row['metric'], width)).fetchone()
                    start = None if found is None or found['bucket_start'] is None else int(found['bucket_start'])
                self._write_width_bound(row['metric'], width, start)

    def _window_targets(self, metric):
        if self._layout == 'compact':
            return self._packed(_packed_window_targets, metric)
        targets = []
        row = self.conn.execute(WINDOW_TARGET_FROM_SQL, (metric, '')).fetchone()
        while row is not None:
            target = row['target_id']
            targets.append(target)
            row = self.conn.execute(WINDOW_TARGET_AFTER_SQL, (metric, target)).fetchone()
        return targets

    def _seek_min_from(self, metric, width, start, before=None, targets=None):
        if targets is None:
            targets = self._window_targets(metric)
        best = None
        for target in targets:
            if self._layout == 'compact':
                value = self._packed(
                    _packed_min_child, metric, target, width, start, before)
                if value is None:
                    continue
            else:
                if before is None:
                    row = self.conn.execute(
                        WINDOW_CHILD_MIN_OPEN_SQL,
                        (metric, target, int(start), int(width))).fetchone()
                else:
                    row = self.conn.execute(
                        WINDOW_CHILD_MIN_SQL,
                        (metric, target, int(start), int(before), int(width))).fetchone()
                if row is None:
                    continue
                value = int(row['bucket_start'])
            if best is None or value < best:
                best = value
        return best

    def _min_child_start(self, metric, width, upper, targets):
        bound = self._ensure_width_bound(metric, width)
        if bound is None or bound >= upper:
            return None
        found = self._seek_min_from(metric, width, bound, before=upper, targets=targets)
        if found == bound:
            return found
        if found is None:
            self._set_width_bound(metric, width, self._seek_min_from(
                metric, width, upper, targets=targets), persist=False)
            return None
        self._set_width_bound(metric, width, found, persist=False)
        return found

    def _child_groups(self, metric, width, start, end, targets):
        groups = []
        for target in targets:
            if self._layout == 'compact':
                row = self._packed(_packed_child_span, metric, target, width, start, end)
            else:
                row = self.conn.execute(
                    WINDOW_CHILD_SPAN_SQL, (metric, target, start, end, width)).fetchone()
            if row is None or row['sample_count'] is None or int(row['sample_count']) <= 0:
                continue
            groups.append({
                'target_id': target,
                'value_min': row['value_min'],
                'value_max': row['value_max'],
                'value_sum': row['value_sum'],
                'sample_count': row['sample_count'],
            })
        return groups

    def _expired_head(self, metric, target, cutoff):
        if self._layout == 'compact':
            found = self._packed(_packed_expired_head, metric, target, cutoff)
            if found is None:
                return None
            start, width, ordinal = found
            return start, width, ordinal
        row = self.conn.execute(WINDOW_EXPIRED_HEAD_SQL, (metric, target, cutoff)).fetchone()
        if row is None:
            return None
        start = int(row['bucket_start'])
        chosen = self._expired_rowid_at(metric, target, start)
        if chosen is None:
            return None
        return start, chosen[1], chosen[0]

    def _expired_after(self, metric, target, start, rowid, cutoff):
        if self._layout == 'compact':
            found = self._packed(
                _packed_expired_after, metric, target, start, rowid, cutoff)
            if found is None:
                return None
            begin, width, ordinal = found
            return begin, width, ordinal
        chosen = self._expired_rowid_at(metric, target, start, after_rowid=rowid)
        if chosen is not None:
            return start, chosen[1], chosen[0]
        row = self.conn.execute(
            WINDOW_EXPIRED_LATER_SQL, (metric, target, start, cutoff)).fetchone()
        if row is None:
            return None
        later = int(row['bucket_start'])
        chosen = self._expired_rowid_at(metric, target, later)
        if chosen is None:
            return None
        return later, chosen[1], chosen[0]

    def _expired_rowid_at(self, metric, target, start, after_rowid=None):
        """Pick the windows row at one start by insertion order.

        previous_storage walks `ORDER BY bucket_start` through windows_by_start.
        Equal starts then follow rowid. The primary key orders the same start by
        bucket_seconds, so the tied row is chosen here from the few widths that
        share this metric, target and start.
        """
        chosen = None
        for row in self.conn.execute(
                '''SELECT rowid, bucket_seconds FROM windows
                   WHERE metric=? AND target_id=? AND bucket_start=?''',
                (metric, target, int(start))):
            found = int(row['rowid'])
            if after_rowid is not None and found <= after_rowid:
                continue
            if chosen is None or found < chosen[0]:
                chosen = (found, int(row['bucket_seconds']))
        return chosen

    def _note_inserted_window(self, metric, width, start):
        key = (metric, int(width))
        start = int(start)
        if key not in self._width_min:
            self._width_min[key] = self._read_width_bound(metric, width)
        current = self._width_min[key]
        # Unknown means older rows may already exist. Guessing this start would hide them.
        if current is _WIDTH_BOUND_UNKNOWN:
            return
        if current is None or start < current:
            self._set_width_bound(metric, width, start)

    def _compact_stored_widths(self):
        found = {}
        for row in self.conn.execute("SELECT key FROM metadata WHERE key LIKE 'wmin:%'"):
            raw = row['key'] if isinstance(row, sqlite3.Row) else row[0]
            rest = str(raw)[5:]
            split = rest.find(':')
            if split <= 0:
                continue
            try:
                width = int(rest[:split])
            except ValueError:
                continue
            found.setdefault(rest[split + 1:], set()).add(width)
        return found

    def _compact_metric_oldest(self, metric, profile, stored_widths=()):
        """Oldest stored start for ``metric``, or ``None`` when the series is empty.

        The bound is the minimum of the exact per-width starts already kept for
        rollup. A start at or after the retention cutoff cannot expire.
        """
        widths = {int(stage.bucket_seconds) for stage in profile}
        widths.update(int(width) for width in stored_widths)
        for key_metric, width in self._width_min:
            if key_metric == metric:
                widths.add(int(width))
        best = None
        for width in widths:
            bound = self._ensure_width_bound(metric, width)
            if bound is None:
                continue
            if best is None or bound < best:
                best = bound
        return best

    def _earliest_child_start(self, metric, width):
        best = None
        for target in self._window_targets(metric):
            if self._layout == 'compact':
                value = self._packed(_packed_first_child, metric, target, width)
                if value is None:
                    continue
            else:
                row = self.conn.execute(
                    WINDOW_CHILD_FIRST_SQL, (metric, target, int(width))).fetchone()
                if row is None:
                    continue
                value = int(row['bucket_start'])
            if best is None or value < best:
                best = value
        return best

    def _ensure_width_bound(self, metric, width):
        key = (metric, int(width))
        if key not in self._width_min:
            self._width_min[key] = self._read_width_bound(metric, width)
        current = self._width_min[key]
        if current is not _WIDTH_BOUND_UNKNOWN:
            return current
        found = self._earliest_child_start(metric, width)
        self._set_width_bound(metric, width, found)
        return found

    def _read_width_bound(self, metric, width):
        raw = self._meta_optional(_width_bound_key(metric, width))
        if raw is None:
            return _WIDTH_BOUND_UNKNOWN
        if raw == '-':
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return _WIDTH_BOUND_UNKNOWN

    def _set_width_bound(self, metric, width, start, *, persist=True):
        key = (metric, int(width))
        if key in self._width_min and self._width_min[key] == start:
            if not persist:
                return
            stored = self._read_width_bound(metric, width)
            if stored == start:
                return
        elif not persist:
            self._width_min[key] = start
            return
        self._write_width_bound(metric, width, start)

    def _persist_width_bound(self, metric, width):
        key = (metric, int(width))
        if key not in self._width_min:
            return
        current = self._width_min[key]
        if current is _WIDTH_BOUND_UNKNOWN:
            return
        if self._read_width_bound(metric, width) == current:
            return
        self._write_width_bound(metric, width, current)

    def _write_width_bound(self, metric, width, start):
        token = '-' if start is None else str(int(start))
        meta_key = _width_bound_key(metric, width)
        if self._meta_optional(meta_key) == token:
            self._width_min[(metric, int(width))] = start
            return
        self.conn.execute(
            '''INSERT INTO metadata(key, value) VALUES(?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
            (meta_key, token))
        self._width_min[(metric, int(width))] = start

    def _remember_mounts(self, observations):
        seen = set()
        for observation in observations:
            if observation.reason in ('missing', 'enumeration_failed') or not observation.mount_points:
                continue
            if observation.target_id in seen:
                continue
            seen.add(observation.target_id)
            current = tuple(
                row['mount_path'] for row in self.conn.execute(
                    'SELECT mount_path FROM volume_mounts WHERE target_id=? ORDER BY mount_path',
                    (observation.target_id,)))
            wanted = tuple(sorted(observation.mount_points))
            if current == wanted:
                continue
            self.conn.execute('DELETE FROM volume_mounts WHERE target_id=?', (observation.target_id,))
            self.conn.executemany(
                'INSERT INTO volume_mounts(target_id, mount_path) VALUES(?, ?)',
                [(observation.target_id, path) for path in observation.mount_points])

    def _retire_finished_volumes(self):
        """Drop a confirmed-missing volume once its free/available windows are gone.

        The pair stays together while either window remains, as before. Inode and
        ext4 rows of that volume go with it when they have no windows of their own.
        A missing mount point has no numeric window; its latest row stays so the
        removal is not written again.
        """
        pair = ('volume.free', 'volume.available')
        extras = tuple(
            metric for metric in SERIES_BY_GROUP['volumes']
            if metric not in pair and metric != 'volume.mount_rw')
        rows = list(self.conn.execute(
            '''SELECT target_id FROM latest
               WHERE metric='volume.available' AND value=0 AND reason='missing' '''))
        for row in rows:
            target = row['target_id']
            if self._has_volume_windows(target, pair):
                continue
            for metric in (*pair, *extras):
                if self._has_volume_windows(target, (metric,)):
                    continue
                self.conn.execute(
                    'DELETE FROM latest WHERE target_id=? AND metric=?', (target, metric))
            left = self.conn.execute(
                'SELECT 1 FROM latest WHERE target_id=? LIMIT 1', (target,)).fetchone()
            if left is None:
                self.conn.execute('DELETE FROM volume_mounts WHERE target_id=?', (target,))

    def _has_volume_windows(self, target, metrics):
        if self._layout == 'compact':
            return self._packed(_packed_metric_windows, target, metrics)
        binds = ','.join('?' for _ in metrics)
        return self.conn.execute(
            f'SELECT 1 FROM windows WHERE target_id=? AND metric IN ({binds}) LIMIT 1',
            (target, *metrics)).fetchone() is not None

    def _apply_disk_identity(self, sightings, observed_at):
        ledger = self._load_ledger()
        updated = fold_disks(ledger, sightings, observed_at, census_ok=True)
        if updated != ledger:
            self._save_ledger(updated)

    def _apply_volume_identity(self, placements, observed_at):
        ledger = self._load_ledger()
        updated = fold_volumes(ledger, placements, observed_at, census_ok=True)
        if updated != ledger:
            self._save_ledger(updated)

    def _load_ledger(self):
        bindings = tuple(
            DeviceBinding(
                row['device_key'], row['source'], row['system_name'], row['connection'],
                int(row['seen_from']), int(row['confirmed_at']),
                None if row['seen_until'] is None else int(row['seen_until']),
                bool(row['reliable']), bool(row['boundary']), row['span_id'])
            for row in self.conn.execute(
                '''SELECT device_key, source, system_name, connection, seen_from, confirmed_at,
                          seen_until, reliable, boundary, span_id
                   FROM device_bindings
                   ORDER BY seen_from, system_name, device_key, span_id, binding_id'''))
        volumes = tuple(
            VolumeLink(
                row['volume_id'], row['mount_path'], row['device_key'], row['source'],
                row['system_name'], row['connection'], int(row['seen_from']), int(row['confirmed_at']),
                None if row['seen_until'] is None else int(row['seen_until']),
                bool(row['reliable']), bool(row['boundary']), row['span_id'], row['series_target'])
            for row in self.conn.execute(
                '''SELECT volume_id, mount_path, device_key, source, system_name, connection,
                          seen_from, confirmed_at, seen_until, reliable, boundary, span_id, series_target
                   FROM device_volumes
                   ORDER BY volume_id, mount_path, seen_from, system_name'''))
        smart = tuple(
            SmartLink(
                row['series_target'], row['device_key'], row['source'], row['system_name'],
                row['connection'], int(row['seen_from']), int(row['confirmed_at']),
                None if row['seen_until'] is None else int(row['seen_until']),
                bool(row['reliable']), bool(row['boundary']), row['span_id'])
            for row in self.conn.execute(
                '''SELECT series_target, device_key, source, system_name, connection,
                          seen_from, confirmed_at, seen_until, reliable, boundary, span_id
                   FROM device_smart
                   ORDER BY series_target, seen_from, span_id'''))
        blocked = self._blocked_keys()
        return IdentityLedger(
            bindings, volumes,
            _ledger_counter(self._meta_optional('identity_episode')),
            _ledger_counter(self._meta_optional('identity_span')),
            blocked, smart)

    def _save_ledger(self, ledger):
        if not self._sync_bindings(ledger.bindings):
            self._replace_bindings(ledger.bindings)
        if not self._sync_volumes(ledger.volumes):
            self._replace_volumes(ledger.volumes)
        if not self._sync_smart(ledger.smart):
            self._replace_smart(ledger.smart)
        for key, value in (
                ('identity_episode', str(ledger.next_episode)),
                ('identity_span', str(ledger.next_span)),
                ('identity_blocked', json.dumps(sorted(ledger.blocked), ensure_ascii=True))):
            if self._meta_optional(key) == value:
                continue
            self.conn.execute(
                '''INSERT INTO metadata(key, value) VALUES(?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                (key, value))

    def _replace_bindings(self, bindings):
        self.conn.execute('DELETE FROM device_bindings')
        self.conn.executemany(
            '''INSERT INTO device_bindings(
                   device_key, source, system_name, connection, seen_from, confirmed_at,
                   seen_until, reliable, boundary, span_id)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            [_binding_row(item) for item in bindings])

    def _replace_volumes(self, volumes):
        self.conn.execute('DELETE FROM device_volumes')
        self.conn.executemany(
            '''INSERT INTO device_volumes(
                   volume_id, mount_path, device_key, source, system_name, connection,
                   seen_from, confirmed_at, seen_until, reliable, boundary, span_id, series_target)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            [_volume_row(item) for item in volumes])

    def _replace_smart(self, links):
        self.conn.execute('DELETE FROM device_smart')
        self.conn.executemany(
            '''INSERT INTO device_smart(
                   series_target, device_key, source, system_name, connection,
                   seen_from, confirmed_at, seen_until, reliable, boundary, span_id)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            [_smart_row(item) for item in links])

    def _sync_bindings(self, bindings):
        existing = {}
        for row in self.conn.execute(
                '''SELECT binding_id, device_key, source, system_name, connection, seen_from,
                          confirmed_at, seen_until, reliable, boundary, span_id
                   FROM device_bindings'''):
            key = (row['device_key'], row['system_name'], int(row['seen_from']), row['span_id'])
            if key in existing:
                return False
            existing[key] = row
        wanted = {}
        for item in bindings:
            key = (item.device_key, item.system_name, item.seen_from, item.span_id)
            if key in wanted:
                return False
            wanted[key] = item
        for key, row in existing.items():
            if key not in wanted:
                self.conn.execute('DELETE FROM device_bindings WHERE binding_id=?', (row['binding_id'],))
        for key, item in wanted.items():
            row = existing.get(key)
            values = _binding_row(item)
            if row is None:
                self.conn.execute(
                    '''INSERT INTO device_bindings(
                           device_key, source, system_name, connection, seen_from, confirmed_at,
                           seen_until, reliable, boundary, span_id)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    values)
            elif _binding_row_changed(row, item):
                self.conn.execute(
                    '''UPDATE device_bindings SET
                           source=?, connection=?, confirmed_at=?, seen_until=?,
                           reliable=?, boundary=?
                       WHERE binding_id=?''',
                    (item.source, item.connection, item.confirmed_at, item.seen_until,
                     int(item.reliable), int(item.boundary), row['binding_id']))
        return True

    def _sync_volumes(self, volumes):
        existing = {}
        for row in self.conn.execute(
                '''SELECT rowid, volume_id, mount_path, device_key, source, system_name, connection,
                          seen_from, confirmed_at, seen_until, reliable, boundary, span_id, series_target
                   FROM device_volumes'''):
            key = (row['volume_id'], row['mount_path'], int(row['seen_from']), row['span_id'])
            if key in existing:
                return False
            existing[key] = row
        wanted = {}
        for item in volumes:
            key = (item.volume_id, item.mount_path, item.seen_from, item.span_id)
            if key in wanted:
                return False
            wanted[key] = item
        for key, row in existing.items():
            if key not in wanted:
                self.conn.execute('DELETE FROM device_volumes WHERE rowid=?', (row['rowid'],))
        for key, item in wanted.items():
            row = existing.get(key)
            if row is None:
                self.conn.execute(
                    '''INSERT INTO device_volumes(
                           volume_id, mount_path, device_key, source, system_name, connection,
                           seen_from, confirmed_at, seen_until, reliable, boundary, span_id, series_target)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    _volume_row(item))
            elif _volume_row_changed(row, item):
                self.conn.execute(
                    '''UPDATE device_volumes SET
                           device_key=?, source=?, system_name=?, connection=?,
                           confirmed_at=?, seen_until=?, reliable=?, boundary=?, series_target=?
                       WHERE rowid=?''',
                    (item.device_key, item.source, item.system_name, item.connection,
                     item.confirmed_at, item.seen_until, int(item.reliable), int(item.boundary),
                     item.series_target, row['rowid']))
        return True

    def _sync_smart(self, links):
        existing = {}
        for row in self.conn.execute(
                '''SELECT rowid, series_target, device_key, source, system_name, connection,
                          seen_from, confirmed_at, seen_until, reliable, boundary, span_id
                   FROM device_smart'''):
            key = (row['series_target'], int(row['seen_from']), row['span_id'])
            if key in existing:
                return False
            existing[key] = row
        wanted = {}
        for item in links:
            key = (item.series_target, item.seen_from, item.span_id)
            if key in wanted:
                return False
            wanted[key] = item
        for key, row in existing.items():
            if key not in wanted:
                self.conn.execute('DELETE FROM device_smart WHERE rowid=?', (row['rowid'],))
        for key, item in wanted.items():
            row = existing.get(key)
            if row is None:
                self.conn.execute(
                    '''INSERT INTO device_smart(
                           series_target, device_key, source, system_name, connection,
                           seen_from, confirmed_at, seen_until, reliable, boundary, span_id)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    _smart_row(item))
            elif _smart_row_changed(row, item):
                self.conn.execute(
                    '''UPDATE device_smart SET
                           device_key=?, source=?, system_name=?, connection=?,
                           confirmed_at=?, seen_until=?, reliable=?, boundary=?
                       WHERE rowid=?''',
                    (item.device_key, item.source, item.system_name, item.connection,
                     item.confirmed_at, item.seen_until, int(item.reliable), int(item.boundary),
                     row['rowid']))
        return True

    def _blocked_keys(self):
        raw = self._meta_optional('identity_blocked')
        if not raw:
            return frozenset()
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError):
            return frozenset()
        if not isinstance(loaded, list):
            return frozenset()
        return frozenset(item for item in loaded if isinstance(item, str))

    def _meta_optional(self, key):
        row = self.conn.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
        return None if row is None else row['value']

    def _cursor(self, group):
        row = self.conn.execute(
            'SELECT last_slot_start FROM cursors WHERE group_name=?', (group,)).fetchone()
        return None if row is None else int(row['last_slot_start'])

    def _set_cursor(self, group, slot):
        current = self._cursor(group)
        if current is not None and slot <= current:
            return
        self.conn.execute(
            '''INSERT INTO cursors(group_name, last_slot_start) VALUES(?, ?)
               ON CONFLICT(group_name) DO UPDATE SET last_slot_start=excluded.last_slot_start
               WHERE excluded.last_slot_start >= cursors.last_slot_start''',
            (group, slot))

    def _meta(self, key):
        row = self.conn.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
        if row is None:
            raise MetricsStorageError('metrics database is missing its identity')
        return row['value']

    def _tx(self, work):
        with self._write:
            if self._tx_depth:
                work()
                return
            self._ensure_open()
            previous = self.conn.isolation_level
            try:
                self.conn.commit()
            except sqlite3.Error:
                pass
            self.conn.isolation_level = None
            self._series_rows = {}
            self._tx_depth = 1
            try:
                self.conn.execute('BEGIN IMMEDIATE')
                try:
                    work()
                    self.conn.execute('COMMIT')
                    _forget_cache(self.conn)
                except BaseException:
                    self._width_min.clear()
                    try:
                        self.conn.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                    _forget_ord(self.conn)
                    raise
            finally:
                self._tx_depth = 0
                self._series_rows = None
                self.conn.isolation_level = previous

    def _reject_foreign_before_lock(self, path):
        if not path.exists():
            return
        if path.is_dir():
            raise MetricsStorageError('storage path is a directory')
        try:
            conn = connect_database(path, readonly=True)
        except sqlite3.Error:
            if path.stat().st_size == 0:
                return
            raise MetricsStorageError('storage path is not a readable SQLite database') from None
        try:
            kind = _kind(conn)
        finally:
            conn.close()
        if kind not in ('empty', 'metrics'):
            raise MetricsStorageError(_KIND_MESSAGES[kind])


def _schema_for(layout):
    if layout == 'classic':
        return _SCHEMA
    from .compact import TABLES
    statements = []
    for statement in _SCHEMA:
        text = statement.lstrip()
        if text.startswith('CREATE TABLE windows('):
            continue
        statements.append(statement)
    statements.extend(TABLES)
    return tuple(statements)


def _kind(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        return 'empty'
    if 'intervals' in tables:
        return 'service'
    if 'metadata' not in tables:
        return 'foreign'
    meta = dict(conn.execute('SELECT key, value FROM metadata'))
    if meta.get('project_id') and meta.get('product_id') != PRODUCT_ID:
        return 'service'
    if meta.get('product_id') != PRODUCT_ID:
        return 'foreign'
    if meta.get('schema_version') != SCHEMA_VERSION:
        return 'unsupported'
    return 'metrics'


def _profile(encoded):
    return tuple(Stage(age, width) for age, width in json.loads(encoded))


def _ledger_counter(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return number if number >= 1 else 1


def _binding_row(item):
    return (
        item.device_key, item.source, item.system_name, item.connection,
        item.seen_from, item.confirmed_at, item.seen_until,
        int(item.reliable), int(item.boundary), item.span_id,
    )


def _volume_row(item):
    return (
        item.volume_id, item.mount_path, item.device_key, item.source, item.system_name,
        item.connection, item.seen_from, item.confirmed_at, item.seen_until,
        int(item.reliable), int(item.boundary), item.span_id, item.series_target,
    )


def _smart_row(item):
    return (
        item.series_target, item.device_key, item.source, item.system_name, item.connection,
        item.seen_from, item.confirmed_at, item.seen_until,
        int(item.reliable), int(item.boundary), item.span_id,
    )


def _binding_row_changed(row, item):
    return (
        row['source'] != item.source
        or row['connection'] != item.connection
        or int(row['confirmed_at']) != item.confirmed_at
        or (None if row['seen_until'] is None else int(row['seen_until'])) != item.seen_until
        or int(row['reliable']) != int(item.reliable)
        or int(row['boundary']) != int(item.boundary)
    )


def _volume_row_changed(row, item):
    return (
        row['device_key'] != item.device_key
        or row['source'] != item.source
        or row['system_name'] != item.system_name
        or row['connection'] != item.connection
        or int(row['confirmed_at']) != item.confirmed_at
        or (None if row['seen_until'] is None else int(row['seen_until'])) != item.seen_until
        or int(row['reliable']) != int(item.reliable)
        or int(row['boundary']) != int(item.boundary)
        or row['series_target'] != item.series_target
    )


def _smart_row_changed(row, item):
    return (
        row['device_key'] != item.device_key
        or row['source'] != item.source
        or row['system_name'] != item.system_name
        or row['connection'] != item.connection
        or int(row['confirmed_at']) != item.confirmed_at
        or (None if row['seen_until'] is None else int(row['seen_until'])) != item.seen_until
        or int(row['reliable']) != int(item.reliable)
        or int(row['boundary']) != int(item.boundary)
    )
