import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from watch_dog.processes.config import RuleSpec, load_processes_config
from watch_dog.processes.docker import ContainerObservation, DockerPoll
from watch_dog.processes.linux_events import bind_process_runs, parse_connector_datagram
from watch_dog.processes.presence import KernelEvent, reconcile
from watch_dog.processes.reader import (
    open_reader, read_census, read_events, read_gaps, read_latest, read_presence, read_samples, read_sources,
)
from watch_dog.processes.sources import GroupDraft, ProcessFact, ProcessList, process_identity
from watch_dog.processes.storage import ProcessesStorageError, ProcessesStore


def fact(pid, started, name='proc', memory=10, cpu=1.0, ppid=1, unit=None):
    return ProcessFact(pid, started, name, '/bin/proc', ppid, 1, cpu, memory, None, None, False, None, unit)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, text=None):
        path = self.root / 'watch-dog-processes.toml'
        path.write_text(text or '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 30
event_retention_seconds = 90
sample_retention_seconds = 90
[docker]
enabled = false
''', encoding='utf-8')
        return load_processes_config(path, platform='linux')

    def open(self, text=None):
        store = ProcessesStore(self.config(text))
        self.addCleanup(store.close)
        return store

    def open_named(self, name):
        folder = self.root / name
        folder.mkdir()
        path = folder / 'watch-dog-processes.toml'
        path.write_text('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[docker]
enabled = false
''', encoding='utf-8')
        store = ProcessesStore(load_processes_config(path, platform='linux'))
        self.addCleanup(store.close)
        return store

    def test_open_reopen_reader_and_reject_foreign_databases(self):
        store = self.open()
        self.assertTrue(store.publish_census(600, 600, 'ok', (fact(1, 100),)))
        store.close()
        again = self.open()
        latest = read_latest(again.config.storage.path)
        self.assertEqual(latest, [])
        census = read_census(again.config.storage.path)
        self.assertEqual(len(census), 1)
        self.assertEqual(census[0]['pid'], 1)
        reader = open_reader(again.config.storage.path)
        self.addCleanup(reader.close)
        with self.assertRaises(sqlite3.OperationalError):
            reader.execute("INSERT INTO metadata(key, value) VALUES('x', 'y')")
        with self.assertRaises(ProcessesStorageError):
            ProcessesStore(self.config())
        self.assertFalse(Path(str(self.root / 'other.sqlite3') + '.lock').exists())
        for name, schema in (
            ('service.sqlite3', 'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL); CREATE TABLE intervals(id INTEGER PRIMARY KEY); INSERT INTO metadata VALUES (\'project_id\', \'test\')'),
            ('metrics.sqlite3', 'CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL); CREATE TABLE windows(metric TEXT); INSERT INTO metadata VALUES (\'product_id\', \'watch-dog-metrics\')'),
            ('foreign.sqlite3', 'CREATE TABLE notes(id INTEGER)'),
        ):
            path = self.root / name
            conn = sqlite3.connect(path)
            conn.executescript(schema)
            conn.commit()
            conn.close()
            text = f'project_id = "demo"\nhost_id = "host-a"\n[storage]\npath = "{name}"\n[docker]\nenabled = false\n'
            with self.assertRaises(ProcessesStorageError):
                ProcessesStore(self.config(text))
            self.assertFalse(Path(str(path) + '.lock').exists())

    def test_same_instance_survives_restart_and_a_reused_pid_is_new(self):
        store = self.open()
        original = fact(14, 100, name='htop')
        self.assertTrue(store.publish_census(600, 600, 'ok', (original,)))
        store.close()
        restarted = self.open()
        self.assertTrue(restarted.publish_census(1200, 1200, 'ok', (original,)))
        events = read_events(restarted.config.storage.path, subject_kind='process')
        self.assertEqual([row['event_type'] for row in events], ['discovered'])
        self.assertTrue(restarted.publish_census(1800, 1800, 'ok', (fact(14, 200, name='htop'),)))
        rows = restarted.conn.execute('SELECT identity_key, observed FROM instances ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['observed'], 0)
        self.assertEqual(rows[1]['observed'], 1)
        events = read_events(restarted.config.storage.path, subject_kind='process')
        self.assertEqual(sorted(row['event_type'] for row in events), ['absent', 'discovered', 'discovered'])
        absent = next(row for row in events if row['event_type'] == 'absent')
        self.assertEqual(absent['pid'], 14)
        self.assertEqual(absent['observed_unix'], 1800)
        reused = [row for row in events if row['observed_unix'] == 1800 and row['event_type'] == 'discovered']
        self.assertEqual(len(reused), 1)
        self.assertNotEqual(reused[0]['started_at'], absent['started_at'])

    def test_partial_and_unavailable_polls_do_not_invent_absence(self):
        store = self.open()
        first, second = fact(1, 10), fact(2, 20)
        store.publish_census(600, 600, 'ok', (first, second))
        store.publish_census(1200, 1200, 'partial', (first,))
        still = store.conn.execute('SELECT COUNT(*) FROM instances WHERE observed=1').fetchone()[0]
        self.assertEqual(still, 2)
        self.assertFalse(any(row['event_type'] == 'absent' for row in read_events(store.config.storage.path)))
        store.publish_census(1800, 1800, 'unavailable', ())
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM instances WHERE observed=1').fetchone()[0], 2)
        sources = read_sources(store.config.storage.path, source='census')
        self.assertEqual([row['state'] for row in sources], ['ok', 'partial', 'unavailable'])
        census = read_census(store.config.storage.path, start=1800, end=1801)
        self.assertEqual(census, [])

    def test_republish_rollback_and_skipped_slots_leave_one_consistent_state(self):
        store = self.open()
        seen = (fact(1, 10, cpu=1.0, memory=5),)
        self.assertTrue(store.publish_census(600, 600, 'ok', seen))
        self.assertFalse(store.publish_census(600, 600, 'ok', seen))
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0], 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], 1)
        store.before_commit = lambda: (_ for _ in ()).throw(RuntimeError('interrupted'))
        with self.assertRaises(RuntimeError):
            store.publish_census(1200, 1200, 'ok', (fact(2, 20),))
        store.before_commit = None
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0], 1)
        self.assertIsNone(store.conn.execute("SELECT id FROM instances WHERE pid=2").fetchone())
        self.assertTrue(store.publish_census(1800, 1800, 'ok', seen))
        slots = [row['slot_start'] for row in read_census(store.config.storage.path)]
        self.assertEqual(slots, [600, 1800])

    def test_group_worker_change_and_disabled_rule(self):
        store = self.open()
        root = fact(10, 1, name='worker', cpu=1.0, memory=30)
        child = fact(11, 2, name='worker', cpu=2.0, memory=40, ppid=10)
        key = 'group:host-a:app:root:10:1'
        members = (process_identity('host-a', root), process_identity('host-a', child))
        draft = GroupDraft('app', key, 'worker', 1, 10, members, True)
        store.publish_tracked(
            60, 60, 'ok', 'ok', (root, child), (draft,), ('app',), ('app',), False, 60)
        replacement = fact(12, 3, name='worker', cpu=3.0, memory=50, ppid=10)
        changed = GroupDraft(
            'app', key, 'worker', 1, 10,
            (process_identity('host-a', root), process_identity('host-a', replacement)), True)
        store.publish_tracked(
            120, 120, 'ok', 'ok', (root, replacement), (changed,), ('app',), ('app',), False, 60)
        groups = store.conn.execute('SELECT identity_key, observed FROM groups').fetchall()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['observed'], 1)
        absent = [row for row in read_events(store.config.storage.path, subject_kind='process') if row['event_type'] == 'absent']
        self.assertEqual(len(absent), 1)
        self.assertEqual(absent[0]['pid'], 11)
        group_events = [row['event_type'] for row in read_events(store.config.storage.path, subject_kind='group')]
        self.assertEqual(group_events, ['discovered'])
        store.publish_tracked(180, 180, 'ok', 'ok', (root, replacement), (changed,), ('app',), (), False, 60)
        state = store.conn.execute('SELECT runtime_state, observed FROM groups').fetchone()
        self.assertEqual(state['runtime_state'], 'untracked')
        self.assertEqual(state['observed'], 0)
        self.assertEqual(
            [row['event_type'] for row in read_events(store.config.storage.path, subject_kind='group')],
            ['discovered'])

    def test_service_restart_closes_only_the_old_run(self):
        store = self.open()
        worker = fact(5, 10, name='nginx', unit='nginx.service')
        first = GroupDraft('nginx', 'group:host-a:nginx:systemd:nginx.service:500', 'nginx.service', 500, 5,
                           (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (first,), ('nginx',), ('nginx',), False, 60)
        restarted = GroupDraft('nginx', 'group:host-a:nginx:systemd:nginx.service:900', 'nginx.service', 900, 8,
                               (process_identity('host-a', fact(8, 13, unit='nginx.service')),), True)
        store.publish_tracked(
            120, 120, 'ok', 'ok', (fact(8, 13, name='nginx', unit='nginx.service'),),
            (restarted,), ('nginx',), ('nginx',), False, 60)
        rows = store.conn.execute('SELECT identity_key, observed, runtime_state FROM groups ORDER BY id').fetchall()
        self.assertEqual(rows[0]['observed'], 0)
        self.assertEqual(rows[0]['runtime_state'], 'absent')
        self.assertEqual(rows[1]['observed'], 1)
        self.assertEqual(rows[1]['runtime_state'], 'running')

    def test_observation_time_outranks_commit_order(self):
        alive = fact(2, 50, name='B')
        other = fact(1, 10, name='A')
        for index, new_first in enumerate((True, False)):
            store = self.open_named(f'newer-sighting-{index}')
            newer = lambda store=store: store.publish_census(600, 600, 'ok', (other, alive))
            older = lambda store=store: store.publish_tracked(
                540, 540, 'ok', 'ok', (other,), (), (), (), False, 60)
            (newer if new_first else older)()
            (older if new_first else newer)()
            row = store.conn.execute(
                "SELECT observed, runtime_state, first_seen_at, last_seen_at FROM instances WHERE pid=2").fetchone()
            self.assertEqual(row['observed'], 1)
            self.assertEqual(row['runtime_state'], 'present')
            self.assertEqual(row['last_seen_at'], 600)
            events = [item for item in read_events(store.config.storage.path, subject_kind='process') if item['pid'] == 2]
            self.assertEqual([item['event_type'] for item in events], ['discovered'])
            self.assertEqual(events[0]['observed_unix'], 600)
        for index, new_first in enumerate((True, False)):
            store = self.open_named(f'newer-miss-{index}')
            newer = lambda store=store: store.publish_tracked(
                600, 600, 'ok', 'ok', (other,), (), (), (), False, 60)
            older = lambda store=store: store.publish_census(540, 540, 'ok', (other, alive))
            (newer if new_first else older)()
            (older if new_first else newer)()
            row = store.conn.execute(
                "SELECT observed, runtime_state, first_seen_at, gone_at FROM instances WHERE pid=2").fetchone()
            self.assertEqual(row['observed'], 0)
            self.assertEqual(row['runtime_state'], 'absent')
            self.assertEqual(row['first_seen_at'], 540)
            self.assertEqual(row['gone_at'], 600)
            events = [item for item in read_events(store.config.storage.path, subject_kind='process') if item['pid'] == 2]
            self.assertEqual(
                [(item['event_type'], item['observed_unix']) for item in events],
                [('discovered', 540), ('absent', 600)])

    def test_two_groups_share_one_counter_baseline(self):
        store = self.open_named('shared-counter')
        member = fact(4, 1, name='dockerd', cpu=10.0, memory=100)
        key = process_identity('host-a', member)
        engine = GroupDraft(
            'docker-engine', 'group:host-a:docker-engine:root:4:1', 'dockerd', 1, 4, (key,), True, 'engine')
        custom = GroupDraft('docker', 'group:host-a:docker:root:4:1', 'dockerd', 1, 4, (key,), True)
        groups = (engine, custom)
        store.publish_tracked(
            60, 100, 'ok', 'ok', (member,), groups, ('docker', 'docker-engine'), ('docker',), True, 60)
        later = fact(4, 1, name='dockerd', cpu=15.0, memory=100)
        store.publish_tracked(
            120, 200, 'ok', 'ok', (later,), groups, ('docker', 'docker-engine'), ('docker',), True, 60)
        rows = store.conn.execute(
            "SELECT subject_kind, cpu_percent, cpu_state FROM samples WHERE slot_start=120 ORDER BY subject_kind").fetchall()
        self.assertEqual([row['subject_kind'] for row in rows], ['engine', 'group'])
        for row in rows:
            self.assertEqual(row['cpu_state'], 'ok')
            self.assertAlmostEqual(row['cpu_percent'], 5.0)

    def test_docker_stop_delete_restart_and_access_denial(self):
        store = self.open()
        started = '2026-11-23T01:00:00.000000000Z'
        running = ContainerObservation('abc', 'web', started, True, 1.0, 100, 10, 10, 4, 5)
        poll = DockerPoll('ok', (running,), None, True)
        self.assertTrue(store.publish_docker(30, 30, poll, 30))
        stopped = ContainerObservation('abc', 'web', started, False)
        store.publish_docker(60, 60, DockerPoll('ok', (stopped,), None, True), 30)
        latest = read_latest(store.config.storage.path)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]['runtime_state'], 'exited')
        self.assertIsNone(latest[0]['cpu_percent'])
        self.assertEqual(latest[0]['cpu_state'], 'unavailable')
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM instances').fetchone()[0], 1)
        samples = read_samples(store.config.storage.path, subject_kind='container')
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]['cpu_state'], 'gap')
        self.assertEqual(samples[0]['memory_bytes'], 100)
        store.publish_docker(90, 90, DockerPoll('unavailable', (), 'access_denied', False), 30)
        self.assertEqual(read_latest(store.config.storage.path)[0]['runtime_state'], 'exited')
        denial = read_sources(store.config.storage.path, source='docker')[-1]
        self.assertEqual(denial['state'], 'unavailable')
        self.assertEqual(denial['detail'], 'access_denied')
        restarted = ContainerObservation('abc', 'web', '2026-11-23T01:02:00.000000000Z', True, 2.0, 80, 12, 12, 6, 6)
        store.publish_docker(120, 120, DockerPoll('ok', (restarted,), None, True), 30)
        identities = store.conn.execute(
            "SELECT identity_key, observed, runtime_state FROM instances ORDER BY id").fetchall()
        self.assertEqual(len(identities), 2)
        self.assertEqual(identities[0]['runtime_state'], 'absent')
        self.assertEqual(identities[1]['runtime_state'], 'running')
        store.publish_docker(150, 150, DockerPoll('ok', (), None, True), 30)
        self.assertEqual(store.conn.execute(
            "SELECT runtime_state FROM instances WHERE observed=1").fetchone(), None)
        self.assertFalse(store.publish_docker(150, 151, DockerPoll('ok', (), None, True), 30))
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM polls WHERE source="docker"').fetchone()[0], 5)

    def test_retention_is_separate_batched_and_keeps_linked_instances(self):
        text = '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 10
event_retention_seconds = 1000
sample_retention_seconds = 1000
[docker]
enabled = false
'''
        store = self.open(text)
        for index in range(5):
            store.publish_census(index, index, 'ok', (fact(1, 100),))
        removed = store.expire(20, batch_limit=2)
        self.assertEqual(removed, 6)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM process_enumerations').fetchone()[0], 3)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM polls').fetchone()[0], 3)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0], 3)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM snapshot_links').fetchone()[0], 3)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM instances').fetchone()[0], 1)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], 1)
        store.expire(100, batch_limit=10)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM snapshot_links').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM instances').fetchone()[0], 1)
        store.publish_census(200, 200, 'ok', ())
        store.expire(200, batch_limit=10)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], 2)
        long = '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 10
event_retention_seconds = 10
sample_retention_seconds = 10
[docker]
enabled = false
'''
        store.close()
        store = self.open(long)
        store.expire(10_000, batch_limit=10)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM instances').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM process_enumerations').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM process_enumeration_members').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM polls').fetchone()[0], 1)
        self.assertEqual(store.last_slot('census'), 200)

    def test_service_lists_expire_without_reviving_a_process_or_losing_the_cursor(self):
        text = '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 10
event_retention_seconds = 1000
sample_retention_seconds = 1000
[docker]
enabled = false
'''
        store = self.open_named('service-retention')
        store.close()
        path = self.root / 'service-retention' / 'watch-dog-processes.toml'
        path.write_text(text, encoding='utf-8')
        store = ProcessesStore(load_processes_config(path, platform='linux'))
        self.addCleanup(store.close)
        seen = fact(7, 70, name='B')
        store.publish_census(100, 100, 'ok', (seen,))
        store.publish_census(200, 200, 'ok', ())
        self.assertEqual(store.last_slot('census'), 200)
        self.assertEqual(store.conn.execute(
            "SELECT runtime_state FROM instances WHERE pid=7").fetchone()['runtime_state'], 'absent')
        for _ in range(3):
            store.expire(500, batch_limit=10)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM process_enumerations').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM process_enumeration_members').fetchone()[0], 0)
        self.assertEqual(store.conn.execute('SELECT COUNT(*) FROM polls').fetchone()[0], 1)
        self.assertEqual(store.last_slot('census'), 200)
        self.assertEqual(store.conn.execute(
            "SELECT runtime_state, observed FROM instances WHERE pid=7").fetchone()['runtime_state'], 'absent')
        store.publish_census(300, 300, 'ok', (fact(8, 80, name='C'),))
        row = store.conn.execute(
            "SELECT runtime_state, observed FROM instances WHERE pid=7").fetchone()
        self.assertEqual(row['runtime_state'], 'absent')
        self.assertEqual(row['observed'], 0)
        self.assertEqual(store.last_slot('census'), 300)

    def test_a_counter_delta_keeps_its_own_interval_after_a_skip_and_a_period_change(self):
        store = self.open_named('delta-interval')
        started = '2026-11-23T01:00:00.000000000Z'
        first = ContainerObservation('abc', 'web', started, True, 1.0, 10, 10, 5, 7, 8)
        store.publish_docker(12000, 12000, DockerPoll('ok', (first,), None, True), 60)
        store.publish_docker(12060, 12060, DockerPoll('unavailable', (), 'unreachable', False), 60)
        second = ContainerObservation('abc', 'web', started, True, 1.5, 10, 1210, 5, 7, 11)
        store.publish_docker(12120, 12120, DockerPoll('ok', (second,), None, True), 60)
        row = read_samples(store.config.storage.path, subject_kind='container')[-1]
        self.assertEqual(row['read_bytes'], 1200)
        self.assertEqual(row['read_state'], 'ok')
        self.assertEqual(row['write_bytes'], 0)
        self.assertEqual(row['write_state'], 'ok')
        self.assertEqual(row['rx_bytes'], 0)
        self.assertEqual(row['tx_bytes'], 3)
        self.assertEqual((row['disk_from'], row['disk_to']), (12000, 12120))
        self.assertEqual((row['net_from'], row['net_to']), (12000, 12120))
        self.assertEqual((row['cpu_from'], row['cpu_to']), (12000, 12120))
        self.assertAlmostEqual(row['cpu_percent'], 0.5 / 120 * 100)
        self.assertNotEqual((row['slot_start'], row['slot_end']), (row['disk_from'], row['disk_to']))
        third = ContainerObservation('abc', 'web', started, True, 2.0, 10, 1210, 9, 8, 11)
        store.publish_docker(12150, 12150, DockerPoll('ok', (third,), None, True), 120)
        changed = read_samples(store.config.storage.path, subject_kind='container')[-1]
        self.assertEqual((changed['disk_from'], changed['disk_to']), (12120, 12150))
        self.assertEqual(changed['read_bytes'], 0)
        self.assertEqual(changed['write_bytes'], 4)
        self.assertEqual(changed['rx_bytes'], 1)
        self.assertEqual(changed['tx_bytes'], 0)
        self.assertEqual((changed['cpu_from'], changed['cpu_to']), (12120, 12150))
        self.assertEqual(changed['slot_end'] - changed['slot_start'], 120)
        self.assertEqual(changed['disk_to'] - changed['disk_from'], 30)

    def test_a_skipped_direction_keeps_its_own_baseline(self):
        store = self.open_named('direction-baseline')
        started = '2026-11-23T01:00:00.000000000Z'

        def container(container_id, read, write, rx, tx):
            return ContainerObservation(container_id, container_id, started, True, 1.0, 10, read, write, rx, tx)

        store.publish_docker(12210, 12210, DockerPoll('ok', (
            container('drop-read', 100, 100, 100, 100),
            container('drop-write', 100, 100, 100, 100),
        ), None, True), 30)
        store.publish_docker(12240, 12240, DockerPoll('ok', (
            container('drop-read', None, 120, None, 120),
            container('drop-write', 120, None, 120, None),
        ), None, True), 30)
        store.publish_docker(12270, 12270, DockerPoll('ok', (
            container('drop-read', 170, 140, 170, 140),
            container('drop-write', 140, 170, 140, 170),
        ), None, True), 30)
        rows = read_samples(store.config.storage.path, subject_kind='container')
        by_name = {}
        for row in rows:
            name = store.conn.execute(
                'SELECT name FROM instances WHERE id=?', (row['subject_id'],)).fetchone()['name']
            by_name.setdefault(name, []).append(row)
        dropped_read = by_name['drop-read'][-1]
        self.assertEqual(dropped_read['read_bytes'], 70)
        self.assertEqual(dropped_read['read_state'], 'ok')
        self.assertEqual((dropped_read['read_from'], dropped_read['read_to']), (12210, 12270))
        self.assertEqual(dropped_read['write_bytes'], 20)
        self.assertEqual((dropped_read['write_from'], dropped_read['write_to']), (12240, 12270))
        self.assertEqual(dropped_read['rx_bytes'], 70)
        self.assertEqual((dropped_read['rx_from'], dropped_read['rx_to']), (12210, 12270))
        self.assertEqual(dropped_read['tx_bytes'], 20)
        self.assertEqual((dropped_read['tx_from'], dropped_read['tx_to']), (12240, 12270))
        self.assertIsNone(dropped_read['disk_from'])
        self.assertIsNone(dropped_read['net_from'])
        dropped_write = by_name['drop-write'][-1]
        self.assertEqual(dropped_write['read_bytes'], 20)
        self.assertEqual((dropped_write['read_from'], dropped_write['read_to']), (12240, 12270))
        self.assertEqual(dropped_write['write_bytes'], 70)
        self.assertEqual((dropped_write['write_from'], dropped_write['write_to']), (12210, 12270))
        self.assertEqual(dropped_write['rx_bytes'], 20)
        self.assertEqual((dropped_write['rx_from'], dropped_write['rx_to']), (12240, 12270))
        self.assertEqual(dropped_write['tx_bytes'], 70)
        self.assertEqual((dropped_write['tx_from'], dropped_write['tx_to']), (12210, 12270))
        self.assertIsNone(dropped_write['disk_from'])
        self.assertIsNone(dropped_write['net_from'])
        write_only = by_name['drop-read'][-2]
        self.assertEqual(write_only['read_state'], 'unavailable')
        self.assertIsNone(write_only['read_from'])
        self.assertEqual(write_only['write_bytes'], 20)
        self.assertEqual(write_only['write_state'], 'ok')
        self.assertEqual((write_only['write_from'], write_only['write_to']), (12210, 12240))
        self.assertEqual(write_only['rx_state'], 'unavailable')
        self.assertIsNone(write_only['rx_from'])
        self.assertEqual(write_only['tx_bytes'], 20)
        self.assertEqual((write_only['tx_from'], write_only['tx_to']), (12210, 12240))
        self.assertIsNone(write_only['disk_from'])
        self.assertIsNone(write_only['disk_to'])
        self.assertIsNone(write_only['net_from'])
        self.assertIsNone(write_only['net_to'])
        read_only = by_name['drop-write'][-2]
        self.assertEqual(read_only['write_state'], 'unavailable')
        self.assertIsNone(read_only['write_from'])
        self.assertEqual(read_only['read_bytes'], 20)
        self.assertEqual((read_only['read_from'], read_only['read_to']), (12210, 12240))
        self.assertEqual(read_only['tx_state'], 'unavailable')
        self.assertIsNone(read_only['tx_from'])
        self.assertEqual(read_only['rx_bytes'], 20)
        self.assertEqual((read_only['rx_from'], read_only['rx_to']), (12210, 12240))
        self.assertIsNone(read_only['disk_from'])
        self.assertIsNone(read_only['disk_to'])
        self.assertIsNone(read_only['net_from'])
        self.assertIsNone(read_only['net_to'])

    def test_reader_limits_and_empty_ranges(self):
        store = self.open()
        store.publish_census(600, 600, 'ok', ())
        self.assertEqual(read_census(store.config.storage.path, start=600, end=600), [])
        self.assertEqual(read_events(store.config.storage.path, start=10, end=5), [])
        with self.assertRaises(ValueError):
            read_latest(store.config.storage.path, limit=0)
        with self.assertRaises(ValueError):
            read_samples(store.config.storage.path, limit=10001)
        self.assertEqual(len(read_census(store.config.storage.path, limit=1)), 1)

    def test_subscription_keeps_history_stable_until_the_composition_changes(self):
        store = self.open('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 30
event_retention_seconds = 90
sample_retention_seconds = 90
[census]
mode = "subscriber"
[docker]
enabled = false
''')
        facts = tuple(fact(pid, 1_000 + pid, name=f'p{pid}') for pid in range(1, 121))
        path = store.config.storage.path
        first = reconcile((), ProcessList('ok', facts, True), (), 1_000)
        store.publish_presence(1_000, first.changes, state='ok', heartbeat=True)
        before = _history_counts(path)
        self.assertEqual(before['instances'], 120)
        self.assertEqual(before['events'], 120)
        self.assertEqual(before['snapshots'], 0)
        second = reconcile(first.facts, ProcessList('ok', facts, True), (), 1_100)
        self.assertEqual(second.changes, ())
        store.publish_presence(1_100, second.changes, state='ok', heartbeat=True)
        self.assertEqual(_history_counts(path), before)
        changed = facts[1:] + (fact(200, 2_000, name='new-a'), fact(201, 2_001, name='new-b'))
        third = reconcile(first.facts, ProcessList('ok', changed, True), (), 1_200)
        self.assertEqual(sorted(item.action for item in third.changes), ['absent', 'discovered', 'discovered'])
        store.publish_presence(1_200, third.changes, state='ok', heartbeat=True)
        after = _history_counts(path)
        self.assertEqual(after['events'], 123)
        self.assertEqual(after['snapshots'], 0)
        self.assertEqual(len(read_presence(path)), 121)
        self.assertEqual(read_events(path, limit=10000)[0]['event_type'], 'discovered')
        store.publish_presence(1_300, (), state='partial', detail='event_loss', gap=(1_250, None, 'event_loss'), heartbeat=True)
        store.expire(1_000_000)
        self.assertEqual(len(read_presence(path)), 121)
        gaps = read_gaps(path)
        self.assertEqual(len(gaps), 1)
        self.assertIsNone(gaps[0]['ended_unix'])
        store.close()
        toml = self.root / 'watch-dog-processes.toml'
        toml.write_text(toml.read_text(encoding='utf-8').replace('mode = "subscriber"', 'mode = "scanner"'), encoding='utf-8')
        again = ProcessesStore(load_processes_config(toml, platform='linux'))
        self.addCleanup(again.close)
        self.assertEqual(len(read_presence(path)), 121)
        self.assertEqual(len(read_gaps(path)), 1)

    def test_replaying_one_short_run_does_not_add_events(self):
        store = self.open('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[census]
mode = "subscriber"
[docker]
enabled = false
''')
        path = store.config.storage.path
        run = reconcile((), None, (
            KernelEvent('start', 9, 90, 9, 'true', '/bin/true', at=80),
            KernelEvent('exit', 9, 90, 9, at=81),
        ), 82)
        store.publish_presence(82, run.changes, state='ok', heartbeat=True)
        store.publish_presence(83, run.changes, state='ok', heartbeat=True)
        events = read_events(path, limit=100)
        self.assertEqual([row['event_type'] for row in events], ['discovered', 'absent'])
        self.assertEqual(read_presence(path), [])

    def test_a_confirmed_exit_closes_only_the_old_instance_of_a_pid(self):
        store = self.open('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[census]
mode = "subscriber"
[docker]
enabled = false
''')
        path = store.config.storage.path
        old = fact(111, 1_000_000, 'old')
        new = fact(111, 2_000_000, 'new')
        opened = reconcile((), ProcessList('ok', (old, new), True), (), 10)
        store.publish_presence(10, opened.changes, state='ok', heartbeat=True)
        closed = reconcile(
            opened.facts, None, (KernelEvent('exit', 111, 1_000_000, 111, at=20),), 21)
        store.publish_presence(21, closed.changes, state='ok', heartbeat=True)
        again = reconcile(closed.facts, None, (KernelEvent('exit', 111, 1_000_000, 111, at=22),), 23)
        store.publish_presence(23, again.changes, state='ok', heartbeat=True)
        self.assertEqual({row['name'] for row in read_presence(path)}, {'new'})
        events = [(row['name'], row['event_type']) for row in read_events(path, limit=100)]
        self.assertEqual(events.count(('old', 'absent')), 1)
        self.assertEqual(events.count(('new', 'absent')), 0)

    def test_packets_of_one_reused_pid_keep_their_own_times_in_sqlite(self):
        store = self.open('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[census]
mode = "subscriber"
[docker]
enabled = false
''')
        pid, start_a, start_b = 111, 1_000_000, 2_000_000
        sequence = (
            (1, struct.pack('=iiii', 1, 1, pid, pid), start_a, None),
            (2, struct.pack('=ii', pid, pid), 1_100_000, None),
            (1, struct.pack('=iiii', 1, 1, pid, pid), start_b, start_b),
            (0x80000000, struct.pack('=iiII', pid, pid, 0, 0), 1_900_000, start_b),
            (0x80000000, struct.pack('=iiII', pid, pid, 0, 0), 2_200_000, start_b),
        )
        runs = {}
        current = ()
        for what, payload, event_us, started in sequence:
            packet = _connector_packet(what, payload, event_us * 1000)
            parsed = parse_connector_datagram(
                packet, lambda *_args, started=started: (started, 'proc', None, None), boot=0)[0]
            bound = bind_process_runs((parsed,), runs)
            result = reconcile(current, None, bound, 3)
            if result.changes:
                store.publish_presence(3, result.changes, state='ok' if result.complete else 'partial',
                                       detail=result.detail, heartbeat=True)
            current = result.facts
        rows = store.conn.execute(
            '''SELECT i.started_us, i.observed, e.event_type, e.observed_at
               FROM events e JOIN instances i ON i.id = e.subject_id
               WHERE i.pid = ? ORDER BY e.id''', (pid,)).fetchall()
        self.assertEqual(
            [(row['started_us'], row['event_type'], row['observed_at']) for row in rows],
            [(start_a, 'discovered', 1), (start_b, 'discovered', 2), (start_b, 'absent', 2)])
        self.assertEqual(
            [(row['started_us'], row['observed']) for row in store.conn.execute(
                'SELECT started_us, observed FROM instances WHERE pid=? ORDER BY started_us', (pid,))],
            [(start_a, 1), (start_b, 0)])
        self.assertEqual(runs, {})


def _history_counts(path):
    conn = open_reader(path)
    try:
        return {
            name: conn.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
            for name in ('instances', 'events', 'snapshots', 'snapshot_links')
        }
    finally:
        conn.close()


def _connector_packet(what, payload, timestamp_ns):
    import struct
    data = struct.pack('=IIQ', what, 0, timestamp_ns) + payload
    body = struct.pack('=IIIIHH', 1, 1, 0, 0, len(data), 0) + data
    return struct.pack('=IHHII', 16 + len(body), 3, 0, 0, 1) + body


if __name__ == '__main__':
    unittest.main()
