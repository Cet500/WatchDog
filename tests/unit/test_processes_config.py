import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from watch_dog.config import ConfigError, load_config
from watch_dog.processes.config import (
    DEFAULT_CENSUS_SECONDS,
    DEFAULT_DOCKER_SECONDS,
    DEFAULT_EVENT_RETENTION,
    DEFAULT_SAMPLE_RETENTION,
    DEFAULT_SNAPSHOT_RETENTION,
    DEFAULT_TRACKED_SECONDS,
    ProcessesConfigError,
    default_processes_config_path,
    load_processes_config,
)


class ProcessesConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, text, name='watch-dog-processes.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def test_defaults_periods_retention_and_path_follow_the_config_file(self):
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        nested = self.root / 'nested'
        nested.mkdir()
        path = nested / 'watch-dog-processes.toml'
        path.write_text('project_id = "demo"\n', encoding='utf-8')
        config = load_processes_config(path, platform='linux')
        self.assertEqual(config.tracked.interval_seconds, DEFAULT_TRACKED_SECONDS)
        self.assertEqual(config.census.interval_seconds, DEFAULT_CENSUS_SECONDS)
        self.assertEqual(config.census.mode, 'scanner')
        self.assertFalse(config.cgroup_io.enabled)
        self.assertEqual(config.docker.interval_seconds, DEFAULT_DOCKER_SECONDS)
        self.assertTrue(config.docker.enabled)
        self.assertEqual(config.storage.snapshot_retention_seconds, DEFAULT_SNAPSHOT_RETENTION)
        self.assertEqual(config.storage.event_retention_seconds, DEFAULT_EVENT_RETENTION)
        self.assertEqual(config.storage.sample_retention_seconds, DEFAULT_SAMPLE_RETENTION)
        self.assertEqual(config.storage.path, (nested / 'data' / 'watch-dog-processes.sqlite3').resolve())
        self.assertFalse(config.storage.path.exists())
        self.assertEqual(config.project_id, 'demo')
        self.assertTrue(config.host_id)
        with self.assertRaises(ProcessesConfigError):
            default_processes_config_path()

    def test_explicit_docker_disable_paths_and_ranges(self):
        config = load_processes_config(self.write('''
project_id = "demo"
host_id = "host-a"
[storage]
path = "var/processes.sqlite3"
snapshot_retention_seconds = 30
event_retention_seconds = 90
sample_retention_seconds = 90
[tracked]
interval_seconds = 15
timeout_seconds = 4
[census]
enabled = false
[docker]
enabled = false
'''), platform='linux')
        self.assertFalse(config.docker.enabled)
        self.assertFalse(config.census.enabled)
        self.assertEqual(config.storage.path, (self.root / 'var' / 'processes.sqlite3').resolve())
        self.assertEqual(config.host_id, 'host-a')
        self.assertEqual(config.tracked.timeout_seconds, 4)
        samples = [
            'project_id = "demo"\n[tracked]\ninterval_seconds = 0\n',
            'project_id = "demo"\n[tracked]\ninterval_seconds = 1.5\n',
            'project_id = "demo"\n[tracked]\ninterval_seconds = true\n',
            'project_id = "demo"\n[census]\ntimeout_seconds = -1\n',
            'project_id = "demo"\n[docker]\nenabled = "no"\n',
            'project_id = "demo"\n[docker]\nmax_inflight = 0\n',
            'project_id = "demo"\n[storage]\nsnapshot_retention_seconds = 0\n',
            'project_id = "demo"\nextra = 1\n',
            'project_id = "demo"\n[tracked]\ncolor = "red"\n',
            'project_id = "demo"\n[cgroup_io]\nenabled = "yes"\n',
            'project_id = "demo"\n[cgroup_io]\ninterval_seconds = 5\n',
            'project_id = "demo"\n[tracked]\nenabled = false\n[census]\nenabled = false\n[docker]\nenabled = false\n',
            'project_id = "demo"\n[[rules]]\nid = "Nginx"\nenabled = false\n',
            'project_id = "demo"\n[[rules]]\nid = "docker-engine"\nenabled = false\n',
            'project_id = "demo"\n[[rules]]\nid = "nginx"\nsystemd_unit = "nginx"\nenabled = false\n',
        ]
        for text in samples:
            with self.subTest(text=text):
                with self.assertRaises(ProcessesConfigError):
                    load_processes_config(self.write(text), platform='linux')

    def test_enabled_rule_requires_the_selector_for_the_platform(self):
        linux = '''
project_id = "demo"
[[rules]]
id = "nginx"
enabled = true
systemd_unit = "nginx.service"
executable = "/usr/sbin/nginx"
'''
        loaded = load_processes_config(self.write(linux), platform='linux')
        self.assertEqual(loaded.rules[0].id, 'nginx')
        self.assertTrue(loaded.rules[0].enabled)
        with self.assertRaises(ProcessesConfigError):
            load_processes_config(self.write(linux), platform='win32')
        windows = '''
project_id = "demo"
[[rules]]
id = "nginx"
enabled = true
executable = "C:\\\\nginx\\\\nginx.exe"
'''
        win = load_processes_config(self.write(windows), platform='win32')
        self.assertEqual(win.rules[0].executable, 'C:\\nginx\\nginx.exe')
        with self.assertRaises(ProcessesConfigError):
            load_processes_config(self.write(windows), platform='linux')

    def test_example_uses_its_own_database_and_keeps_nginx_disabled(self):
        example = Path(__file__).parents[2] / 'examples' / 'watch-dog-processes.toml'
        config = load_processes_config(example, platform='win32')
        self.assertEqual(config.storage.path.name, 'watch-dog-processes.sqlite3')
        self.assertNotEqual(config.storage.path.name, 'watch-dog.sqlite3')
        self.assertEqual(config.census.mode, 'scanner')
        nginx = [rule for rule in config.rules if rule.id == 'nginx']
        self.assertEqual(len(nginx), 1)
        self.assertFalse(nginx[0].enabled)
        self.assertEqual(nginx[0].systemd_unit, 'nginx.service')

    def test_census_mode_accepts_three_values_and_names_them_in_the_error(self):
        for mode in ('scanner', 'subscriber', 'mixed'):
            loaded = load_processes_config(self.write(f'''
project_id = "demo"
[census]
mode = "{mode}"
'''), platform='linux')
            self.assertEqual(loaded.census.mode, mode)
        with self.assertRaises(ProcessesConfigError) as bad:
            load_processes_config(self.write('''
project_id = "demo"
[census]
mode = "Scanner"
'''), platform='linux')
        message = str(bad.exception)
        self.assertIn('census.mode', message)
        self.assertIn('scanner', message)
        self.assertIn('subscriber', message)
        self.assertIn('mixed', message)
        windows = load_processes_config(self.write('''
project_id = "demo"
[census]
mode = "subscriber"
'''), platform='win32')
        self.assertEqual(windows.census.mode, 'subscriber')
        kept = load_processes_config(self.write('''
project_id = "demo"
[census]
mode = "subscriber"
interval_seconds = 600
'''), platform='linux')
        self.assertEqual(kept.census.interval_seconds, 600)

    def test_cgroup_io_stays_off_until_explicitly_enabled(self):
        disabled = load_processes_config(self.write('project_id = "demo"\n'), platform='linux')
        self.assertFalse(disabled.cgroup_io.enabled)
        enabled = load_processes_config(self.write('''
project_id = "demo"
[cgroup_io]
enabled = true
'''), platform='linux')
        self.assertTrue(enabled.cgroup_io.enabled)
        example = Path(__file__).parents[2] / 'examples' / 'watch-dog-processes.toml'
        self.assertFalse(load_processes_config(example, platform='linux').cgroup_io.enabled)

    def test_service_config_and_cli_stay_separate(self):
        service = self.write('project_id="test"\njournal_path="journal.db"\n', 'watch-dog.toml')
        self.assertEqual(load_config(service, require_runtime=False).project_id, 'test')
        with self.assertRaises(ProcessesConfigError):
            load_processes_config(service)
        with self.assertRaises(ConfigError):
            load_config(self.write('project_id = "demo"\n[tracked]\ninterval_seconds = 60\n'), require_runtime=False)
        empty = self.root / 'empty'
        empty.mkdir()
        missing = subprocess.run(
            [sys.executable, '-m', 'watch_dog.processes', 'run'],
            cwd=empty, capture_output=True, text=True, timeout=30)
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn('watch-dog-processes.toml', missing.stderr)
        rejected = subprocess.run(
            [sys.executable, '-m', 'watch_dog.processes', 'run', '--config', str(self.write('project_id = "demo"\n[tracked]\ninterval_seconds = 0\n'))],
            cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        self.assertFalse((self.root / 'data' / 'watch-dog-processes.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()
