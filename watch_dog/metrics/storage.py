"""Metrics SQLite: one writer, numeric windows, and the public views."""
import json
import sqlite3
import threading

from ..journal import JournalError
from ..lock import WriterLock
from ..storage import connect_database
from .config import PRODUCT_ID, SCHEMA_VERSION, SERIES_BY_GROUP, UNITS, Stage, effective_stages
from .rates import is_loopback
from .retention import BATCH_PARENTS, deletable
from .sources import KnownVolume, Observation


class MetricsStorageError(RuntimeError):
    pass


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
        PRIMARY KEY(metric, target_id))''',
    '''CREATE TABLE cursors(
        group_name TEXT PRIMARY KEY,
        last_slot_start INTEGER NOT NULL)''',
    '''CREATE TABLE volume_mounts(
        target_id TEXT NOT NULL,
        mount_path TEXT NOT NULL,
        PRIMARY KEY(target_id, mount_path))''',
    'CREATE INDEX windows_by_metric_width ON windows(metric, bucket_seconds, bucket_start)',
    'CREATE INDEX windows_by_start ON windows(bucket_start)',
)
_VIEWS = (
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
)
_KIND_MESSAGES = {
    'service': 'refusing the service journal',
    'foreign': 'not a metrics database',
    'unsupported': 'unsupported metrics schema',
}


class MetricsStore:
    def __init__(self, config):
        self.config = config
        self.after_parent_insert = None
        self.before_aggregate = None
        self.conn = None
        self._lock = None
        self._write = threading.RLock()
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
        except (sqlite3.Error, OSError) as exc:
            self.close()
            raise MetricsStorageError('cannot open metrics database') from exc

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        if self._lock is not None:
            self._lock.__exit__(None, None, None)
            self._lock = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def commit_poll(self, group, slot, interval, observed_at, observations, *,
                    census_ok=True, counter_targets=None, smart_targets=None):
        def work():
            if interval <= 0 or slot % interval != 0:
                raise MetricsStorageError('slot is not aligned to the collection period')
            points = self._temperature_poll(observations, census_ok) if group == 'temperature' else observations
            for observation in points:
                self._observe(observation, slot, interval, observed_at)
            if counter_targets is not None:
                self._reconcile_counters(group, observations, counter_targets, census_ok, observed_at)
            if smart_targets is not None:
                self._reconcile_smart(observations, smart_targets, census_ok, observed_at)
            failed = (not census_ok) or any(item.reason == 'enumeration_failed' for item in observations)
            if group == 'volumes' and not failed:
                self._remember_mounts(observations)
                self._retire_finished_volumes()
            self._set_cursor(group, slot)
        self._tx(work)

    def insert_windows(self, rows):
        def work():
            for row in rows:
                self._insert_window(*row)
        self._tx(work)

    def insert_window(self, metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count):
        if count <= 0:
            raise MetricsStorageError('window count must be positive')

        def work():
            self._insert_window(
                metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count)
        self._tx(work)

    def cursor(self, group):
        with self._write:
            return self._cursor(group)

    def volume_memory(self):
        with self._write:
            rows = self.conn.execute(
                '''SELECT target_id, display_path, value, reason FROM latest
                   WHERE metric='volume.available' ORDER BY target_id''')
            mounts = {}
            for row in self.conn.execute(
                    'SELECT target_id, mount_path FROM volume_mounts ORDER BY mount_path'):
                mounts.setdefault(row['target_id'], []).append(row['mount_path'])
            remembered = []
            for row in rows:
                paths = tuple(mounts.get(row['target_id']) or ((row['display_path'],) if row['display_path'] else ()))
                remembered.append(KnownVolume(
                    row['target_id'], row['display_path'], paths, row['value'], row['reason']))
            return tuple(remembered)

    def windows(self):
        with self._write:
            rows = self.conn.execute(
                '''SELECT metric, target_id, bucket_start, bucket_seconds,
                          value_min, value_max, value_sum, sample_count
                   FROM windows ORDER BY metric, target_id, bucket_start, bucket_seconds''')
            return [dict(row) for row in rows]

    def retention_seconds(self):
        with self._write:
            return int(self._meta('retention_seconds'))

    def rollup(self, now, *, batch_limit=BATCH_PARENTS):
        published = 0
        with self._write:
            retention = int(self._meta('retention_seconds'))
            series = list(self.conn.execute('SELECT metric, profile FROM series ORDER BY metric'))
        for row in series:
            profile = _profile(row['profile'])
            for index in range(1, len(profile)):
                if published >= batch_limit:
                    self._delete_expired(now, retention, batch_limit)
                    return published
                parent, child = profile[index], profile[index - 1]
                published += self._rollup_stage(
                    row['metric'], child, parent, now, batch_limit - published)
        self._delete_expired(now, retention, batch_limit)
        return published

    def _prepare(self):
        kind = _kind(self.conn)
        if kind == 'empty':
            def create():
                for statement in _SCHEMA:
                    self.conn.execute(statement)
                self.conn.executemany(
                    'INSERT INTO metadata(key, value) VALUES(?, ?)',
                    (('product_id', PRODUCT_ID), ('schema_version', SCHEMA_VERSION)))
            self._tx(create)
        elif kind != 'metrics':
            raise MetricsStorageError(_KIND_MESSAGES[kind])
        self.conn.execute('PRAGMA journal_mode=WAL')
        self._tx(self._ensure_extras)
        self._tx(lambda: [self.conn.execute(statement) for statement in _VIEWS])
        self._sync_config()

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
                    stored = self.conn.execute(
                        'SELECT COUNT(*) AS n FROM windows WHERE metric=?', (metric,)).fetchone()
                    if stored['n']:
                        raise MetricsStorageError(
                            f'{metric}: collection period or stage widths differ from the stored series; '
                            'keep this database for reading and start a new one')
                    self.conn.execute(
                        'UPDATE series SET unit=?, interval_seconds=?, profile=? WHERE metric=?',
                        (UNITS[metric], group.interval_seconds, encoded, metric))
            self.conn.execute(
                '''INSERT INTO metadata(key, value) VALUES('retention_seconds', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                (str(self.config.storage.retention_seconds),))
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

    def _reconcile_counters(self, group, observations, targets, census_ok, observed_at):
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
                observed_at)

    def _reconcile_smart(self, observations, targets, census_ok, observed_at):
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
                Observation(metric, None, reason, target, row['display_path']), observed_at)

    def _observe(self, observation, slot, interval, observed_at):
        series = self.conn.execute(
            'SELECT interval_seconds FROM series WHERE metric=?', (observation.metric,)).fetchone()
        if series is None:
            raise MetricsStorageError(f'{observation.metric}: series is not enabled')
        if int(series['interval_seconds']) != interval:
            raise MetricsStorageError(f'{observation.metric}: interval does not match the series')
        if observation.value is None:
            self._upsert_latest(observation, observed_at)
            return
        if self._range_closed(observation.metric, observation.target_id, slot, interval):
            return
        existing = self.conn.execute(
            '''SELECT 1 FROM windows
               WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?''',
            (observation.metric, observation.target_id, slot, interval)).fetchone()
        if existing:
            return
        self._insert_window(
            observation.metric, observation.target_id, slot, interval,
            observation.value, observation.value, observation.value, 1)
        self._upsert_latest(observation, observed_at)

    def _range_closed(self, metric, target_id, slot, interval):
        row = self.conn.execute('SELECT profile FROM series WHERE metric=?', (metric,)).fetchone()
        if row is None:
            return False
        widths = [stage.bucket_seconds for stage in _profile(row['profile']) if stage.bucket_seconds > interval]
        if not widths:
            return False
        widest = max(widths)
        return self.conn.execute(
            '''SELECT 1 FROM windows
               WHERE metric=? AND target_id=? AND bucket_seconds>?
                 AND bucket_start<=? AND bucket_start>?
                 AND bucket_start + bucket_seconds>?
               LIMIT 1''',
            (metric, target_id, interval, slot, slot - widest, slot)).fetchone() is not None

    def _insert_window(self, metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count):
        self.conn.execute(
            '''INSERT INTO windows(
                   metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, sample_count)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)''',
            (metric, target_id, bucket_start, bucket_seconds, value_min, value_max, value_sum, count))

    def _upsert_latest(self, observation, observed_at):
        current = self.conn.execute(
            'SELECT observed_at FROM latest WHERE metric=? AND target_id=?',
            (observation.metric, observation.target_id)).fetchone()
        if current is not None and current['observed_at'] is not None and observed_at < current['observed_at']:
            return
        self.conn.execute(
            '''INSERT INTO latest(metric, target_id, observed_at, value, reason, display_path, details)
               VALUES(?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(metric, target_id) DO UPDATE SET
                 observed_at=excluded.observed_at, value=excluded.value,
                 reason=excluded.reason, display_path=excluded.display_path, details=excluded.details''',
            (observation.metric, observation.target_id, observed_at, observation.value,
             observation.reason, observation.display_path,
             json.dumps(observation.metadata, ensure_ascii=False) if observation.metadata is not None else None))

    def _ensure_extras(self):
        columns = {row['name'] for row in self.conn.execute('PRAGMA table_info(latest)')}
        if 'details' not in columns:
            self.conn.execute('ALTER TABLE latest ADD COLUMN details TEXT')
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS volume_mounts(
                   target_id TEXT NOT NULL,
                   mount_path TEXT NOT NULL,
                   PRIMARY KEY(target_id, mount_path))''')
        self.conn.execute(
            '''CREATE INDEX IF NOT EXISTS windows_by_metric_width
               ON windows(metric, bucket_seconds, bucket_start)''')
        self.conn.execute('CREATE INDEX IF NOT EXISTS windows_by_start ON windows(bucket_start)')

    def _rollup_stage(self, metric, child, parent, now, remaining):
        """Aggregate and absorb up to `remaining` parents in one transaction.

        The child read, the parent insert and the delete of those children share
        the transaction, so a sample committed before it starts is included and a
        sample that arrives later sees the closed range.
        """
        cutoff = now - parent.start_age_seconds
        width = parent.bucket_seconds
        child_width = child.bucket_seconds
        if width <= 0 or cutoff < width or remaining <= 0:
            return 0
        upper = (cutoff // width) * width
        published = 0

        def work():
            nonlocal published
            hook = self.before_aggregate
            self.before_aggregate = None
            if hook is not None:
                hook(self.conn)
            while published < remaining:
                oldest = self.conn.execute(
                    '''SELECT MIN(bucket_start) AS bucket_start FROM windows
                       WHERE metric=? AND bucket_seconds=? AND bucket_start < ?''',
                    (metric, child_width, upper)).fetchone()
                if oldest is None or oldest['bucket_start'] is None:
                    return
                start = (int(oldest['bucket_start']) // width) * width
                if start + width > cutoff:
                    return
                group = self.conn.execute(
                    '''SELECT target_id,
                              MIN(value_min) AS value_min,
                              MAX(value_max) AS value_max,
                              SUM(value_sum) AS value_sum,
                              SUM(sample_count) AS sample_count
                       FROM windows
                       WHERE metric=? AND bucket_seconds=? AND bucket_start>=? AND bucket_start<?
                       GROUP BY target_id
                       ORDER BY target_id
                       LIMIT 1''',
                    (metric, child_width, start, start + width)).fetchone()
                if group is None or int(group['sample_count'] or 0) <= 0:
                    return
                target = group['target_id']
                existing = self.conn.execute(
                    '''SELECT 1 FROM windows
                       WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?''',
                    (metric, target, start, width)).fetchone()
                if existing is None:
                    self._insert_window(
                        metric, target, start, width,
                        float(group['value_min']), float(group['value_max']),
                        float(group['value_sum']), int(group['sample_count']))
                    if self.after_parent_insert is not None:
                        self.after_parent_insert(self.conn)
                deleted = self.conn.execute(
                    '''DELETE FROM windows
                       WHERE metric=? AND target_id=? AND bucket_seconds=?
                         AND bucket_start>=? AND bucket_start<?''',
                    (metric, target, child_width, start, start + width))
                if existing is not None and deleted.rowcount == 0:
                    return
                published += 1

        self._tx(work)
        return published

    def _delete_expired(self, now, retention, batch_limit):
        def work():
            profiles = {
                row['metric']: _profile(row['profile'])
                for row in self.conn.execute('SELECT metric, profile FROM series')}
            doomed = []
            cursor = self.conn.execute(
                '''SELECT metric, target_id, bucket_start, bucket_seconds
                   FROM windows
                   WHERE bucket_start < ?
                   ORDER BY bucket_start''',
                (now - retention,))
            try:
                for row in cursor:
                    profile = profiles.get(row['metric'], ())
                    if deletable(row['bucket_start'], row['bucket_seconds'], profile, now, retention):
                        doomed.append((
                            row['metric'], row['target_id'], row['bucket_start'], row['bucket_seconds']))
                    if len(doomed) >= batch_limit:
                        break
            finally:
                cursor.close()
            self.conn.executemany(
                '''DELETE FROM windows
                   WHERE metric=? AND target_id=? AND bucket_start=? AND bucket_seconds=?''',
                doomed)
            self._retire_finished_volumes()
        self._tx(work)

    def _remember_mounts(self, observations):
        seen = set()
        for observation in observations:
            if observation.reason in ('missing', 'enumeration_failed') or not observation.mount_points:
                continue
            if observation.target_id in seen:
                continue
            seen.add(observation.target_id)
            self.conn.execute('DELETE FROM volume_mounts WHERE target_id=?', (observation.target_id,))
            self.conn.executemany(
                'INSERT INTO volume_mounts(target_id, mount_path) VALUES(?, ?)',
                [(observation.target_id, path) for path in observation.mount_points])

    def _retire_finished_volumes(self):
        rows = list(self.conn.execute(
            '''SELECT target_id FROM latest
               WHERE metric='volume.available' AND value=0 AND reason='missing'
                 AND target_id NOT IN (
                     SELECT target_id FROM windows
                     WHERE metric IN ('volume.free', 'volume.available'))'''))
        for row in rows:
            self.conn.execute(
                '''DELETE FROM latest
                   WHERE target_id=? AND metric IN ('volume.free', 'volume.available')''',
                (row['target_id'],))
            self.conn.execute('DELETE FROM volume_mounts WHERE target_id=?', (row['target_id'],))

    def _cursor(self, group):
        row = self.conn.execute(
            'SELECT last_slot_start FROM cursors WHERE group_name=?', (group,)).fetchone()
        return None if row is None else int(row['last_slot_start'])

    def _set_cursor(self, group, slot):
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
            previous = self.conn.isolation_level
            try:
                self.conn.commit()
            except sqlite3.Error:
                pass
            self.conn.isolation_level = None
            try:
                self.conn.execute('BEGIN IMMEDIATE')
                try:
                    work()
                    self.conn.execute('COMMIT')
                except BaseException:
                    try:
                        self.conn.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                    raise
            finally:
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
