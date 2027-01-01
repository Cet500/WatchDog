"""Processes writer crash at a known COMMIT boundary on a temporary SQLite file."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
HOST = 'host-a'
GROUP_KEY = 'group:host-a:app:root:10:1'
EXIT_CENSUS_BEFORE = 81
EXIT_CENSUS_AFTER = 82
EXIT_PRESENCE_BEFORE = 83
EXIT_TRACKED_AFTER = 84
CHILD_TIMEOUT = 10

_CONFIG = '''
project_id = "n31-cutproc"
host_id = "host-a"
[storage]
path = "processes.sqlite3"
snapshot_retention_seconds = 900
event_retention_seconds = 900
sample_retention_seconds = 900
[tracked]
enabled = true
interval_seconds = 60
[census]
enabled = true
mode = "scanner"
interval_seconds = 60
[docker]
enabled = false
'''


def _fact(pid, started, name='proc', cpu=1.0, memory=10):
    from watch_dog.processes.sources import ProcessFact
    return ProcessFact(pid, started, name, '/bin/proc', 1, 1, cpu, memory, None, None, False)


def _draft(member):
    from watch_dog.processes.sources import GroupDraft, process_identity
    return GroupDraft(
        'app', GROUP_KEY, 'worker', 1, member.pid,
        (process_identity(HOST, member),), True)


def _write_config(folder):
    path = Path(folder) / 'watch-dog-processes.toml'
    path.write_text(_CONFIG, encoding='utf-8')
    return path


def _load(path):
    from watch_dog.processes.config import load_processes_config
    return load_processes_config(path, platform=sys.platform)


def _integrity(store):
    return store.conn.execute('PRAGMA integrity_check').fetchone()[0]


def _count(store, sql, args=()):
    return store.conn.execute(sql, args).fetchone()[0]


def _child_env():
    env = os.environ.copy()
    prefix = str(ROOT)
    current = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = prefix if not current else prefix + os.pathsep + current
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def _run_child(scenario, config_path, code):
    script = Path(__file__).resolve()
    return subprocess.run(
        [sys.executable, '-B', str(script), '--child', scenario, str(config_path), str(code)],
        cwd=str(ROOT), env=_child_env(), timeout=CHILD_TIMEOUT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _mark_and_exit(marker, text, code):
    Path(marker).write_text(text, encoding='utf-8')
    os._exit(code)


def _child_main(argv):
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from watch_dog.processes.presence import PresenceChange
    from watch_dog.processes.storage import ProcessesStore

    scenario, config_path, code_text = argv
    code = int(code_text)
    config = _load(config_path)
    marker = Path(config_path).parent / 'reached.txt'
    store = ProcessesStore(config)
    commits = []

    def trace(statement):
        if statement.strip().rstrip(';').upper() == 'COMMIT':
            commits.append(statement)

    if scenario == 'census_before':
        store.before_commit = lambda: _mark_and_exit(marker, 'census_before', code)
        store.publish_census(1200, 1200, 'ok', (_fact(1, 10, 'keep'), _fact(2, 20, 'new')))
        raise SystemExit(90)
    if scenario == 'census_after':
        store.conn.set_trace_callback(trace)
        published = store.publish_census(1200, 1200, 'ok', (_fact(1, 10, 'keep'), _fact(2, 20, 'new')))
        if published is not True or not commits:
            raise SystemExit(91)
        _mark_and_exit(marker, 'census_after', code)
    if scenario == 'presence_before':
        change = PresenceChange('discovered', _fact(8, 80, 'fresh'), 200)
        store.before_commit = lambda: _mark_and_exit(marker, 'presence_before', code)
        store.publish_presence(200, (change,), state='ok', heartbeat=True)
        raise SystemExit(92)
    if scenario == 'tracked_after':
        worker = _fact(10, 1, 'worker', cpu=2.0, memory=30)
        store.conn.set_trace_callback(trace)
        published = store.publish_tracked(
            120, 120, 'ok', 'ok', (worker,), (_draft(worker),), ('app',), ('app',), False, 60)
        if published is not True or not commits:
            raise SystemExit(93)
        _mark_and_exit(marker, 'tracked_after', code)
    raise SystemExit(94)


class ProcessesCutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = _write_config(self.root)
        self.config = _load(self.config_path)

    def _open(self):
        from watch_dog.processes.storage import ProcessesStore
        store = ProcessesStore(self.config)
        self.addCleanup(store.close)
        return store

    def _crash(self, scenario, code):
        result = _run_child(scenario, self.config_path, code)
        self.assertEqual(
            result.returncode, code,
            msg=(result.stdout + result.stderr).decode('utf-8', errors='replace'))
        marker = self.root / 'reached.txt'
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_text(encoding='utf-8'), scenario)
        return result

    def test_census_before_commit_keeps_old_snapshot_and_cursor(self):
        store = self._open()
        self.assertTrue(store.publish_census(600, 600, 'ok', (_fact(1, 10, 'keep'),)))
        self.assertEqual(store.last_slot('census'), 600)
        store.close()

        self._crash('census_before', EXIT_CENSUS_BEFORE)

        recovered = self._open()
        self.assertEqual(_integrity(recovered), 'ok')
        self.assertEqual(recovered.last_slot('census'), 600)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM snapshots'), 1)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM instances'), 1)
        self.assertIsNone(recovered.conn.execute('SELECT id FROM instances WHERE pid=2').fetchone())
        self.assertEqual(
            [row['event_type'] for row in recovered.conn.execute(
                "SELECT event_type FROM events WHERE subject_kind='process'")],
            ['discovered'])

        self.assertTrue(recovered.publish_census(1200, 1200, 'ok', (_fact(1, 10, 'keep'), _fact(2, 20, 'new'))))
        self.assertFalse(recovered.publish_census(1200, 1200, 'ok', (_fact(1, 10, 'keep'), _fact(2, 20, 'new'))))
        self.assertEqual(recovered.last_slot('census'), 1200)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM snapshots'), 2)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM instances'), 2)
        self.assertEqual(_count(recovered, "SELECT COUNT(*) FROM events WHERE event_type='discovered'"), 2)
        self.assertEqual(_integrity(recovered), 'ok')

    def test_census_after_commit_keeps_new_snapshot_without_duplication(self):
        store = self._open()
        self.assertTrue(store.publish_census(600, 600, 'ok', (_fact(1, 10, 'keep'),)))
        store.close()

        self._crash('census_after', EXIT_CENSUS_AFTER)

        recovered = self._open()
        self.assertEqual(_integrity(recovered), 'ok')
        self.assertEqual(recovered.last_slot('census'), 1200)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM snapshots'), 2)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM instances WHERE pid=2'), 1)
        self.assertFalse(recovered.publish_census(1200, 1200, 'ok', (_fact(1, 10, 'keep'), _fact(2, 20, 'new'))))
        self.assertTrue(recovered.publish_census(1800, 1800, 'ok', (_fact(1, 10, 'keep'), _fact(2, 20, 'new'))))
        self.assertEqual(recovered.last_slot('census'), 1800)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM snapshots'), 3)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM snapshot_links'), 5)
        self.assertEqual(_count(recovered, "SELECT COUNT(*) FROM events WHERE event_type='discovered'"), 2)
        self.assertEqual(_integrity(recovered), 'ok')

    def test_presence_before_commit_restores_live_set_and_cursor(self):
        from watch_dog.processes.presence import PresenceChange
        store = self._open()
        keep = _fact(7, 70, 'keep')
        self.assertTrue(store.publish_presence(
            100, (PresenceChange('discovered', keep, 100),), state='ok', heartbeat=True))
        self.assertEqual(store.last_slot('presence'), 100)
        self.assertEqual(tuple(item.pid for item in store.live_processes()), (7,))
        store.close()

        self._crash('presence_before', EXIT_PRESENCE_BEFORE)

        recovered = self._open()
        self.assertEqual(_integrity(recovered), 'ok')
        self.assertEqual(recovered.last_slot('presence'), 100)
        self.assertEqual(recovered.last_observed('presence'), 100)
        live = recovered.live_processes()
        self.assertEqual(tuple(item.pid for item in live), (7,))
        self.assertIsNone(recovered.conn.execute('SELECT id FROM instances WHERE pid=8').fetchone())
        self.assertEqual(_count(recovered, "SELECT COUNT(*) FROM events WHERE event_type='discovered'"), 1)

        fresh = PresenceChange('discovered', _fact(8, 80, 'fresh'), 200)
        self.assertTrue(recovered.publish_presence(200, (fresh,), state='ok', heartbeat=True))
        self.assertEqual(recovered.last_slot('presence'), 200)
        self.assertEqual(sorted(item.pid for item in recovered.live_processes()), [7, 8])
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM instances'), 2)
        self.assertEqual(_count(recovered, "SELECT COUNT(*) FROM events WHERE event_type='discovered'"), 2)
        self.assertEqual(_integrity(recovered), 'ok')

    def test_tracked_cpu_after_commit_keeps_sample_and_continues(self):
        store = self._open()
        first = _fact(10, 1, 'worker', cpu=1.0, memory=30)
        self.assertTrue(store.publish_tracked(
            60, 60, 'ok', 'ok', (first,), (_draft(first),), ('app',), ('app',), False, 60))
        self.assertEqual(store.last_slot('tracked'), 60)
        store.close()

        self._crash('tracked_after', EXIT_TRACKED_AFTER)

        recovered = self._open()
        self.assertEqual(_integrity(recovered), 'ok')
        self.assertEqual(recovered.last_slot('tracked'), 120)
        samples = list(recovered.conn.execute(
            "SELECT slot_start, cpu_state, cpu_percent FROM samples WHERE subject_kind='group' ORDER BY slot_start"))
        self.assertEqual([row['slot_start'] for row in samples], [60, 120])
        self.assertEqual(samples[0]['cpu_state'], 'gap')
        self.assertEqual(samples[1]['cpu_state'], 'ok')
        self.assertAlmostEqual(samples[1]['cpu_percent'], (2.0 - 1.0) / 60.0 * 100.0)
        self.assertEqual(_count(recovered, 'SELECT COUNT(*) FROM samples'), 2)
        counter = recovered.conn.execute(
            "SELECT cpu_seconds, cpu_at FROM counters WHERE subject_kind='process'").fetchone()
        self.assertEqual(counter['cpu_seconds'], 2.0)
        self.assertEqual(counter['cpu_at'], 120)

        again = _fact(10, 1, 'worker', cpu=2.0, memory=30)
        self.assertFalse(recovered.publish_tracked(
            120, 120, 'ok', 'ok', (again,), (_draft(again),), ('app',), ('app',), False, 60))
        later = _fact(10, 1, 'worker', cpu=3.0, memory=30)
        self.assertTrue(recovered.publish_tracked(
            180, 180, 'ok', 'ok', (later,), (_draft(later),), ('app',), ('app',), False, 60))
        self.assertEqual(recovered.last_slot('tracked'), 180)
        slots = [row['slot_start'] for row in recovered.conn.execute(
            "SELECT slot_start FROM samples WHERE subject_kind='group' ORDER BY slot_start")]
        self.assertEqual(slots, [60, 120, 180])
        self.assertEqual(_count(recovered, "SELECT COUNT(*) FROM samples WHERE slot_start=120"), 1)
        self.assertEqual(_count(recovered, "SELECT COUNT(*) FROM events WHERE subject_kind='group' AND event_type='discovered'"), 1)
        self.assertEqual(_integrity(recovered), 'ok')


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == '--child':
        _child_main(sys.argv[2:])
    else:
        unittest.main()
