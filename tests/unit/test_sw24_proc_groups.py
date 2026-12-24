"""Independent Processes coverage for groups, generations, and restarts."""
from pathlib import Path
import tempfile
import unittest

from watch_dog.processes.config import RuleSpec, load_processes_config
from watch_dog.processes.linux import parse_service_show
from watch_dog.processes.reader import read_events, read_latest
from watch_dog.processes.sources import GroupDraft, ProcessFact, plan_tracked, process_identity
from watch_dog.processes.storage import ProcessesStore


def _fact(pid, started, *, ppid=1, exe='/usr/sbin/app', name='app', unit=None):
    return ProcessFact(pid, started, name, exe, ppid, 1, 1.0, 16, None, None, False, None, unit)


def _config(folder):
    path = folder / 'watch-dog-processes.toml'
    path.write_text('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
[docker]
enabled = false
[[rules]]
id = "app"
systemd_unit = "app.service"
''', encoding='utf-8')
    return load_processes_config(path, platform='linux')


class GroupPlanTests(unittest.TestCase):
    def test_linux_generation_uses_invocation_id_when_the_second_is_shared(self):
        rule = RuleSpec('app', True, 'app.service', None)
        workers = (_fact(5, 10, unit='app.service'), _fact(6, 11, ppid=5, unit='app.service'))
        first, closed = plan_tracked(
            (rule,), workers, {'app.service': ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 500)},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        second, _ = plan_tracked(
            (rule,), (_fact(8, 12, unit='app.service'),),
            {'app.service': ('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 500)},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ('app',))
        self.assertEqual(
            first[0].identity_key,
            'group:host-a:app:systemd:app.service:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
        self.assertNotEqual(first[0].identity_key, second[0].identity_key)
        self.assertEqual(first[0].started_us, 500)
        self.assertEqual(second[0].started_us, 500)

    def test_worker_replacement_keeps_the_linux_generation(self):
        rule = RuleSpec('app', True, 'app.service', None)
        token = {'app.service': ('cccccccccccccccccccccccccccccccc', 700)}
        original, _ = plan_tracked(
            (rule,), (_fact(5, 10, unit='app.service'), _fact(6, 11, ppid=5, unit='app.service')),
            token, platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        replaced, still = plan_tracked(
            (rule,), (_fact(5, 10, unit='app.service'), _fact(9, 15, ppid=5, unit='app.service')),
            token, platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(still, ('app',))
        self.assertEqual(replaced[0].identity_key, original[0].identity_key)
        self.assertIn(process_identity('host-a', _fact(9, 15, unit='app.service')), replaced[0].member_keys)
        self.assertNotIn(process_identity('host-a', _fact(6, 11, unit='app.service')), replaced[0].member_keys)

    def test_incomplete_linux_evidence_does_not_close_a_generation(self):
        rule = RuleSpec('app', True, 'app.service', None)
        starts = {'app.service': ('dddddddddddddddddddddddddddddddd', 800)}
        workers = (_fact(5, 10, unit='app.service'),)
        common = dict(platform='linux', host_id='host-a', track_engine=False)
        _, partial = plan_tracked(
            (rule,), workers, starts, process_state='partial', service_state='ok',
            cgroup_complete=True, **common)
        _, unread = plan_tracked(
            (rule,), workers, starts, process_state='ok', service_state='ok',
            cgroup_complete=False, **common)
        _, lookup = plan_tracked(
            (rule,), workers, starts, process_state='ok', service_state='unavailable',
            cgroup_complete=True, **common)
        self.assertEqual(partial, ())
        self.assertEqual(unread, ())
        self.assertEqual(lookup, ())

    def test_stopped_unit_is_down_and_active_without_id_is_invalid(self):
        self.assertEqual(parse_service_show(
            'ActiveState=inactive\nInvocationID=\nActiveEnterTimestamp=Thu 2026-12-24 01:00:00 UTC\n'),
            ('down', None))
        self.assertEqual(parse_service_show(
            'ActiveState=reloading\nInvocationID=eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee\n'),
            ('running', 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'))
        self.assertEqual(parse_service_show('ActiveState=active\nInvocationID=\n'), ('invalid', None))
        self.assertEqual(parse_service_show(
            'ActiveState=active\nInvocationID=00000000-0000-0000-0000-000000000000\n'),
            ('invalid', None))
        self.assertEqual(parse_service_show('ActiveState=failed\nInvocationID=\n'), ('down', None))
        self.assertEqual(parse_service_show('ActiveState=dead\n'), ('down', None))
        self.assertEqual(parse_service_show('InvocationID=eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee\n'), ('invalid', None))
        self.assertEqual(parse_service_show('unexpected output'), ('invalid', None))
        self.assertEqual(parse_service_show(
            'ActiveState=active\nInvocationID=EEEEEEEE-EEEE-EEEE-EEEE-EEEEEEEEEEEE\n'),
            ('running', 'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee'))

    def test_stopped_unit_closes_the_generation_without_a_draft(self):
        rule = RuleSpec('app', True, 'app.service', None)
        groups, closed = plan_tracked(
            (rule,), (_fact(5, 10, unit='app.service'),), {'app.service': None},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(groups, ())
        self.assertEqual(closed, ('app',))

    def test_windows_partial_list_does_not_close_a_launch(self):
        rule = RuleSpec('app', True, None, r'C:\app\worker.exe')
        groups, closed = plan_tracked(
            (rule,), (_fact(10, 500, exe=r'C:\app\worker.exe', name='worker'),), {},
            platform='win32', host_id='host-a', process_state='partial',
            service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ())
        self.assertEqual(len(groups), 1)
        self.assertFalse(groups[0].complete)

    def test_windows_reused_parent_pid_does_not_adopt_an_older_child(self):
        rule = RuleSpec('app', True, None, r'C:\app\worker.exe')
        root = _fact(10, 500, exe=r'C:\app\worker.exe', name='worker')
        stale = _fact(11, 100, ppid=10, exe=r'C:\app\worker.exe', name='worker')
        groups, closed = plan_tracked(
            (rule,), (root, stale), {}, platform='win32', host_id='host-a', process_state='ok',
            service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ())
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].member_keys, (process_identity('host-a', root),))
        self.assertFalse(groups[0].complete)

    def test_two_windows_copies_are_two_launches(self):
        rule = RuleSpec('app', True, None, r'C:\app\worker.exe')
        processes = (
            _fact(10, 1, exe=r'C:\app\worker.exe', name='worker'),
            _fact(11, 2, ppid=10, exe=r'C:\app\worker.exe', name='worker'),
            _fact(20, 3, exe=r'C:\app\worker.exe', name='worker'),
        )
        groups, closed = plan_tracked(
            (rule,), processes, {}, platform='win32', host_id='host-a', process_state='ok',
            service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(closed, ('app',))
        self.assertEqual({group.root_pid for group in groups}, {10, 20})

    def test_disabled_rule_is_not_planned(self):
        rule = RuleSpec('app', False, 'app.service', None)
        groups, closed = plan_tracked(
            (rule,), (_fact(5, 10, unit='app.service'),),
            {'app.service': ('ffffffffffffffffffffffffffffffff', 1)},
            platform='linux', host_id='host-a', process_state='ok', service_state='ok',
            cgroup_complete=True, track_engine=False)
        self.assertEqual(groups, ())
        self.assertEqual(closed, ())


class GroupStorageRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def open(self):
        store = ProcessesStore(_config(self.root))
        self.addCleanup(store.close)
        return store

    def test_same_instance_survives_collector_restart_and_pid_reuse_does_not(self):
        store = self.open()
        original = _fact(14, 100, name='htop')
        store.publish_census(600, 600, 'ok', (original,))
        store.close()
        again = self.open()
        again.publish_census(1200, 1200, 'ok', (original,))
        events = read_events(again.config.storage.path, subject_kind='process')
        self.assertEqual([row['event_type'] for row in events], ['discovered'])
        again.publish_census(1800, 1800, 'ok', (_fact(14, 200, name='htop'),))
        rows = again.conn.execute(
            'SELECT identity_key, observed FROM instances ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['observed'], 0)
        self.assertEqual(rows[1]['observed'], 1)
        kinds = sorted(row['event_type'] for row in read_events(again.config.storage.path, subject_kind='process'))
        self.assertEqual(kinds, ['absent', 'discovered', 'discovered'])

    def test_service_restart_closes_only_the_previous_generation(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        first = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:1111', 'app.service', 500, 5,
            (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (first,), ('app',), ('app',), False, 60)
        restarted_fact = _fact(8, 13, name='app', unit='app.service')
        restarted = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:2222', 'app.service', 500, 8,
            (process_identity('host-a', restarted_fact),), True)
        store.publish_tracked(
            120, 120, 'ok', 'ok', (restarted_fact,), (restarted,), ('app',), ('app',), False, 60)
        rows = store.conn.execute(
            'SELECT identity_key, observed, runtime_state FROM groups ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['identity_key'], first.identity_key)
        self.assertEqual(rows[0]['runtime_state'], 'absent')
        self.assertEqual(rows[0]['observed'], 0)
        self.assertEqual(rows[1]['identity_key'], restarted.identity_key)
        self.assertEqual(rows[1]['runtime_state'], 'running')
        self.assertEqual(rows[1]['observed'], 1)
        latest = read_latest(store.config.storage.path)
        self.assertEqual(len(latest), 2)
        by_key = {row['identity_key']: row for row in latest}
        previous = by_key[first.identity_key]
        current = by_key[restarted.identity_key]
        self.assertEqual(previous['runtime_state'], 'absent')
        self.assertEqual(previous['observed'], 0)
        self.assertIsNone(previous['cpu_percent'])
        self.assertEqual(previous['cpu_state'], 'unavailable')
        self.assertIsNone(previous['memory_bytes'])
        self.assertEqual(previous['memory_state'], 'unavailable')
        self.assertEqual(current['runtime_state'], 'running')
        self.assertEqual(current['observed'], 1)
        self.assertIn('2222', current['identity_key'])
        running = [row for row in latest if row['runtime_state'] == 'running']
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0]['identity_key'], restarted.identity_key)
        group_events = [row['event_type'] for row in read_events(store.config.storage.path, subject_kind='group')]
        self.assertEqual(group_events, ['discovered', 'discovered', 'absent'])

    def test_same_generation_keeps_one_running_latest_row(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        draft = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:1111', 'app.service', 500, 5,
            (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (draft,), ('app',), ('app',), False, 60)
        store.publish_tracked(120, 120, 'ok', 'ok', (worker,), (draft,), ('app',), ('app',), False, 60)
        rows = store.conn.execute('SELECT identity_key, observed, runtime_state FROM groups').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['runtime_state'], 'running')
        latest = read_latest(store.config.storage.path)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]['identity_key'], draft.identity_key)
        self.assertEqual(latest[0]['runtime_state'], 'running')
        self.assertEqual(
            [row['event_type'] for row in read_events(store.config.storage.path, subject_kind='group')],
            ['discovered'])

    def test_stopped_unit_marks_the_group_absent_in_storage(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        draft = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:1111', 'app.service', 500, 5,
            (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (draft,), ('app',), ('app',), False, 60)
        store.publish_tracked(120, 120, 'ok', 'ok', (), (), ('app',), ('app',), False, 60)
        row = store.conn.execute('SELECT runtime_state, observed FROM groups').fetchone()
        self.assertEqual(row['runtime_state'], 'absent')
        self.assertEqual(row['observed'], 0)
        latest = read_latest(store.config.storage.path)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]['runtime_state'], 'absent')
        self.assertIsNone(latest[0]['cpu_percent'])
        self.assertEqual(
            [item['event_type'] for item in read_events(store.config.storage.path, subject_kind='group')],
            ['discovered', 'absent'])

    def test_unavailable_tracked_poll_does_not_close_the_running_group(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        draft = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:1111', 'app.service', 500, 5,
            (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (draft,), ('app',), ('app',), False, 60)
        store.publish_tracked(
            120, 120, 'unavailable', 'unavailable', (), (), (), ('app',), False, 60)
        row = store.conn.execute('SELECT runtime_state, observed FROM groups').fetchone()
        self.assertEqual(row['runtime_state'], 'running')
        self.assertEqual(row['observed'], 1)
        self.assertEqual(
            [item['event_type'] for item in read_events(store.config.storage.path, subject_kind='group')],
            ['discovered'])

    def test_late_poll_does_not_close_a_newer_generation(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        first = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:1111', 'app.service', 500, 5,
            (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (first,), ('app',), ('app',), False, 60)
        restarted_fact = _fact(8, 13, name='app', unit='app.service')
        restarted = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:2222', 'app.service', 500, 8,
            (process_identity('host-a', restarted_fact),), True)
        store.publish_tracked(
            120, 120, 'ok', 'ok', (restarted_fact,), (restarted,), ('app',), ('app',), False, 60)
        store.publish_tracked(90, 90, 'ok', 'ok', (worker,), (first,), ('app',), ('app',), False, 60)
        rows = store.conn.execute(
            'SELECT identity_key, observed, runtime_state FROM groups ORDER BY id').fetchall()
        self.assertEqual(rows[0]['runtime_state'], 'absent')
        self.assertEqual(rows[0]['observed'], 0)
        self.assertEqual(rows[1]['identity_key'], restarted.identity_key)
        self.assertEqual(rows[1]['runtime_state'], 'running')
        self.assertEqual(rows[1]['observed'], 1)
        latest = {row['identity_key']: row['runtime_state'] for row in read_latest(store.config.storage.path)}
        self.assertEqual(latest[first.identity_key], 'absent')
        self.assertEqual(latest[restarted.identity_key], 'running')
        self.assertEqual(
            [item['event_type'] for item in read_events(store.config.storage.path, subject_kind='group')],
            ['discovered', 'discovered', 'absent'])

    def test_disabled_rule_becomes_untracked_without_an_absent_event(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        draft = GroupDraft(
            'app', 'group:host-a:app:systemd:app.service:1111', 'app.service', 500, 5,
            (process_identity('host-a', worker),), True)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), (draft,), ('app',), ('app',), False, 60)
        store.publish_tracked(120, 120, 'ok', 'ok', (worker,), (draft,), ('app',), (), False, 60)
        state = store.conn.execute('SELECT runtime_state, observed FROM groups').fetchone()
        self.assertEqual(state['runtime_state'], 'untracked')
        self.assertEqual(state['observed'], 0)
        self.assertEqual(
            [row['event_type'] for row in read_events(store.config.storage.path, subject_kind='group')],
            ['discovered'])
        latest = read_latest(store.config.storage.path)
        self.assertEqual(latest[0]['runtime_state'], 'untracked')
        self.assertIsNone(latest[0]['cpu_percent'])

    def test_partial_tracked_poll_does_not_close_the_running_group(self):
        store = self.open()
        worker = _fact(5, 10, name='app', unit='app.service')
        rule = RuleSpec('app', True, 'app.service', None)
        starts = {'app.service': ('11111111111111111111111111111111', 500)}
        groups, closed = plan_tracked(
            (rule,), (worker,), starts, platform='linux', host_id='host-a',
            process_state='ok', service_state='ok', cgroup_complete=True, track_engine=False)
        store.publish_tracked(60, 60, 'ok', 'ok', (worker,), groups, closed, ('app',), False, 60)
        later, still_closed = plan_tracked(
            (rule,), (worker,), starts, platform='linux', host_id='host-a',
            process_state='partial', service_state='ok', cgroup_complete=True, track_engine=False)
        self.assertEqual(still_closed, ())
        store.publish_tracked(
            120, 120, 'partial', 'partial', (worker,), later, still_closed, ('app',), False, 60)
        row = store.conn.execute('SELECT runtime_state, observed FROM groups').fetchone()
        self.assertEqual(row['runtime_state'], 'running')
        self.assertEqual(row['observed'], 1)


if __name__ == '__main__':
    unittest.main()
