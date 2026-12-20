"""Regression: a subscribed service changes generation without a new host walk."""
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from watch_dog.processes import linux_events
from watch_dog.processes.config import load_processes_config
from watch_dog.processes.linux import SystemctlServices
from watch_dog.processes.presence import KernelEvent, PresenceBook, reconcile
from watch_dog.processes.runner import _tracked
from watch_dog.processes.sources import ProcessFact, ProcessList
from watch_dog.processes.storage import ProcessesStore


class ServiceRestartTests(unittest.TestCase):
    def test_worker_can_move_units_on_exec_without_changing_name(self):
        source = linux_events.LinuxEventSource()
        parent = ProcessFact(1, 1000000, 'systemd', unit='old.service')
        facts = (parent,)
        with patch.object(linux_events, '_started_us', return_value=2000000):
            for kind, unit in [('start', 'app.service'), ('exec', 'next.service'), ('exec', None)]:
                event = KernelEvent(kind, 8, 2000000, name='python', ppid=1)
                path = '0::/system.slice/' + (unit or 'other.scope')
                with patch.object(linux_events, '_cgroup', return_value=(path, unit, True)):
                    event = source._with_cgroup(event)
                facts = reconcile(facts, None, (event,), 3).facts
                worker = next(f for f in facts if f.pid == 8)
                self.assertEqual((worker.cgroup, worker.unit), (path, unit))

    def test_missing_cgroup_or_reused_pid_does_not_transfer_membership(self):
        source = linux_events.LinuxEventSource()
        event = KernelEvent('exec', 8, 2000000)
        with patch.object(linux_events, '_cgroup', return_value=('other', 'other.service', True)):
            for current in (None, 3000000):
                with patch.object(linux_events, '_started_us', return_value=current):
                    self.assertIs(source._with_cgroup(event), event)
        with patch.object(linux_events, '_cgroup', return_value=(None, None, False)):
            self.assertIs(source._with_cgroup(event), event)
        with patch.object(linux_events, '_cgroup') as read:
            for skipped in (replace(event, thread=True), replace(event, kind='exit'),
                            replace(event, started_us=None)):
                self.assertIs(source._with_cgroup(skipped), skipped)
            read.assert_not_called()

    def test_subscriber_rebinds_after_restart_without_scanning(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'config.toml'
            path.write_text("""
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
""", encoding='utf-8')
            cfg = load_processes_config(path, platform='linux')
            with ProcessesStore(cfg) as store:
                self.check_restart(cfg, store)

    @patch('watch_dog.processes.linux.subprocess.run')
    def check_restart(self, cfg, store, show):
        parent = ProcessFact(1, 1000000, 'systemd')
        old = ProcessFact(7, 2000000, 'python', unit='app.service')
        book = PresenceBook()
        book.replace(reconcile((), ProcessList('ok', (parent, old)), (), 60))
        host = Mock(spec=['sample_processes'])
        def tick(pid, when, unit='app.service'):
            show.return_value = SimpleNamespace(returncode=0, stdout=(
                f'ActiveState=active\nInvocationID={pid:032x}\nMainPID={pid}\n'))
            def sample(wanted, timeout):
                return ProcessList('ok', tuple(replace(p, unit=unit,
                    memory_bytes=1024, cpu_seconds=when/2, disk_confirmed=True,
                    write_bytes=when*10) for p in wanted))
            host.sample_processes.side_effect = sample
            _tracked(cfg, host, SystemctlServices(), store, when, when, cfg.tracked, Mock(), book)
        tick(7, 60)
        events = (KernelEvent('exit', 7, 2000000),
                  KernelEvent('start', 8, 90000000, ppid=1),
                  KernelEvent('exec', 8, 90000000, name='python'))
        book.replace(reconcile(book.snapshot().processes, None, events, 100))
        tick(8, 120)
        tick(8, 180)
        rows = store.conn.execute("""SELECT g.root_pid,g.runtime_state,s.memory_bytes,
            s.cpu_percent,s.write_bytes FROM groups g JOIN samples s ON g.id=s.subject_id
            WHERE s.subject_kind='group' ORDER BY slot_start""").fetchall()
        self.assertEqual([tuple(r) for r in rows], [
            (7, 'absent', 1024, None, None), (8, 'running', 1024, None, None),
            (8, 'running', 1024, 50.0, 600)])
        tick(8, 240, 'other.service')
        self.assertIsNone(store.conn.execute(
            "SELECT memory_bytes FROM samples WHERE subject_kind='group' AND slot_start=240"
        ).fetchone()[0])
