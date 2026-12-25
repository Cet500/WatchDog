"""Process SQLite: one writer, one transaction per poll, and the public views."""
from datetime import datetime, timezone
import sqlite3
import threading

from ..journal import JournalError
from ..lock import WriterLock
from ..storage import connect_database
from .config import PRODUCT_ID, SCHEMA_VERSION
from .sources import (
    ENGINE_RULE, CounterSnapshot, ProcessFact, fold_container, fold_members, process_identity,
)


class ProcessesStorageError(RuntimeError):
    pass


BATCH_LIMIT = 200
_SAMPLES_DUP_SQL = (
    'CREATE INDEX samples_by_subject ON samples(subject_kind, subject_id, slot_start)')
_CGROUP_DUP_SQL = (
    'CREATE INDEX cgroup_io_samples_by_subject '
    'ON cgroup_io_samples(subject_kind, subject_id, slot_start)')
_CONTAINER_OLD_SQL = 'CREATE INDEX instances_by_container ON instances(container_id)'
_CONTAINER_NEW_SQL = (
    'CREATE INDEX instances_by_container ON instances(container_id) '
    'WHERE container_id IS NOT NULL')

_SCHEMA = (
    'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)',
    '''CREATE TABLE instances(
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        identity_key TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        pid INTEGER,
        started_us INTEGER,
        started_label TEXT,
        container_id TEXT,
        observed INTEGER NOT NULL,
        runtime_state TEXT NOT NULL,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        gone_at INTEGER)''',
    '''CREATE TABLE groups(
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        identity_key TEXT NOT NULL UNIQUE,
        rule_id TEXT NOT NULL,
        name TEXT NOT NULL,
        root_pid INTEGER,
        started_us INTEGER,
        started_label TEXT,
        observed INTEGER NOT NULL,
        runtime_state TEXT NOT NULL,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        gone_at INTEGER)''',
    '''CREATE TABLE members(
        group_id INTEGER NOT NULL,
        instance_id INTEGER NOT NULL,
        PRIMARY KEY(group_id, instance_id))''',
    '''CREATE TABLE events(
        id INTEGER PRIMARY KEY,
        subject_kind TEXT NOT NULL,
        subject_id INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        UNIQUE(subject_kind, subject_id, event_type))''',
    '''CREATE TABLE samples(
        id INTEGER PRIMARY KEY,
        subject_kind TEXT NOT NULL,
        subject_id INTEGER NOT NULL,
        slot_start INTEGER NOT NULL,
        interval_seconds INTEGER NOT NULL,
        cpu_percent REAL,
        cpu_state TEXT NOT NULL,
        memory_bytes INTEGER,
        memory_state TEXT NOT NULL,
        read_bytes INTEGER,
        read_state TEXT NOT NULL,
        write_bytes INTEGER,
        write_state TEXT NOT NULL,
        rx_bytes INTEGER,
        rx_state TEXT NOT NULL,
        tx_bytes INTEGER,
        tx_state TEXT NOT NULL,
        coverage TEXT NOT NULL,
        cpu_from INTEGER,
        cpu_to INTEGER,
        disk_from INTEGER,
        disk_to INTEGER,
        net_from INTEGER,
        net_to INTEGER,
        read_from INTEGER,
        read_to INTEGER,
        write_from INTEGER,
        write_to INTEGER,
        rx_from INTEGER,
        rx_to INTEGER,
        tx_from INTEGER,
        tx_to INTEGER,
        UNIQUE(subject_kind, subject_id, slot_start))''',
    '''CREATE TABLE snapshots(
        id INTEGER PRIMARY KEY,
        slot_start INTEGER NOT NULL UNIQUE,
        observed_at INTEGER NOT NULL,
        source_state TEXT NOT NULL)''',
    '''CREATE TABLE snapshot_links(
        snapshot_id INTEGER NOT NULL,
        instance_id INTEGER NOT NULL,
        PRIMARY KEY(snapshot_id, instance_id))''',
    '''CREATE TABLE polls(
        source TEXT NOT NULL,
        slot_start INTEGER NOT NULL,
        observed_at INTEGER NOT NULL,
        state TEXT NOT NULL,
        detail TEXT,
        PRIMARY KEY(source, slot_start))''',
    '''CREATE TABLE process_enumerations(
        source TEXT NOT NULL,
        slot_start INTEGER NOT NULL,
        observed_at INTEGER NOT NULL,
        PRIMARY KEY(source, slot_start))''',
    '''CREATE TABLE process_enumeration_members(
        source TEXT NOT NULL,
        slot_start INTEGER NOT NULL,
        identity_key TEXT NOT NULL,
        PRIMARY KEY(source, slot_start, identity_key))''',
    '''CREATE TABLE counters(
        subject_kind TEXT NOT NULL,
        subject_id INTEGER NOT NULL,
        cpu_seconds REAL,
        cpu_at INTEGER,
        read_bytes INTEGER,
        write_bytes INTEGER,
        rx_bytes INTEGER,
        tx_bytes INTEGER,
        read_at INTEGER,
        write_at INTEGER,
        rx_at INTEGER,
        tx_at INTEGER,
        PRIMARY KEY(subject_kind, subject_id))''',
    'CREATE INDEX events_by_time ON events(observed_at, id)',
    'CREATE INDEX snapshots_by_time ON snapshots(observed_at, id)',
    'CREATE INDEX instances_by_container ON instances(container_id) WHERE container_id IS NOT NULL',
)
_VIEWS = (
    'DROP VIEW IF EXISTS processes_latest_v1',
    'DROP VIEW IF EXISTS processes_events_v1',
    'DROP VIEW IF EXISTS processes_samples_v1',
    'DROP VIEW IF EXISTS processes_census_v1',
    'DROP VIEW IF EXISTS processes_sources_v1',
    'DROP VIEW IF EXISTS processes_presence_v1',
    'DROP VIEW IF EXISTS processes_gaps_v1',
    'DROP VIEW IF EXISTS processes_cgroup_io_v1',
    'DROP VIEW IF EXISTS processes_cgroup_io_status_v1',
    '''CREATE VIEW processes_latest_v1 AS
        SELECT g.kind AS subject_kind, g.id AS subject_id, g.identity_key AS identity_key,
               g.rule_id AS rule_id, g.name AS name, g.runtime_state AS runtime_state,
               g.root_pid AS pid, g.started_label AS started_at, g.observed AS observed,
               strftime('%Y-%m-%dT%H:%M:%SZ', g.last_seen_at, 'unixepoch') AS last_seen_at,
               CASE WHEN g.runtime_state = 'running' THEN s.slot_start ELSE NULL END AS sample_slot,
               CASE WHEN g.runtime_state = 'running' THEN s.cpu_percent ELSE NULL END AS cpu_percent,
               CASE WHEN g.runtime_state = 'running' THEN s.cpu_state ELSE 'unavailable' END AS cpu_state,
               CASE WHEN g.runtime_state = 'running' THEN s.memory_bytes ELSE NULL END AS memory_bytes,
               CASE WHEN g.runtime_state = 'running' THEN s.memory_state ELSE 'unavailable' END AS memory_state,
               CASE WHEN g.runtime_state = 'running' THEN s.read_bytes ELSE NULL END AS read_bytes,
               CASE WHEN g.runtime_state = 'running' THEN s.read_state ELSE 'unavailable' END AS read_state,
               CASE WHEN g.runtime_state = 'running' THEN s.write_bytes ELSE NULL END AS write_bytes,
               CASE WHEN g.runtime_state = 'running' THEN s.write_state ELSE 'unavailable' END AS write_state,
               CASE WHEN g.runtime_state = 'running' THEN s.rx_bytes ELSE NULL END AS rx_bytes,
               CASE WHEN g.runtime_state = 'running' THEN s.rx_state ELSE 'unavailable' END AS rx_state,
               CASE WHEN g.runtime_state = 'running' THEN s.tx_bytes ELSE NULL END AS tx_bytes,
               CASE WHEN g.runtime_state = 'running' THEN s.tx_state ELSE 'unavailable' END AS tx_state,
               CASE WHEN g.runtime_state = 'running' THEN s.coverage ELSE 'unavailable' END AS coverage
        FROM groups g
        LEFT JOIN samples s ON s.id = (
            SELECT id FROM samples
            WHERE subject_kind = g.kind AND subject_id = g.id
            ORDER BY slot_start DESC, id DESC LIMIT 1)
        UNION ALL
        SELECT 'container', i.id, i.identity_key, NULL, i.name, i.runtime_state, i.pid, i.started_label,
               i.observed, strftime('%Y-%m-%dT%H:%M:%SZ', i.last_seen_at, 'unixepoch'),
               CASE WHEN i.runtime_state = 'running' THEN s.slot_start ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.cpu_percent ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.cpu_state ELSE 'unavailable' END,
               CASE WHEN i.runtime_state = 'running' THEN s.memory_bytes ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.memory_state ELSE 'unavailable' END,
               CASE WHEN i.runtime_state = 'running' THEN s.read_bytes ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.read_state ELSE 'unavailable' END,
               CASE WHEN i.runtime_state = 'running' THEN s.write_bytes ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.write_state ELSE 'unavailable' END,
               CASE WHEN i.runtime_state = 'running' THEN s.rx_bytes ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.rx_state ELSE 'unavailable' END,
               CASE WHEN i.runtime_state = 'running' THEN s.tx_bytes ELSE NULL END,
               CASE WHEN i.runtime_state = 'running' THEN s.tx_state ELSE 'unavailable' END,
               CASE WHEN i.runtime_state = 'running' THEN s.coverage ELSE 'unavailable' END
        FROM instances i
        LEFT JOIN samples s ON s.id = (
            SELECT id FROM samples
            WHERE subject_kind = 'container' AND subject_id = i.id
            ORDER BY slot_start DESC, id DESC LIMIT 1)
        WHERE i.kind = 'container' ''',
    '''CREATE VIEW processes_events_v1 AS
        SELECT e.id AS event_id,
               strftime('%Y-%m-%dT%H:%M:%SZ', e.observed_at, 'unixepoch') AS observed_at,
               e.observed_at AS observed_unix,
               e.event_type AS event_type,
               e.subject_kind AS subject_kind,
               e.subject_id AS subject_id,
               COALESCE(i.identity_key, g.identity_key) AS identity_key,
               COALESCE(i.name, g.name) AS name,
               COALESCE(i.pid, g.root_pid) AS pid,
               COALESCE(i.started_label, g.started_label) AS started_at
        FROM events e
        LEFT JOIN instances i
          ON e.subject_kind IN ('process', 'container') AND i.id = e.subject_id
        LEFT JOIN groups g
          ON e.subject_kind IN ('group', 'engine') AND g.id = e.subject_id''',
    '''CREATE VIEW processes_samples_v1 AS
        SELECT s.subject_kind AS subject_kind, s.subject_id AS subject_id,
               COALESCE(i.identity_key, g.identity_key) AS identity_key,
               s.slot_start AS slot_start,
               s.slot_start + s.interval_seconds AS slot_end,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.slot_start, 'unixepoch') AS slot_start_utc,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.slot_start + s.interval_seconds, 'unixepoch') AS slot_end_utc,
               s.cpu_percent AS cpu_percent, s.cpu_state AS cpu_state,
               s.memory_bytes AS memory_bytes, s.memory_state AS memory_state,
               s.read_bytes AS read_bytes, s.read_state AS read_state,
               s.write_bytes AS write_bytes, s.write_state AS write_state,
               s.rx_bytes AS rx_bytes, s.rx_state AS rx_state,
               s.tx_bytes AS tx_bytes, s.tx_state AS tx_state,
               s.coverage AS coverage,
               s.cpu_from AS cpu_from, s.cpu_to AS cpu_to,
               s.disk_from AS disk_from, s.disk_to AS disk_to,
               s.net_from AS net_from, s.net_to AS net_to,
               s.read_from AS read_from, s.read_to AS read_to,
               s.write_from AS write_from, s.write_to AS write_to,
               s.rx_from AS rx_from, s.rx_to AS rx_to,
               s.tx_from AS tx_from, s.tx_to AS tx_to
        FROM samples s
        LEFT JOIN instances i
          ON s.subject_kind IN ('process', 'container') AND i.id = s.subject_id
        LEFT JOIN groups g
          ON s.subject_kind IN ('group', 'engine') AND g.id = s.subject_id''',
    '''CREATE VIEW processes_census_v1 AS
        SELECT s.id AS snapshot_id, s.slot_start AS slot_start,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.observed_at, 'unixepoch') AS observed_at,
               s.observed_at AS observed_unix,
               s.source_state AS source_state,
               i.id AS instance_id, i.identity_key AS identity_key, i.name AS name,
               i.pid AS pid, i.started_label AS started_at
        FROM snapshots s
        LEFT JOIN snapshot_links l ON l.snapshot_id = s.id
        LEFT JOIN instances i ON i.id = l.instance_id''',
    '''CREATE VIEW processes_sources_v1 AS
        SELECT source, slot_start,
               strftime('%Y-%m-%dT%H:%M:%SZ', observed_at, 'unixepoch') AS observed_at,
               observed_at AS observed_unix, state, detail
        FROM polls''',
    '''CREATE VIEW processes_presence_v1 AS
        SELECT i.id AS instance_id, i.identity_key AS identity_key, i.name AS name,
               i.pid AS pid, i.started_label AS started_at,
               strftime('%Y-%m-%dT%H:%M:%SZ', i.last_seen_at, 'unixepoch') AS observed_at,
               i.last_seen_at AS observed_unix
        FROM instances i
        WHERE i.kind = 'process' AND i.observed = 1''',
    '''CREATE VIEW processes_gaps_v1 AS
        SELECT id,
               strftime('%Y-%m-%dT%H:%M:%SZ', started_at, 'unixepoch') AS started_at,
               started_at AS started_unix,
               CASE WHEN ended_at IS NULL THEN NULL
                    ELSE strftime('%Y-%m-%dT%H:%M:%SZ', ended_at, 'unixepoch') END AS ended_at,
               ended_at AS ended_unix,
               reason
        FROM presence_gaps''',
    '''CREATE VIEW processes_cgroup_io_status_v1 AS
        SELECT s.subject_kind AS subject_kind, s.subject_id AS subject_id,
               g.identity_key AS identity_key, g.rule_id AS rule_id, g.name AS name,
               s.slot_start AS slot_start,
               s.slot_start + s.interval_seconds AS slot_end,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.slot_start, 'unixepoch') AS slot_start_utc,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.slot_start + s.interval_seconds, 'unixepoch') AS slot_end_utc,
               s.state AS state, s.detail AS detail, s.inode AS inode,
               s.control_group AS control_group
        FROM cgroup_io_status s
        JOIN groups g ON g.id = s.subject_id AND s.subject_kind = g.kind''',
    '''CREATE VIEW processes_cgroup_io_v1 AS
        SELECT s.subject_kind AS subject_kind, s.subject_id AS subject_id,
               g.identity_key AS identity_key, g.rule_id AS rule_id, g.name AS name,
               s.slot_start AS slot_start,
               s.slot_start + s.interval_seconds AS slot_end,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.slot_start, 'unixepoch') AS slot_start_utc,
               strftime('%Y-%m-%dT%H:%M:%SZ', s.slot_start + s.interval_seconds, 'unixepoch') AS slot_end_utc,
               s.device AS device, s.inode AS inode,
               s.rbytes AS rbytes, s.rbytes_state AS rbytes_state,
               s.rbytes_from AS rbytes_from, s.rbytes_to AS rbytes_to,
               s.wbytes AS wbytes, s.wbytes_state AS wbytes_state,
               s.wbytes_from AS wbytes_from, s.wbytes_to AS wbytes_to,
               s.rios AS rios, s.rios_state AS rios_state,
               s.rios_from AS rios_from, s.rios_to AS rios_to,
               s.wios AS wios, s.wios_state AS wios_state,
               s.wios_from AS wios_from, s.wios_to AS wios_to
        FROM cgroup_io_samples s
        JOIN groups g ON g.id = s.subject_id AND s.subject_kind = g.kind''',
)


class ProcessesStore:
    def __init__(self, config):
        self.config = config
        self.before_commit = None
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
                raise ProcessesStorageError(str(exc)) from None
            self.conn = connect_database(path, check_same_thread=False)
            self._prepare()
        except ProcessesStorageError:
            self.close()
            raise
        except (sqlite3.Error, OSError) as exc:
            self.close()
            raise ProcessesStorageError('cannot open processes database') from exc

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

    def last_slot(self, source):
        with self._write:
            row = self.conn.execute(
                'SELECT MAX(slot_start) AS slot FROM polls WHERE source=?', (source,)).fetchone()
            if row['slot'] is None:
                return None
            return int(row['slot'])

    def last_observed(self, source):
        def work():
            row = self.conn.execute(
                'SELECT MAX(observed_at) AS seen FROM polls WHERE source=?', (source,)).fetchone()
            if row['seen'] is None:
                return None
            return int(row['seen'])
        return self._tx(work)

    def live_processes(self):
        """Processes still marked present. The next subscription walk compares against these."""
        def work():
            rows = self.conn.execute(
                '''SELECT pid, started_us, name FROM instances
                   WHERE kind='process' AND observed=1
                     AND pid IS NOT NULL AND started_us IS NOT NULL''')
            return tuple(
                ProcessFact(int(row['pid']), int(row['started_us']), row['name'] or '')
                for row in rows)
        return self._tx(work)

    def publish_presence(self, observed_at, changes, *, state, detail=None, gap=None, heartbeat=False,
                         outage=None):
        """Record subscription diffs. An unchanged composition does not grow history.

        `outage` is `(failed_at, recovered_at)` for a presence write that could not
        commit. It stays in the source history beside the recovered sample.
        """
        def work():
            if outage is not None:
                failed_at, recovered_at = outage
                self.conn.execute(
                    'INSERT INTO presence_gaps(started_at, ended_at, reason) VALUES(?, ?, ?)',
                    (int(failed_at), int(recovered_at), 'storage_unavailable'))
                slot = self._fresh_slot('presence', int(failed_at))
                self._insert_poll('presence', slot, int(failed_at), 'unavailable', 'storage_unavailable')
            if gap is not None:
                self._write_gap(gap)
            for change in changes:
                if change.action == 'discovered':
                    self._revive_seen({self._touch_process(change.fact, change.observed_at)})
                elif change.action == 'updated':
                    self._touch_process(change.fact, change.observed_at)
                elif change.action == 'absent':
                    self._close_identity(change.fact, change.observed_at)
            if changes or heartbeat or gap is not None or state != 'ok':
                slot = self._fresh_slot('presence', observed_at)
                self._insert_poll('presence', slot, observed_at, state, detail)
            return True
        return self._tx(work)

    def publish_census(self, slot, observed_at, state, processes, detail=None):
        def work():
            if self._slot_taken('census', slot):
                return False
            if state != 'unavailable':
                self._upsert_processes(
                    processes, observed_at, close=state == 'ok', source='census', slot=slot)
                self._insert_snapshot(slot, observed_at, state, processes)
            self._insert_poll('census', slot, observed_at, state, detail)
            return True
        return self._tx(work)

    def publish_tracked(self, slot, observed_at, process_state, poll_state, processes, groups,
                        closed_rules, enabled_rules, track_engine, interval, detail=None,
                        host_enumeration=True, cgroup_io=None):
        def work():
            if self._slot_taken('tracked', slot):
                return False
            if poll_state != 'unavailable' and process_state != 'unavailable':
                self._upsert_processes(
                    processes, observed_at,
                    close=host_enumeration and process_state == 'ok',
                    source='tracked', slot=slot)
                self._upsert_groups(groups, processes, observed_at, slot, interval)
                self._close_groups(closed_rules, {item.identity_key for item in groups}, observed_at)
                self._untrack(enabled_rules, track_engine)
                if self.config.cgroup_io.enabled:
                    self._publish_cgroup_io(groups, cgroup_io or (), observed_at, slot, interval)
            self._insert_poll('tracked', slot, observed_at, poll_state, detail)
            return True
        return self._tx(work)

    def publish_docker(self, slot, observed_at, poll, interval):
        def work():
            if self._slot_taken('docker', slot):
                return False
            if poll.list_complete and poll.state != 'unavailable':
                self._apply_containers(poll.containers, observed_at, slot, interval)
            self._insert_poll('docker', slot, observed_at, poll.state, poll.detail)
            return True
        return self._tx(work)

    def expire(self, now, batch_limit=BATCH_LIMIT):
        if isinstance(batch_limit, bool) or not isinstance(batch_limit, int) or batch_limit < 1:
            raise ProcessesStorageError('batch limit must be positive')

        def work():
            removed = 0
            removed += self._expire_gaps(now, batch_limit)
            removed += self._expire_snapshots(now, batch_limit)
            removed += self._expire_events(now, batch_limit)
            removed += self._expire_samples(now, batch_limit)
            removed += self._expire_cgroup_io(now, batch_limit)
            removed += self._expire_enumerations(now, batch_limit)
            removed += self._expire_polls(now, batch_limit)
            removed += self._expire_subjects(batch_limit)
            return removed
        return self._tx(work)

    def _prepare(self):
        kind = _kind(self.conn)
        if kind == 'empty':
            def create():
                for statement in _SCHEMA:
                    self.conn.execute(statement)
                self.conn.executemany(
                    'INSERT INTO metadata(key, value) VALUES(?, ?)',
                    (
                        ('product_id', PRODUCT_ID),
                        ('schema_version', SCHEMA_VERSION),
                        ('project_id', self.config.project_id),
                        ('host_id', self.config.host_id),
                    ))
            self._tx(create)
        elif kind != 'processes':
            raise ProcessesStorageError(_KIND_MESSAGES[kind])
        meta = dict(self.conn.execute('SELECT key, value FROM metadata'))
        if meta.get('project_id') != self.config.project_id or meta.get('host_id') != self.config.host_id:
            raise ProcessesStorageError('processes database belongs to another project or host')
        self.conn.execute('PRAGMA journal_mode=WAL')
        self._tx(self._ensure_enumerations)
        self._tx(self._ensure_sample_bounds)
        self._tx(self._ensure_gaps)
        self._tx(self._ensure_cgroup_io)
        self._tx(self._ensure_write_layout)
        self._tx(lambda: [self.conn.execute(statement) for statement in _VIEWS])
        self._tx(self._sync_retention)
        self._tx(self._sync_mode)

    def _sync_mode(self):
        self.conn.execute(
            '''INSERT INTO metadata(key, value) VALUES('census_mode', ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
            (self.config.census.mode,))

    def _ensure_gaps(self):
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS presence_gaps(
                id INTEGER PRIMARY KEY,
                started_at INTEGER NOT NULL,
                ended_at INTEGER,
                reason TEXT NOT NULL)''')

    def _ensure_enumerations(self):
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS process_enumerations(
                source TEXT NOT NULL,
                slot_start INTEGER NOT NULL,
                observed_at INTEGER NOT NULL,
                PRIMARY KEY(source, slot_start))''')
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS process_enumeration_members(
                source TEXT NOT NULL,
                slot_start INTEGER NOT NULL,
                identity_key TEXT NOT NULL,
                PRIMARY KEY(source, slot_start, identity_key))''')

    def _ensure_sample_bounds(self):
        present = {row['name'] for row in self.conn.execute('PRAGMA table_info(samples)')}
        for name in (
                'cpu_from', 'cpu_to', 'disk_from', 'disk_to', 'net_from', 'net_to',
                'read_from', 'read_to', 'write_from', 'write_to',
                'rx_from', 'rx_to', 'tx_from', 'tx_to'):
            if name not in present:
                self.conn.execute(f'ALTER TABLE samples ADD COLUMN {name} INTEGER')
        clocks = {row['name'] for row in self.conn.execute('PRAGMA table_info(counters)')}
        for name in ('read_at', 'write_at', 'rx_at', 'tx_at'):
            if name not in clocks:
                self.conn.execute(f'ALTER TABLE counters ADD COLUMN {name} INTEGER')

    def _ensure_cgroup_io(self):
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS cgroup_io_status(
                subject_kind TEXT NOT NULL,
                subject_id INTEGER NOT NULL,
                slot_start INTEGER NOT NULL,
                interval_seconds INTEGER NOT NULL,
                state TEXT NOT NULL,
                detail TEXT,
                inode INTEGER,
                control_group TEXT,
                PRIMARY KEY(subject_kind, subject_id, slot_start))''')
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS cgroup_io_samples(
                id INTEGER PRIMARY KEY,
                subject_kind TEXT NOT NULL,
                subject_id INTEGER NOT NULL,
                slot_start INTEGER NOT NULL,
                interval_seconds INTEGER NOT NULL,
                device TEXT NOT NULL,
                inode INTEGER,
                rbytes INTEGER,
                rbytes_state TEXT NOT NULL,
                wbytes INTEGER,
                wbytes_state TEXT NOT NULL,
                rios INTEGER,
                rios_state TEXT NOT NULL,
                wios INTEGER,
                wios_state TEXT NOT NULL,
                rbytes_from INTEGER,
                rbytes_to INTEGER,
                wbytes_from INTEGER,
                wbytes_to INTEGER,
                rios_from INTEGER,
                rios_to INTEGER,
                wios_from INTEGER,
                wios_to INTEGER,
                UNIQUE(subject_kind, subject_id, slot_start, device))''')
        self.conn.execute(
            '''CREATE TABLE IF NOT EXISTS cgroup_io_counters(
                subject_kind TEXT NOT NULL,
                subject_id INTEGER NOT NULL,
                device TEXT NOT NULL,
                inode INTEGER,
                rbytes INTEGER,
                wbytes INTEGER,
                rios INTEGER,
                wios INTEGER,
                rbytes_at INTEGER,
                wbytes_at INTEGER,
                rios_at INTEGER,
                wios_at INTEGER,
                PRIMARY KEY(subject_kind, subject_id, device))''')
        self._ensure_named_index(
            'cgroup_io_status_by_slot', 'cgroup_io_status',
            'CREATE INDEX cgroup_io_status_by_slot ON cgroup_io_status(slot_start)')

    def _ensure_write_layout(self):
        """Drop only the known duplicate subject indexes; keep one partial container index."""
        self._drop_known_duplicate('samples_by_subject', 'samples', _SAMPLES_DUP_SQL)
        self._drop_known_duplicate(
            'cgroup_io_samples_by_subject', 'cgroup_io_samples', _CGROUP_DUP_SQL)
        row = self._named_index('instances_by_container')
        if row is not None and row['tbl_name'] != 'instances':
            raise ProcessesStorageError('processes index name belongs to another table')
        sql = None if row is None else _schema_sql(row['sql'])
        if sql == _CONTAINER_NEW_SQL:
            return
        if row is not None:
            if sql != _CONTAINER_OLD_SQL and self._index_unique(
                    'instances', 'instances_by_container'):
                raise ProcessesStorageError('processes container index is unique')
            self.conn.execute('DROP INDEX instances_by_container')
        self.conn.execute(_CONTAINER_NEW_SQL)

    def _named_index(self, name):
        return self.conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND name=?",
            (name,)).fetchone()

    def _drop_known_duplicate(self, name, table, expected_sql):
        row = self._named_index(name)
        if row is None or row['tbl_name'] != table:
            return
        if _schema_sql(row['sql']) != expected_sql or self._index_unique(table, name):
            return
        self.conn.execute('DROP INDEX ' + name)

    def _index_unique(self, table, name):
        for item in self.conn.execute('PRAGMA index_list(' + table + ')'):
            if item['name'] == name:
                return int(item['unique']) != 0
        return False

    def _ensure_named_index(self, name, table, statement):
        row = self._named_index(name)
        if row is None:
            self.conn.execute(statement)
            return
        if row['tbl_name'] != table:
            raise ProcessesStorageError('processes index name belongs to another table')

    def _sync_retention(self):
        rows = (
            ('snapshot_retention_seconds', str(self.config.storage.snapshot_retention_seconds)),
            ('event_retention_seconds', str(self.config.storage.event_retention_seconds)),
            ('sample_retention_seconds', str(self.config.storage.sample_retention_seconds)),
        )
        for key, value in rows:
            self.conn.execute(
                'INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, value))

    def _upsert_processes(self, processes, observed_at, *, close, source, slot):
        seen = set()
        for fact in processes:
            seen.add(self._touch_process(fact, observed_at))
        if close:
            self._record_enumeration(source, slot, observed_at, seen)
            self._close_from_enumerations(observed_at)
        if self._has_newer_enumeration(observed_at):
            self._reconcile_keys(seen)
        else:
            self._revive_seen(seen)

    def _touch_process(self, fact, observed_at):
        key = process_identity(self.config.host_id, fact)
        label = _label(fact.started_us)
        row = self.conn.execute(
            'SELECT id, first_seen_at, last_seen_at FROM instances WHERE identity_key=?',
            (key,)).fetchone()
        if row is None:
            cursor = self.conn.execute(
                '''INSERT INTO instances(
                    kind, identity_key, name, pid, started_us, started_label, container_id,
                    observed, runtime_state, first_seen_at, last_seen_at)
                   VALUES('process', ?, ?, ?, ?, ?, NULL, 1, 'present', ?, ?)''',
                (key, fact.name, fact.pid, fact.started_us, label, observed_at, observed_at))
            self._event('process', cursor.lastrowid, 'discovered', observed_at)
            return key
        first = int(row['first_seen_at'])
        last = int(row['last_seen_at'])
        new_first = min(first, observed_at)
        new_last = max(last, observed_at)
        if observed_at >= last:
            self.conn.execute(
                'UPDATE instances SET first_seen_at=?, last_seen_at=?, name=? WHERE id=?',
                (new_first, new_last, fact.name, row['id']))
        else:
            self.conn.execute(
                'UPDATE instances SET first_seen_at=?, last_seen_at=? WHERE id=?',
                (new_first, new_last, row['id']))
        if new_first < first:
            self._event('process', row['id'], 'discovered', new_first)
        return key

    def _record_enumeration(self, source, slot, observed_at, keys):
        self.conn.execute(
            '''INSERT INTO process_enumerations(source, slot_start, observed_at)
               VALUES(?, ?, ?)
               ON CONFLICT(source, slot_start) DO UPDATE SET observed_at=excluded.observed_at''',
            (source, slot, observed_at))
        self.conn.execute(
            'DELETE FROM process_enumeration_members WHERE source=? AND slot_start=?',
            (source, slot))
        self.conn.executemany(
            '''INSERT INTO process_enumeration_members(source, slot_start, identity_key)
               VALUES(?, ?, ?)''',
            [(source, slot, key) for key in keys])

    def _has_newer_enumeration(self, observed_at):
        return self.conn.execute(
            'SELECT 1 FROM process_enumerations WHERE observed_at > ? LIMIT 1',
            (observed_at,)).fetchone() is not None

    def _close_from_enumerations(self, observed_at):
        """Close live processes a complete list missed. One query, not one per saved instance."""
        rows = list(self.conn.execute(
            '''SELECT i.id, i.last_seen_at, i.gone_at, i.runtime_state,
                      (SELECT MIN(e.observed_at) FROM process_enumerations e
                       WHERE e.observed_at > i.last_seen_at
                         AND NOT EXISTS (
                           SELECT 1 FROM process_enumeration_members m
                           WHERE m.source = e.source AND m.slot_start = e.slot_start
                             AND m.identity_key = i.identity_key)) AS gone
               FROM instances i
               WHERE i.kind = 'process' AND i.observed = 1 AND i.last_seen_at < ?''',
            (observed_at,)))
        for row in rows:
            if row['gone'] is not None:
                self._set_process_absent(row, int(row['gone']))

    def _reconcile_keys(self, keys):
        if not keys:
            return
        placeholders = ','.join('?' for _ in keys)
        rows = list(self.conn.execute(
            f'''SELECT id, identity_key, last_seen_at, gone_at, runtime_state
                FROM instances WHERE kind='process' AND identity_key IN ({placeholders})''',
            tuple(keys)))
        for row in rows:
            miss = self.conn.execute(
                '''SELECT MIN(e.observed_at) AS gone
                   FROM process_enumerations e
                   WHERE e.observed_at > ?
                     AND NOT EXISTS (
                       SELECT 1 FROM process_enumeration_members m
                       WHERE m.source = e.source AND m.slot_start = e.slot_start
                         AND m.identity_key = ?)''',
                (int(row['last_seen_at']), row['identity_key'])).fetchone()
            if miss['gone'] is not None:
                self._set_process_absent(row, int(miss['gone']))
            elif row['gone_at'] is not None and int(row['last_seen_at']) >= int(row['gone_at']):
                self._set_process_present(row['id'])

    def _revive_seen(self, keys):
        """A newer sighting clears an absence. Deleting old lists must not do that by itself."""
        if not keys:
            return
        placeholders = ','.join('?' for _ in keys)
        rows = list(self.conn.execute(
            f'''SELECT id FROM instances
                WHERE kind='process' AND identity_key IN ({placeholders})
                  AND gone_at IS NOT NULL AND last_seen_at >= gone_at''',
            tuple(keys)))
        for row in rows:
            self._set_process_present(row['id'])

    def _close_identity(self, fact, observed_at):
        key = process_identity(self.config.host_id, fact)
        row = self.conn.execute(
            '''SELECT id, gone_at, runtime_state, last_seen_at
               FROM instances WHERE identity_key=?''',
            (key,)).fetchone()
        if row is None or row['runtime_state'] == 'absent':
            return
        self._set_process_absent(row, observed_at)

    def _fresh_slot(self, source, slot):
        slot = int(slot)
        while self._slot_taken(source, slot):
            slot += 1
        return slot

    def _write_gap(self, gap):
        started, ended, reason = gap
        if ended is None:
            open_row = self.conn.execute(
                '''SELECT id FROM presence_gaps
                   WHERE ended_at IS NULL AND reason=? ORDER BY id DESC LIMIT 1''',
                (reason,)).fetchone()
            if open_row is None:
                self.conn.execute(
                    'INSERT INTO presence_gaps(started_at, ended_at, reason) VALUES(?, NULL, ?)',
                    (int(started), reason))
            return
        row = self.conn.execute(
            'SELECT id FROM presence_gaps WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1').fetchone()
        if row is None:
            self.conn.execute(
                'INSERT INTO presence_gaps(started_at, ended_at, reason) VALUES(?, ?, ?)',
                (int(started), int(ended), reason))
            return
        self.conn.execute(
            'UPDATE presence_gaps SET ended_at=? WHERE id=?', (int(ended), row['id']))

    def _expire_gaps(self, now, batch):
        cutoff = self._service_cutoff(now)
        rows = list(self.conn.execute(
            '''SELECT id FROM presence_gaps
               WHERE ended_at IS NOT NULL AND ended_at < ?
                 AND NOT EXISTS (
                     SELECT 1 FROM events e
                     WHERE e.observed_at >= presence_gaps.started_at
                       AND e.observed_at <= presence_gaps.ended_at)
               ORDER BY id LIMIT ?''',
            (cutoff, batch)))
        for row in rows:
            self.conn.execute('DELETE FROM presence_gaps WHERE id=?', (row['id'],))
        return len(rows)

    def _set_process_absent(self, row, observed_at):
        if row['runtime_state'] == 'absent' and row['gone_at'] is not None and int(row['gone_at']) == observed_at:
            return
        self.conn.execute(
            '''UPDATE instances
               SET observed=0, runtime_state='absent', gone_at=?
               WHERE id=?''',
            (observed_at, row['id']))
        self._event('process', row['id'], 'absent', observed_at)

    def _set_process_present(self, instance_id):
        self.conn.execute(
            '''UPDATE instances
               SET observed=1, runtime_state='present', gone_at=NULL
               WHERE id=?''',
            (instance_id,))
        self.conn.execute(
            '''DELETE FROM events
               WHERE subject_kind='process' AND subject_id=? AND event_type='absent' ''',
            (instance_id,))

    def _insert_snapshot(self, slot, observed_at, state, processes):
        cursor = self.conn.execute(
            'INSERT INTO snapshots(slot_start, observed_at, source_state) VALUES(?, ?, ?)',
            (slot, observed_at, state))
        snapshot_id = cursor.lastrowid
        for fact in processes:
            key = process_identity(self.config.host_id, fact)
            row = self.conn.execute(
                'SELECT id FROM instances WHERE identity_key=?', (key,)).fetchone()
            if row is not None:
                self.conn.execute(
                    'INSERT OR IGNORE INTO snapshot_links(snapshot_id, instance_id) VALUES(?, ?)',
                    (snapshot_id, row['id']))

    def _upsert_groups(self, groups, processes, observed_at, slot, interval):
        facts = {process_identity(self.config.host_id, fact): fact for fact in processes}
        prepared = []
        for draft in groups:
            label = _label(draft.started_us)
            row = self.conn.execute(
                'SELECT id, last_seen_at FROM groups WHERE identity_key=?', (draft.identity_key,)).fetchone()
            if row is not None and observed_at < int(row['last_seen_at']):
                continue
            if row is None:
                cursor = self.conn.execute(
                    '''INSERT INTO groups(
                        kind, identity_key, rule_id, name, root_pid, started_us, started_label,
                        observed, runtime_state, first_seen_at, last_seen_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, 1, 'running', ?, ?)''',
                    (draft.kind, draft.identity_key, draft.rule_id, draft.name, draft.root_pid,
                     draft.started_us, label, observed_at, observed_at))
                group_id = cursor.lastrowid
                self._event(draft.kind, group_id, 'discovered', observed_at)
            else:
                group_id = row['id']
                self.conn.execute(
                    '''UPDATE groups
                       SET observed=1, runtime_state='running', last_seen_at=?, name=?, root_pid=?
                       WHERE id=?''',
                    (observed_at, draft.name, draft.root_pid, group_id))
            member_ids = []
            members = []
            missing = False
            for key in draft.member_keys:
                fact = facts.get(key)
                instance = self.conn.execute(
                    'SELECT id FROM instances WHERE identity_key=?', (key,)).fetchone()
                if fact is None or instance is None:
                    missing = True
                    continue
                member_ids.append(instance['id'])
                members.append((key, fact))
            self.conn.execute('DELETE FROM members WHERE group_id=?', (group_id,))
            self.conn.executemany(
                'INSERT INTO members(group_id, instance_id) VALUES(?, ?)',
                [(group_id, instance_id) for instance_id in member_ids])
            prepared.append((draft, group_id, members, missing))
        baselines = {}
        for _draft, _group_id, members, _missing in prepared:
            for key, _fact in members:
                if key in baselines:
                    continue
                instance = self.conn.execute(
                    'SELECT id FROM instances WHERE identity_key=?', (key,)).fetchone()
                baselines[key] = self._counter('process', instance['id'])
        saved = {}
        for draft, group_id, members, missing in prepared:
            previous = {key: baselines[key] for key, _fact in members}
            sample, updates = fold_members(
                members, previous, observed_at,
                complete=draft.complete and not missing, require_disk=False, require_network=False)
            self._insert_sample(draft.kind, group_id, slot, interval, sample)
            saved.update(updates)
        for key, snapshot in saved.items():
            instance = self.conn.execute(
                'SELECT id FROM instances WHERE identity_key=?', (key,)).fetchone()
            if instance is not None:
                self._save_counter('process', instance['id'], snapshot)

    def _publish_cgroup_io(self, groups, readings, observed_at, slot, interval):
        from .cgroup_io import fold_cgroup_io, sqlite_integer, systemd_unit_of
        by_key = {item.identity_key: item for item in readings}
        for draft in groups:
            if systemd_unit_of(draft) is None:
                continue
            row = self.conn.execute(
                'SELECT id, kind FROM groups WHERE identity_key=?', (draft.identity_key,)).fetchone()
            if row is None:
                continue
            reading = by_key.get(draft.identity_key)
            if reading is None:
                reading_state, detail, inode, control_group = 'unavailable', 'cgroup_unconfirmed', None, None
                devices = ()
            else:
                reading_state, detail, inode, control_group = (
                    reading.state, reading.detail, reading.inode, reading.control_group)
                devices = reading.devices
            stored_inode = sqlite_integer(inode)
            self.conn.execute(
                '''INSERT OR IGNORE INTO cgroup_io_status(
                    subject_kind, subject_id, slot_start, interval_seconds,
                    state, detail, inode, control_group)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)''',
                (row['kind'], row['id'], slot, interval, reading_state, detail, stored_inode, control_group))
            if reading is None or reading.state != 'ok':
                continue
            previous = self._cgroup_io_counters(row['kind'], row['id'])
            deltas, saved = fold_cgroup_io(previous, reading, observed_at)
            for delta in deltas:
                self.conn.execute(
                    '''INSERT OR IGNORE INTO cgroup_io_samples(
                        subject_kind, subject_id, slot_start, interval_seconds, device, inode,
                        rbytes, rbytes_state, wbytes, wbytes_state, rios, rios_state, wios, wios_state,
                        rbytes_from, rbytes_to, wbytes_from, wbytes_to,
                        rios_from, rios_to, wios_from, wios_to)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (row['kind'], row['id'], slot, interval, delta.device, stored_inode,
                     sqlite_integer(delta.rbytes), delta.rbytes_state,
                     sqlite_integer(delta.wbytes), delta.wbytes_state,
                     sqlite_integer(delta.rios), delta.rios_state,
                     sqlite_integer(delta.wios), delta.wios_state,
                     sqlite_integer(delta.rbytes_from), sqlite_integer(delta.rbytes_to),
                     sqlite_integer(delta.wbytes_from), sqlite_integer(delta.wbytes_to),
                     sqlite_integer(delta.rios_from), sqlite_integer(delta.rios_to),
                     sqlite_integer(delta.wios_from), sqlite_integer(delta.wios_to)))
            current_devices = {item.device for item in devices}
            for device in previous:
                if device not in saved:
                    self.conn.execute(
                        '''DELETE FROM cgroup_io_counters
                           WHERE subject_kind=? AND subject_id=? AND device=?''',
                        (row['kind'], row['id'], device))
            for device, snapshot in saved.items():
                if device not in current_devices:
                    continue
                self.conn.execute(
                    '''INSERT INTO cgroup_io_counters(
                        subject_kind, subject_id, device, inode,
                        rbytes, wbytes, rios, wios, rbytes_at, wbytes_at, rios_at, wios_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(subject_kind, subject_id, device) DO UPDATE SET
                        inode=excluded.inode, rbytes=excluded.rbytes, wbytes=excluded.wbytes,
                        rios=excluded.rios, wios=excluded.wios, rbytes_at=excluded.rbytes_at,
                        wbytes_at=excluded.wbytes_at, rios_at=excluded.rios_at, wios_at=excluded.wios_at''',
                    (row['kind'], row['id'], device, sqlite_integer(snapshot.inode),
                     sqlite_integer(snapshot.rbytes), sqlite_integer(snapshot.wbytes),
                     sqlite_integer(snapshot.rios), sqlite_integer(snapshot.wios),
                     sqlite_integer(snapshot.rbytes_at), sqlite_integer(snapshot.wbytes_at),
                     sqlite_integer(snapshot.rios_at), sqlite_integer(snapshot.wios_at)))

    def _cgroup_io_counters(self, kind, subject_id):
        from .cgroup_io import DeviceBaseline
        rows = self.conn.execute(
            '''SELECT device, inode, rbytes, wbytes, rios, wios,
                      rbytes_at, wbytes_at, rios_at, wios_at
               FROM cgroup_io_counters WHERE subject_kind=? AND subject_id=?''',
            (kind, subject_id))
        return {
            row['device']: DeviceBaseline(
                row['inode'], row['rbytes'], row['wbytes'], row['rios'], row['wios'],
                row['rbytes_at'], row['wbytes_at'], row['rios_at'], row['wios_at'])
            for row in rows
        }

    def _close_groups(self, closed_rules, current_keys, observed_at):
        for rule_id in closed_rules:
            rows = list(self.conn.execute(
                '''SELECT id, identity_key, kind, last_seen_at
                   FROM groups WHERE rule_id=? AND observed=1''', (rule_id,)))
            for row in rows:
                if row['identity_key'] in current_keys or observed_at < int(row['last_seen_at']):
                    continue
                self.conn.execute(
                    '''UPDATE groups
                       SET observed=0, runtime_state='absent', gone_at=?, last_seen_at=?
                       WHERE id=?''',
                    (observed_at, observed_at, row['id']))
                self._event(row['kind'], row['id'], 'absent', observed_at)

    def _untrack(self, enabled_rules, track_engine):
        enabled = set(enabled_rules)
        if track_engine:
            enabled.add(ENGINE_RULE)
        rows = list(self.conn.execute('SELECT id, rule_id FROM groups WHERE observed=1'))
        for row in rows:
            if row['rule_id'] in enabled:
                continue
            self.conn.execute(
                "UPDATE groups SET observed=0, runtime_state='untracked' WHERE id=?", (row['id'],))

    def _apply_containers(self, containers, observed_at, slot, interval):
        seen_ids = set()
        for observation in containers:
            seen_ids.add(observation.container_id)
            existing = list(self.conn.execute(
                "SELECT id, identity_key, started_label, observed, runtime_state, kind FROM instances WHERE kind='container' AND container_id=?",
                (observation.container_id,)))
            key = _container_key(self.config.host_id, observation, existing)
            if observation.started_at:
                for row in existing:
                    if row['identity_key'] != key and row['observed']:
                        self._mark_instance_absent(row, observed_at)
            runtime = 'running' if observation.running else 'exited'
            row = self.conn.execute(
                'SELECT id FROM instances WHERE identity_key=?', (key,)).fetchone()
            label = observation.started_at
            if row is None:
                cursor = self.conn.execute(
                    '''INSERT INTO instances(
                        kind, identity_key, name, pid, started_us, started_label, container_id,
                        observed, runtime_state, first_seen_at, last_seen_at)
                       VALUES('container', ?, ?, NULL, NULL, ?, ?, 1, ?, ?, ?)''',
                    (key, observation.name, label, observation.container_id, runtime, observed_at, observed_at))
                instance_id = cursor.lastrowid
                self._event('container', instance_id, 'discovered', observed_at)
            else:
                instance_id = row['id']
                self.conn.execute(
                    '''UPDATE instances
                       SET observed=1, runtime_state=?, last_seen_at=?, name=?, started_label=COALESCE(?, started_label)
                       WHERE id=?''',
                    (runtime, observed_at, observation.name, label, instance_id))
            if observation.running:
                previous = self._counter('container', instance_id)
                sample = fold_container(previous, observation, observed_at)
                self._insert_sample('container', instance_id, slot, interval, sample)
                self._save_counter('container', instance_id, sample.counters)
        rows = list(self.conn.execute(
            "SELECT id, identity_key, container_id, observed, runtime_state, kind FROM instances WHERE kind='container' AND observed=1"))
        for row in rows:
            if row['container_id'] not in seen_ids:
                self._mark_instance_absent(row, observed_at)

    def _mark_instance_absent(self, row, observed_at):
        self.conn.execute(
            '''UPDATE instances
               SET observed=0, runtime_state='absent', gone_at=?, last_seen_at=?
               WHERE id=?''',
            (observed_at, observed_at, row['id']))
        self._event(row['kind'], row['id'], 'absent', observed_at)

    def _event(self, kind, subject_id, event_type, observed_at):
        row = self.conn.execute(
            '''SELECT id, observed_at FROM events
               WHERE subject_kind=? AND subject_id=? AND event_type=?''',
            (kind, subject_id, event_type)).fetchone()
        if row is None:
            self.conn.execute(
                '''INSERT INTO events(subject_kind, subject_id, event_type, observed_at)
                   VALUES(?, ?, ?, ?)''',
                (kind, subject_id, event_type, observed_at))
            return
        if observed_at < int(row['observed_at']):
            self.conn.execute(
                'UPDATE events SET observed_at=? WHERE id=?', (observed_at, row['id']))

    def _insert_sample(self, kind, subject_id, slot, interval, sample):
        self.conn.execute(
            '''INSERT OR IGNORE INTO samples(
                subject_kind, subject_id, slot_start, interval_seconds,
                cpu_percent, cpu_state, memory_bytes, memory_state,
                read_bytes, read_state, write_bytes, write_state,
                rx_bytes, rx_state, tx_bytes, tx_state, coverage,
                cpu_from, cpu_to, disk_from, disk_to, net_from, net_to,
                read_from, read_to, write_from, write_to, rx_from, rx_to, tx_from, tx_to)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (kind, subject_id, slot, interval, sample.cpu_percent, sample.cpu_state,
             sample.memory_bytes, sample.memory_state, sample.read_bytes, sample.read_state,
             sample.write_bytes, sample.write_state, sample.rx_bytes, sample.rx_state,
             sample.tx_bytes, sample.tx_state, sample.coverage,
             sample.cpu_from, sample.cpu_to, sample.disk_from, sample.disk_to,
             sample.net_from, sample.net_to, sample.read_from, sample.read_to,
             sample.write_from, sample.write_to, sample.rx_from, sample.rx_to,
             sample.tx_from, sample.tx_to))

    def _counter(self, kind, subject_id):
        row = self.conn.execute(
            'SELECT * FROM counters WHERE subject_kind=? AND subject_id=?', (kind, subject_id)).fetchone()
        if row is None:
            return CounterSnapshot()
        return CounterSnapshot(
            row['cpu_seconds'], row['cpu_at'], row['read_bytes'], row['write_bytes'],
            row['rx_bytes'], row['tx_bytes'], row['read_at'], row['write_at'],
            row['rx_at'], row['tx_at'])

    def _save_counter(self, kind, subject_id, snapshot):
        self.conn.execute(
            '''INSERT INTO counters(
                subject_kind, subject_id, cpu_seconds, cpu_at, read_bytes, write_bytes,
                rx_bytes, tx_bytes, read_at, write_at, rx_at, tx_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(subject_kind, subject_id) DO UPDATE SET
                cpu_seconds=excluded.cpu_seconds, cpu_at=excluded.cpu_at,
                read_bytes=excluded.read_bytes, write_bytes=excluded.write_bytes,
                rx_bytes=excluded.rx_bytes, tx_bytes=excluded.tx_bytes,
                read_at=excluded.read_at, write_at=excluded.write_at,
                rx_at=excluded.rx_at, tx_at=excluded.tx_at''',
            (kind, subject_id, snapshot.cpu_seconds, snapshot.cpu_at, snapshot.read_bytes,
             snapshot.write_bytes, snapshot.rx_bytes, snapshot.tx_bytes,
             snapshot.read_at, snapshot.write_at, snapshot.rx_at, snapshot.tx_at))

    def _insert_poll(self, source, slot, observed_at, state, detail):
        self.conn.execute(
            'INSERT INTO polls(source, slot_start, observed_at, state, detail) VALUES(?, ?, ?, ?, ?)',
            (source, slot, observed_at, state, detail))

    def _slot_taken(self, source, slot):
        return self.conn.execute(
            'SELECT 1 FROM polls WHERE source=? AND slot_start=?', (source, slot)).fetchone() is not None

    def _expire_snapshots(self, now, batch):
        cutoff = now - self.config.storage.snapshot_retention_seconds
        rows = list(self.conn.execute(
            'SELECT id FROM snapshots WHERE observed_at < ? ORDER BY id LIMIT ?', (cutoff, batch)))
        for row in rows:
            self.conn.execute('DELETE FROM snapshot_links WHERE snapshot_id=?', (row['id'],))
            self.conn.execute('DELETE FROM snapshots WHERE id=?', (row['id'],))
        return len(rows)

    def _expire_events(self, now, batch):
        cutoff = now - self.config.storage.event_retention_seconds
        rows = list(self.conn.execute(
            'SELECT id FROM events WHERE observed_at < ? ORDER BY id LIMIT ?', (cutoff, batch)))
        for row in rows:
            self.conn.execute('DELETE FROM events WHERE id=?', (row['id'],))
        return len(rows)

    def _expire_samples(self, now, batch):
        cutoff = now - self.config.storage.sample_retention_seconds
        rows = list(self.conn.execute(
            'SELECT id FROM samples WHERE slot_start < ? ORDER BY id LIMIT ?', (cutoff, batch)))
        for row in rows:
            self.conn.execute('DELETE FROM samples WHERE id=?', (row['id'],))
        return len(rows)

    def _expire_cgroup_io(self, now, batch):
        cutoff = now - self.config.storage.sample_retention_seconds
        removed = 0
        samples = list(self.conn.execute(
            'SELECT id FROM cgroup_io_samples WHERE slot_start < ? ORDER BY id LIMIT ?',
            (cutoff, batch)))
        for row in samples:
            self.conn.execute('DELETE FROM cgroup_io_samples WHERE id=?', (row['id'],))
            removed += 1
        status = list(self.conn.execute(
            '''SELECT subject_kind, subject_id, slot_start FROM cgroup_io_status
               WHERE slot_start < ? ORDER BY slot_start, subject_id LIMIT ?''',
            (cutoff, batch)))
        for row in status:
            self.conn.execute(
                '''DELETE FROM cgroup_io_status
                   WHERE subject_kind=? AND subject_id=? AND slot_start=?''',
                (row['subject_kind'], row['subject_id'], row['slot_start']))
            removed += 1
        return removed

    def _service_cutoff(self, now):
        retention = min(
            self.config.storage.snapshot_retention_seconds,
            self.config.storage.event_retention_seconds,
            self.config.storage.sample_retention_seconds)
        return now - retention

    def _expire_enumerations(self, now, batch):
        cutoff = self._service_cutoff(now)
        rows = list(self.conn.execute(
            '''SELECT source, slot_start FROM process_enumerations
               WHERE observed_at < ? ORDER BY observed_at, slot_start LIMIT ?''',
            (cutoff, batch)))
        for row in rows:
            self.conn.execute(
                'DELETE FROM process_enumeration_members WHERE source=? AND slot_start=?',
                (row['source'], row['slot_start']))
            self.conn.execute(
                'DELETE FROM process_enumerations WHERE source=? AND slot_start=?',
                (row['source'], row['slot_start']))
        return len(rows)

    def _expire_polls(self, now, batch):
        """Drop aged poll rows. The newest slot of each source stays, so the cursor does too."""
        cutoff = self._service_cutoff(now)
        rows = list(self.conn.execute(
            '''SELECT source, slot_start FROM polls AS older
               WHERE observed_at < ?
                 AND slot_start < (SELECT MAX(slot_start) FROM polls AS newer WHERE newer.source = older.source)
               ORDER BY observed_at, slot_start LIMIT ?''',
            (cutoff, batch)))
        for row in rows:
            self.conn.execute(
                'DELETE FROM polls WHERE source=? AND slot_start=?',
                (row['source'], row['slot_start']))
        return len(rows)

    def _expire_subjects(self, batch):
        removed = 0
        groups = list(self.conn.execute(
            '''SELECT id FROM groups
               WHERE observed=0
                 AND id NOT IN (SELECT subject_id FROM events WHERE subject_kind IN ('group', 'engine'))
                 AND id NOT IN (SELECT subject_id FROM samples WHERE subject_kind IN ('group', 'engine'))
                 AND id NOT IN (SELECT subject_id FROM cgroup_io_samples WHERE subject_kind IN ('group', 'engine'))
                 AND id NOT IN (SELECT subject_id FROM cgroup_io_status WHERE subject_kind IN ('group', 'engine'))
               ORDER BY id LIMIT ?''', (batch,)))
        for row in groups:
            self.conn.execute('DELETE FROM members WHERE group_id=?', (row['id'],))
            self.conn.execute(
                "DELETE FROM cgroup_io_counters WHERE subject_kind IN ('group', 'engine') AND subject_id=?",
                (row['id'],))
            self.conn.execute('DELETE FROM groups WHERE id=?', (row['id'],))
            removed += 1
        instances = list(self.conn.execute(
            '''SELECT id FROM instances
               WHERE observed=0
                 AND id NOT IN (SELECT instance_id FROM snapshot_links)
                 AND id NOT IN (SELECT subject_id FROM events WHERE subject_kind IN ('process', 'container'))
                 AND id NOT IN (SELECT subject_id FROM samples WHERE subject_kind IN ('process', 'container'))
                 AND id NOT IN (SELECT instance_id FROM members)
               ORDER BY id LIMIT ?''', (batch,)))
        for row in instances:
            self.conn.execute(
                "DELETE FROM counters WHERE subject_kind IN ('process', 'container') AND subject_id=?",
                (row['id'],))
            self.conn.execute('DELETE FROM instances WHERE id=?', (row['id'],))
            removed += 1
        return removed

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
                    result = work()
                    if result is not False and self.before_commit is not None:
                        self.before_commit()
                    self.conn.execute('COMMIT')
                    return result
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
            raise ProcessesStorageError('storage path is a directory')
        try:
            conn = connect_database(path, readonly=True)
        except sqlite3.Error:
            if path.stat().st_size == 0:
                return
            raise ProcessesStorageError('storage path is not a readable SQLite database') from None
        try:
            kind = _kind(conn)
        finally:
            conn.close()
        if kind not in ('empty', 'processes'):
            raise ProcessesStorageError(_KIND_MESSAGES[kind])


_KIND_MESSAGES = {
    'foreign': 'not a processes database',
    'unsupported': 'unsupported processes schema',
}


def _kind(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        return 'empty'
    if 'intervals' in tables or 'windows' in tables or 'metadata' not in tables:
        return 'foreign'
    meta = dict(conn.execute('SELECT key, value FROM metadata'))
    if meta.get('product_id') != PRODUCT_ID:
        return 'foreign'
    if meta.get('schema_version') != SCHEMA_VERSION:
        return 'unsupported'
    return 'processes'


def _schema_sql(sql):
    return ' '.join((sql or '').split()).rstrip(';')


def _label(started_us):
    if started_us is None:
        return None
    seconds, micros = divmod(int(started_us), 1_000_000)
    base = datetime.fromtimestamp(seconds, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
    return f'{base}.{micros:06d}Z'


def _container_key(host_id, observation, existing):
    if observation.started_at:
        return f'container:{host_id}:{observation.container_id}:{observation.started_at}'
    confirmed = [row for row in existing if row['started_label']]
    if len(confirmed) == 1:
        return confirmed[0]['identity_key']
    if len(existing) == 1:
        return existing[0]['identity_key']
    return f'container:{host_id}:{observation.container_id}:unconfirmed'
