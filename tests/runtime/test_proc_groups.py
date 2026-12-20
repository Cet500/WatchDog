"""Subscriber group membership, generation switch, and sample completeness."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.presence import PresenceBook, reconcile
from watch_dog.processes.runner import _tracked
from watch_dog.processes.sources import ProcessFact, ProcessList, ServiceReport
from watch_dog.processes.storage import ProcessesStore


CONFIG = '''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[tracked]
interval_seconds = 60
[census]
mode = "subscriber"
[docker]
enabled = false
[[rules]]
id = "app"
systemd_unit = "app.service"
'''


class _Quiet:
    def line(self, message):
        return None


class _Services:
    def __init__(self, token, main_pid, started=1):
        self.token = token
        self.main_pid = main_pid
        self.started = started

    def lookup(self, units, timeout):
        return ServiceReport(
            'ok', {'app.service': (self.token, self.started)}, None,
            {'app.service': self.main_pid})


def _sample_known(units):
    def sample(wanted, timeout):
        sampled = []
        for fact in wanted:
            unit, memory = units.get(fact.pid, (fact.unit, fact.memory_bytes))
            sampled.append(replace(
                fact, unit=unit, cgroup='0::/system.slice/' + (unit or 'user.slice'),
                memory_bytes=memory, cpu_seconds=1.0, disk_confirmed=True, write_bytes=10))
        return ProcessList('ok', tuple(sampled), True)
    return sample


class ProcGroupAuditTests(unittest.TestCase):
    def test_events_do_not_restore_missing_cgroup_coverage(self):
        book = PresenceBook()
        facts = (ProcessFact(8, 8000000, 'python', unit='app.service'),)
        book.replace(reconcile((), ProcessList('ok', facts, False), (), 60))
        book.replace(reconcile(facts, None, (), 61))
        self.assertEqual(book.snapshot().state, 'ok')
        self.assertFalse(book.snapshot().cgroup_complete)
        book.replace(reconcile(facts, ProcessList('ok', facts, True), (), 120))
        self.assertTrue(book.snapshot().cgroup_complete)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / 'config.toml'
        path.write_text(CONFIG, encoding='utf-8')
        self.cfg = load_processes_config(path, platform='linux')
        self.store = ProcessesStore(self.cfg)
        self.addCleanup(self.store.close)

    def _book(self, facts):
        book = PresenceBook()
        book.replace(reconcile((), ProcessList('ok', facts, True), (), 60))
        return book

    def _tick(self, book, services, host, slot):
        _tracked(self.cfg, host, services, self.store, slot, slot, self.cfg.tracked, _Quiet(), book)

    def _live_group(self):
        return self.store.conn.execute(
            "SELECT id, root_pid, runtime_state, identity_key FROM groups WHERE observed=1"
        ).fetchall()

    def _member_pids(self, group_id):
        rows = self.store.conn.execute(
            '''SELECT i.pid FROM members m JOIN instances i ON i.id=m.instance_id
               WHERE m.group_id=? ORDER BY i.pid''', (group_id,)).fetchall()
        return [row['pid'] for row in rows]

    def _group_sample(self, slot):
        return self.store.conn.execute(
            '''SELECT memory_bytes, coverage FROM samples
               WHERE subject_kind='group' AND slot_start=?''', (slot,)).fetchone()

    def test_mainpid_hint_does_not_leave_unattributed_worker_out_of_a_complete_group(self):
        parent = ProcessFact(1, 1000000, 'systemd')
        main = ProcessFact(8, 8000000, 'python', ppid=1)
        worker = ProcessFact(9, 9000000, 'python', ppid=8)
        book = self._book((parent, main, worker))
        host = Mock(spec=['sample_processes'])
        host.sample_processes.side_effect = _sample_known({8: ('app.service', 1000), 9: ('app.service', 2000)})
        self._tick(book, _Services('aa' * 16, 8), host, 60)
        live = self._live_group()
        self.assertEqual(len(live), 1)
        members = self._member_pids(live[0]['id'])
        sample = self._group_sample(60)
        self.assertTrue(
            9 in members or sample['coverage'] != 'complete',
            'worker 9 is absent from a complete group; sampled=%s members=%s coverage=%s memory=%s'
            % (host.sample_processes.call_args[0][0], members, sample['coverage'], sample['memory_bytes']))
        if 9 in members:
            self.assertEqual(sample['memory_bytes'], 3000)

    def test_stale_snapshot_does_not_bind_previous_pid_to_the_new_generation(self):
        parent = ProcessFact(1, 1000000, 'systemd')
        old = ProcessFact(7, 2000000, 'python', unit='app.service')
        book = self._book((parent, old))
        host = Mock(spec=['sample_processes'])
        host.sample_processes.side_effect = _sample_known({7: ('app.service', 1024)})
        self._tick(book, _Services('11' * 16, 7), host, 60)
        host.sample_processes.side_effect = _sample_known({7: ('app.service', 1024)})
        self._tick(book, _Services('22' * 16, 8, started=90), host, 120)
        running = [row for row in self._live_group() if row['runtime_state'] == 'running']
        self.assertTrue(running)
        self.assertFalse(
            any(row['root_pid'] == 7 and '22' * 16 in row['identity_key'] for row in running),
            'new generation kept stale MainPID 7 while systemd MainPID is 8; rows=%s'
            % ([(row['root_pid'], row['identity_key'], row['runtime_state']) for row in running],))
        poll = self.store.conn.execute(
            "SELECT state FROM polls WHERE source='tracked' AND slot_start=120").fetchone()
        closed_old = self.store.conn.execute(
            "SELECT runtime_state FROM groups WHERE identity_key LIKE '%:11%'").fetchone()
        self.assertTrue(
            poll['state'] != 'ok' or (closed_old is not None and closed_old['runtime_state'] == 'running'),
            'stale snapshot closed the old generation and published a complete new one')
