"""One real process on this machine: discovery, the same instance, then confirmed absence."""
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from watch_dog.processes.config import load_processes_config
from watch_dog.processes.reader import read_events
from watch_dog.processes.sources import PsutilHost
from watch_dog.processes.storage import ProcessesStore


class LiveProcessTests(unittest.TestCase):
    def test_spawned_process_is_observed_and_then_confirmed_absent(self):
        import psutil
        self.assertTrue(hasattr(psutil, 'process_iter'))
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        path = root / 'watch-dog-processes.toml'
        path.write_text('''
project_id = "live"
host_id = "this-host"
[storage]
path = "processes.sqlite3"
[tracked]
enabled = false
[census]
interval_seconds = 1
[docker]
enabled = false
''', encoding='utf-8')
        config = load_processes_config(path)
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(process.kill)
        host = PsutilHost()
        deadline = time.monotonic() + 25
        listed = None
        while time.monotonic() < deadline:
            listed = host.list_processes(20)
            if any(item.pid == process.pid for item in listed.processes):
                break
            time.sleep(0.05)
        matched = [item for item in listed.processes if item.pid == process.pid]
        self.assertEqual(len(matched), 1)
        self.assertGreaterEqual(matched[0].threads or 1, 1)
        if sys.platform == 'win32':
            self.assertFalse(matched[0].disk_confirmed)
        with ProcessesStore(config) as store:
            store.publish_census(1, 1, listed.state, listed.processes)
            process.kill()
            process.wait(timeout=5)
            gone = listed
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                gone = host.list_processes(20)
                if not any(item.pid == process.pid and item.started_us == matched[0].started_us for item in gone.processes):
                    break
                time.sleep(0.05)
            self.assertFalse(any(
                item.pid == process.pid and item.started_us == matched[0].started_us for item in gone.processes))
            store.publish_census(2, 2, gone.state, gone.processes)
        events = read_events(config.storage.path, subject_kind='process')
        own = [row for row in events if row['pid'] == process.pid]
        self.assertIn('discovered', [row['event_type'] for row in own])
        if gone.state == 'ok':
            self.assertIn('absent', [row['event_type'] for row in own])
            absent = next(row for row in own if row['event_type'] == 'absent')
            self.assertEqual(absent['observed_unix'], 2)


if __name__ == '__main__':
    unittest.main()
