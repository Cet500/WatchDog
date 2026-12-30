"""Public launch examples and CLI validation without running collectors."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from watch_dog.cli import main
from watch_dog.config import load_config
from watch_dog.metrics.config import GROUPS, load_metrics_config


EXAMPLES = Path(__file__).resolve().parents[2] / 'examples'


class ConfigCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.samples = self.root / 'examples'
        self.samples.mkdir()

    def copy(self, name):
        return shutil.copyfile(EXAMPLES / name, self.samples / name)

    def cli(self, *args, error=None):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*map(str, args), '--json'])
        if error:
            self.assertEqual(code, 2, err.getvalue())
            self.assertIn(error, err.getvalue())
            self.assertEqual(out.getvalue(), '')
            return
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_quickstart_is_local_and_preserves_core_json(self):
        path = self.copy('watch-dog.toml')
        config = load_config(path, require_runtime=False)
        self.assertEqual([(c.id, c.kind) for c in config.checks if c.enabled], [('disk', 'disk')])
        self.assertEqual(config.journal_path, self.root / 'data' / 'watch-dog.sqlite3')
        expected = {'valid': True, 'project_id': 'example', 'checks': len(config.checks)}
        for form in ((), ('core',)):
            self.assertEqual(self.cli('config-check', *form, '--config', path), expected)
        self.assertFalse(config.journal_path.exists())

    def test_collectors_resolve_examples_and_defaults_without_creating_data(self):
        for module in ('metrics', 'processes'):
            with self.subTest(module=module):
                path = self.copy(f'watch-dog-{module}.toml')
                expected = self.samples / 'data' / f'watch-dog-{module}.sqlite3'
                before = path.read_bytes()
                result = self.cli('config-check', module, '--config', path)
                self.assertEqual(result, {'valid': True, 'module': module, 'storage_path': str(expected)})
                with chdir(self.samples):
                    self.assertEqual(self.cli('config-check', module), result)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(expected.parent.exists())

    def test_editor_without_terminal_identifies_the_configuration_and_leaves_it_intact(self):
        path = self.copy('watch-dog-processes.toml')
        before = path.read_bytes()
        errors = StringIO()
        with patch.object(sys, 'stdin', StringIO()), redirect_stderr(errors):
            code = main(['config-edit', 'processes', '--config', str(path)])
        self.assertEqual(code, 2)
        self.assertIn('not a terminal', errors.getvalue())
        self.assertIn(str(path), errors.getvalue())
        self.assertEqual(path.read_bytes(), before)

    def test_live_profiles_resolve_the_same_paths_as_visual(self):
        for module in ('metrics', 'processes'):
            with self.subTest(module=module):
                path = self.copy(f'{module}-live.toml')
                result = self.cli('config-check', module, '--config', path)
                expected = self.root / 'data' / f'{module}-live' / f'{module}.sqlite3'
                self.assertEqual(Path(result['storage_path']), expected)
                self.assertFalse(expected.parent.exists())

    def test_invalid_or_missing_config_and_missing_optional_driver(self):
        for module in ('metrics', 'processes'):
            with self.subTest(module=module):
                path = self.copy(f'watch-dog-{module}.toml')
                args = ('config-check', module, '--config', path)
                with patch.dict(sys.modules, {'psutil': None}):
                    self.cli(*args, error='psutil is required')
                path.write_text('broken = [', encoding='utf-8')
                self.cli(*args, error='configuration/input error')
                with chdir(self.root):
                    self.cli('config-check', module, error='default configuration not found')
                self.assertFalse((self.samples / 'data').exists())

    def test_windows_profile_only_collects_cpu_memory_and_one_local_volume(self):
        path = self.copy('metrics-minimal.toml')
        raw = tomllib.loads(path.read_text(encoding='utf-8'))
        config = load_metrics_config(path)
        expected = {'cpu': 30, 'memory': 30, 'volumes': 300}
        self.assertEqual({g.name: g.interval_seconds for g in config.groups if g.enabled}, expected)
        for name in GROUPS:
            with self.subTest(group=name):
                self.assertIs(raw[name]['enabled'], name in expected)
        self.assertEqual(config.volume_include, ('C:\\',))
        self.assertEqual(config.storage.retention_seconds, 30 * 86400)
        location = self.root / 'data' / 'metrics-minimal' / 'metrics.sqlite3'
        result = self.cli('config-check', 'metrics', '--config', path)
        self.assertEqual(result['storage_path'], str(location))
        self.assertFalse(location.parent.exists())

    def test_metrics_does_not_require_psutil_for_volumes_only(self):
        path = self.samples / 'volumes.toml'
        groups = ('cpu', 'memory', 'swap', 'disk', 'swap_activity', 'network', 'cores', 'temperature')
        path.write_text(''.join(f'[{name}]\nenabled=false\n' for name in groups)
                        + '[smart]\nenabled=false\n[volumes]\nenabled=true\n', encoding='utf-8')
        with patch.dict(sys.modules, {'psutil': None}):
            self.assertTrue(self.cli('config-check', 'metrics', '--config', path)['valid'])

    def test_file_exercise_records_failure_and_recovery_under_the_same_id(self):
        path = self.copy('watch-dog-file.toml')
        args = ('--config', path)
        missing = self.cli('once', *args)['results'][0]
        self.assertEqual((missing['status'], missing['reason_code']), ('fail', 'file_missing'))
        (self.root / 'data' / 'watch-dog-file' / 'ready.flag').touch()
        self.cli('once', *args)
        result = self.cli('status', *args)['checks'][0]['last_result']
        self.assertEqual((result['status'], result['reason_code']), ('ok', 'file_present'))
        history = self.cli('history', *args, '--check', 'ready-file', '--limit', 2)
        self.assertEqual([row['status'] for row in history['intervals']], ['ok', 'fail'])
