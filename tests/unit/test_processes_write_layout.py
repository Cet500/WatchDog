"""Accepted PD checks: Processes unique indexes, reader v1, retention, retry."""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.processes.cgroup_io import CgroupIoReading, DeviceCounters
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.reader import (
    open_reader, read_cgroup_io, read_cgroup_io_status, read_latest, read_samples, read_sources,
)
from watch_dog.processes.sources import GroupDraft, ProcessFact, process_identity
from watch_dog.processes.storage import ProcessesStore

HOST, T0 = 'host-a', 1_704_067_200
KEY = 'group:host-a:app:systemd:app.service:inv1'


def _fact():
    return ProcessFact(5, 10, 'app', '/usr/bin/app', 1, 1, 1.0, 16, 4, 8, True,
                       '0::/system.slice/app.service', 'app.service')


def _draft(member):
    return GroupDraft('app', KEY, 'app.service', 1, member.pid, (process_identity(HOST, member),), True)


def _reading(wbytes):
    return CgroupIoReading(KEY, 'group', 'ok', None, 7, '/system.slice/app.service', (
        DeviceCounters('8:0', 10, wbytes, 1, 2), DeviceCounters('8:1', 1, 4, 1, 1)))


def _plan(conn, sql, args=()):
    return '\n'.join(str(row[3]) for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, args))


def _indexes(conn):
    return {row['name']: row['sql'] for row in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index'")}


def _config(folder, sample_retention=7200):
    path = folder / 'watch-dog-processes.toml'
    path.write_text(
        'project_id = "demo"\nhost_id = "host-a"\n[storage]\npath = "processes.sqlite3"\n'
        f'snapshot_retention_seconds = 600\nevent_retention_seconds = 900\n'
        f'sample_retention_seconds = {sample_retention}\n[docker]\nenabled = false\n'
        '[cgroup_io]\nenabled = true\n[[rules]]\nid = "app"\nsystemd_unit = "app.service"\n',
        encoding='utf-8')
    return load_processes_config(path, platform='linux')


_OLD = '''
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE instances(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, identity_key TEXT NOT NULL UNIQUE,
 name TEXT NOT NULL, pid INTEGER, started_us INTEGER, started_label TEXT, container_id TEXT,
 observed INTEGER NOT NULL, runtime_state TEXT NOT NULL, first_seen_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, gone_at INTEGER);
CREATE TABLE groups(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, identity_key TEXT NOT NULL UNIQUE,
 rule_id TEXT NOT NULL, name TEXT NOT NULL, root_pid INTEGER, started_us INTEGER, started_label TEXT,
 observed INTEGER NOT NULL, runtime_state TEXT NOT NULL, first_seen_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, gone_at INTEGER);
CREATE TABLE members(group_id INTEGER NOT NULL, instance_id INTEGER NOT NULL, PRIMARY KEY(group_id, instance_id));
CREATE TABLE events(id INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL,
 event_type TEXT NOT NULL, observed_at INTEGER NOT NULL, UNIQUE(subject_kind, subject_id, event_type));
CREATE TABLE samples(id INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL,
 slot_start INTEGER NOT NULL, interval_seconds INTEGER NOT NULL, cpu_percent REAL, cpu_state TEXT NOT NULL,
 memory_bytes INTEGER, memory_state TEXT NOT NULL, read_bytes INTEGER, read_state TEXT NOT NULL,
 write_bytes INTEGER, write_state TEXT NOT NULL, rx_bytes INTEGER, rx_state TEXT NOT NULL,
 tx_bytes INTEGER, tx_state TEXT NOT NULL, coverage TEXT NOT NULL, cpu_from INTEGER, cpu_to INTEGER,
 disk_from INTEGER, disk_to INTEGER, net_from INTEGER, net_to INTEGER, read_from INTEGER, read_to INTEGER,
 write_from INTEGER, write_to INTEGER, rx_from INTEGER, rx_to INTEGER, tx_from INTEGER, tx_to INTEGER,
 UNIQUE(subject_kind, subject_id, slot_start));
CREATE TABLE snapshots(id INTEGER PRIMARY KEY, slot_start INTEGER NOT NULL UNIQUE,
 observed_at INTEGER NOT NULL, source_state TEXT NOT NULL);
CREATE TABLE snapshot_links(snapshot_id INTEGER NOT NULL, instance_id INTEGER NOT NULL, PRIMARY KEY(snapshot_id, instance_id));
CREATE TABLE polls(source TEXT NOT NULL, slot_start INTEGER NOT NULL, observed_at INTEGER NOT NULL,
 state TEXT NOT NULL, detail TEXT, PRIMARY KEY(source, slot_start));
CREATE TABLE counters(subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL, cpu_seconds REAL, cpu_at INTEGER,
 read_bytes INTEGER, write_bytes INTEGER, rx_bytes INTEGER, tx_bytes INTEGER, read_at INTEGER, write_at INTEGER,
 rx_at INTEGER, tx_at INTEGER, PRIMARY KEY(subject_kind, subject_id));
CREATE TABLE cgroup_io_status(subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL, slot_start INTEGER NOT NULL,
 interval_seconds INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT, inode INTEGER, control_group TEXT,
 PRIMARY KEY(subject_kind, subject_id, slot_start));
CREATE TABLE cgroup_io_samples(id INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL,
 slot_start INTEGER NOT NULL, interval_seconds INTEGER NOT NULL, device TEXT NOT NULL, inode INTEGER,
 rbytes INTEGER, rbytes_state TEXT NOT NULL, wbytes INTEGER, wbytes_state TEXT NOT NULL,
 rios INTEGER, rios_state TEXT NOT NULL, wios INTEGER, wios_state TEXT NOT NULL,
 rbytes_from INTEGER, rbytes_to INTEGER, wbytes_from INTEGER, wbytes_to INTEGER,
 rios_from INTEGER, rios_to INTEGER, wios_from INTEGER, wios_to INTEGER,
 UNIQUE(subject_kind, subject_id, slot_start, device));
CREATE TABLE cgroup_io_counters(subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL, device TEXT NOT NULL,
 inode INTEGER, rbytes INTEGER, wbytes INTEGER, rios INTEGER, wios INTEGER,
 rbytes_at INTEGER, wbytes_at INTEGER, rios_at INTEGER, wios_at INTEGER, PRIMARY KEY(subject_kind, subject_id, device));
CREATE INDEX events_by_time ON events(observed_at, id);
CREATE INDEX samples_by_subject ON samples(subject_kind, subject_id, slot_start);
CREATE INDEX snapshots_by_time ON snapshots(observed_at, id);
CREATE INDEX instances_by_container ON instances(container_id);
CREATE INDEX cgroup_io_samples_by_subject ON cgroup_io_samples(subject_kind, subject_id, slot_start);
CREATE INDEX cgroup_io_status_by_slot ON cgroup_io_status(slot_start);
INSERT INTO metadata(key, value) VALUES ('product_id','watch-dog-processes'),('schema_version','1'),
 ('project_id','demo'),('host_id','host-a');
INSERT INTO instances(id, kind, identity_key, name, pid, started_us, started_label, container_id, observed,
 runtime_state, first_seen_at, last_seen_at) VALUES
 (1,'process','process:host-a:5:10','app',5,10,'1970-01-01T00:00:00.000010Z',NULL,1,'present',60,60);
INSERT INTO groups(id, kind, identity_key, rule_id, name, root_pid, started_us, started_label, observed,
 runtime_state, first_seen_at, last_seen_at) VALUES
 (1,'group','group:host-a:app:systemd:app.service:inv1','app','app.service',5,10,'1970-01-01T00:00:00.000010Z',1,'running',60,60);
INSERT INTO samples(id, subject_kind, subject_id, slot_start, interval_seconds, cpu_percent, cpu_state,
 memory_bytes, memory_state, read_bytes, read_state, write_bytes, write_state, rx_bytes, rx_state, tx_bytes, tx_state, coverage)
 VALUES (1,'group',1,60,60,1.0,'ok',16,'ok',NULL,'gap',NULL,'gap',NULL,'unavailable',NULL,'unavailable','complete');
INSERT INTO cgroup_io_samples(id, subject_kind, subject_id, slot_start, interval_seconds, device, inode,
 rbytes, rbytes_state, wbytes, wbytes_state, rios, rios_state, wios, wios_state) VALUES
 (1,'group',1,60,60,'8:0',7,NULL,'gap',NULL,'gap',NULL,'gap',NULL,'gap'),
 (2,'group',1,60,60,'8:1',7,NULL,'gap',NULL,'gap',NULL,'gap',NULL,'gap');
INSERT INTO cgroup_io_status(subject_kind, subject_id, slot_start, interval_seconds, state, inode, control_group)
 VALUES ('group',1,60,60,'ok',7,'/system.slice/app.service');
INSERT INTO polls(source, slot_start, observed_at, state) VALUES ('tracked',60,60,'ok');
'''


def _assert_sample_index(test, plan):
    test.assertNotIn('cgroup_io_samples_by_subject', plan, plan)
    test.assertNotIn('SCAN cgroup_io_samples', plan, plan)
    test.assertNotIn('SCAN TABLE cgroup_io_samples', plan, plan)
    test.assertIn('sqlite_autoindex_cgroup_io_samples', plan, plan)
    test.assertNotIn('SEARCH s USING INTEGER PRIMARY KEY', plan, plan)
    test.assertNotIn('SEARCH cgroup_io_samples USING INTEGER PRIMARY KEY', plan, plan)


class WriteLayoutAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self, sample_retention=7200):
        store = ProcessesStore(_config(self.root, sample_retention=sample_retention))
        self.addCleanup(store.close)
        return store

    def publish(self, store, slot, wbytes):
        member = _fact()
        return store.publish_tracked(
            slot, slot, 'ok', 'ok', (member,), (_draft(member),), ('app',), ('app',),
            False, 60, cgroup_io=(_reading(wbytes),))

    def fill(self, store, cycles):
        for index in range(cycles):
            self.publish(store, T0 + index * 60, 20 + index)

    def test_new_layout_drops_duplicate_indexes_and_keeps_unique_keys(self):
        store = self.open()
        names = _indexes(store.conn)
        self.assertNotIn('samples_by_subject', names)
        self.assertNotIn('cgroup_io_samples_by_subject', names)
        self.assertIn('WHERE container_id IS NOT NULL', names['instances_by_container'] or '')
        sql = ' '.join(store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='cgroup_io_samples'"
        ).fetchone()[0].split())
        self.assertIn('id INTEGER PRIMARY KEY', sql)
        self.assertIn('UNIQUE(subject_kind, subject_id, slot_start, device)', sql)
        self.assertEqual(store.conn.execute(
            "SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '1')
        store.close()
        again = _indexes(self.open().conn)
        self.assertNotIn('samples_by_subject', again)
        self.assertNotIn('cgroup_io_samples_by_subject', again)

    def test_old_schema_keeps_public_rows_and_retry_is_idempotent(self):
        db_path = self.root / 'processes.sqlite3'
        raw = sqlite3.connect(db_path)
        raw.executescript(_OLD)
        before_sample = tuple(raw.execute(
            'SELECT id, write_bytes, write_state, slot_start FROM samples').fetchone())
        before_cgroup = [tuple(row) for row in raw.execute(
            'SELECT id, device, wbytes, wbytes_state FROM cgroup_io_samples ORDER BY id')]
        raw.close()
        store = self.open()
        names = _indexes(store.conn)
        self.assertNotIn('samples_by_subject', names)
        self.assertNotIn('cgroup_io_samples_by_subject', names)
        self.assertEqual(tuple(store.conn.execute(
            'SELECT id, write_bytes, write_state, slot_start FROM samples').fetchone()), before_sample)
        self.assertEqual([tuple(row) for row in store.conn.execute(
            'SELECT id, device, wbytes, wbytes_state FROM cgroup_io_samples ORDER BY id')], before_cgroup)
        samples = read_samples(db_path, subject_kind='group', subject_id=1)
        self.assertIsNone(samples[0]['write_bytes'])
        self.assertEqual(samples[0]['write_state'], 'gap')
        cgroup = read_cgroup_io(db_path, subject_kind='group', subject_id=1)
        self.assertEqual([row['device'] for row in cgroup], ['8:0', '8:1'])
        self.assertTrue(all(row['wbytes'] is None and row['wbytes_state'] == 'gap' for row in cgroup))
        self.assertIsNone([row for row in read_latest(db_path) if row['subject_kind'] == 'group'][0]['write_bytes'])
        self.assertEqual(store.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        store.close()
        retry = self.open()
        self.assertNotIn('cgroup_io_samples_by_subject', _indexes(retry.conn))
        self.assertEqual(len(read_cgroup_io(db_path, subject_kind='group', subject_id=1)), 2)
        self.assertEqual(read_sources(db_path, source='tracked')[0]['slot_start'], 60)

    def test_explain_unique_covers_device_and_subject_slot_without_device(self):
        store = self.open()
        self.fill(store, 36)
        path = store.config.storage.path
        group_id = store.conn.execute('SELECT id FROM groups WHERE identity_key=?', (KEY,)).fetchone()['id']
        store.close()
        conn = open_reader(path)
        self.addCleanup(conn.close)
        slot = T0 + 10 * 60
        pk_plan = _plan(conn, 'SELECT device FROM cgroup_io_samples WHERE id=?', (3,))
        device_sql = ('SELECT * FROM cgroup_io_samples WHERE subject_kind=? AND subject_id=? '
                      'AND slot_start=? AND device=?')
        slot_sql = ('SELECT device FROM cgroup_io_samples WHERE subject_kind=? AND subject_id=? '
                    'AND slot_start=? ORDER BY device')
        device_plan = _plan(conn, device_sql, ('group', group_id, slot, '8:0'))
        slot_plan = _plan(conn, slot_sql, ('group', group_id, slot))
        reader_slot = _plan(
            conn, '''SELECT * FROM processes_cgroup_io_v1 WHERE subject_kind=? AND subject_id=?
                     AND slot_start=? ORDER BY subject_kind, subject_id, slot_start, device LIMIT 1000''',
            ('group', group_id, slot))
        reader_window = _plan(
            conn, '''SELECT * FROM processes_cgroup_io_v1 WHERE subject_kind=? AND subject_id=?
                     AND slot_end>? AND slot_start<?
                     ORDER BY subject_kind, subject_id, slot_start, device LIMIT 1000''',
            ('group', group_id, T0, T0 + 36 * 60))
        samples_plan = _plan(
            conn, '''SELECT * FROM processes_samples_v1 WHERE subject_kind=? AND subject_id=?
                     AND slot_end>? AND slot_start<? ORDER BY subject_kind, subject_id, slot_start LIMIT 1000''',
            ('group', group_id, T0, T0 + 36 * 60))
        self.assertIn('INTEGER PRIMARY KEY', pk_plan, pk_plan)
        for plan in (device_plan, slot_plan, reader_slot, reader_window):
            _assert_sample_index(self, plan)
        self.assertNotIn('SCAN samples', samples_plan, samples_plan)
        self.assertNotIn('samples_by_subject', samples_plan, samples_plan)
        self.assertEqual([row['device'] for row in conn.execute(device_sql, ('group', group_id, slot, '8:0'))], ['8:0'])
        self.assertEqual([row['device'] for row in conn.execute(slot_sql, ('group', group_id, slot))], ['8:0', '8:1'])
        window = read_cgroup_io(path, subject_kind='group', subject_id=group_id, start=slot, end=slot + 60)
        self.assertEqual({(row['slot_start'], row['device']) for row in window}, {(slot, '8:0'), (slot, '8:1')})

    def test_public_history_and_retention_survive_reopen(self):
        store = self.open(sample_retention=120)
        self.fill(store, 4)
        path = store.config.storage.path
        before = [row['slot_start'] for row in read_samples(path, subject_kind='group')]
        self.assertEqual(before, [T0, T0 + 60, T0 + 120, T0 + 180])
        self.assertEqual(read_samples(path, subject_kind='group')[0]['write_state'], 'gap')
        self.assertEqual(len(read_cgroup_io(path)), 8)
        store.expire(T0 + 200, batch_limit=20)
        remain = [row['slot_start'] for row in read_samples(path, subject_kind='group')]
        self.assertEqual(remain, [T0 + 120, T0 + 180])
        self.assertEqual(sorted({row['slot_start'] for row in read_cgroup_io(path)}), remain)
        self.assertEqual([row['slot_start'] for row in read_cgroup_io_status(path)], remain)
        self.assertEqual(store.last_slot('tracked'), T0 + 180)
        self.assertEqual(read_sources(path, source='tracked')[-1]['slot_start'], T0 + 180)
        expire_plan = _plan(
            store.conn, 'SELECT id FROM cgroup_io_samples WHERE slot_start < ? ORDER BY id LIMIT ?', (T0, 20))
        self.assertNotIn('cgroup_io_samples_by_subject', expire_plan, expire_plan)
        store.close()
        again = self.open(sample_retention=120)
        self.assertEqual([row['slot_start'] for row in read_samples(path, subject_kind='group')], remain)
        self.assertEqual(again.last_slot('tracked'), T0 + 180)
        self.assertEqual([row['sample_slot'] for row in read_latest(path) if row['subject_kind'] == 'group'], [T0 + 180])


if __name__ == '__main__':
    unittest.main()
