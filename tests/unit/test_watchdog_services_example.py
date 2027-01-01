"""Load the Linux self-monitoring example without contacting systemd."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import unittest

from watch_dog.cli import main
from watch_dog.config_catalog import configuration_catalog
from watch_dog.processes.config import load_processes_config


EXAMPLES = Path(__file__).resolve().parents[2] / 'examples'


class FirstRunExampleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.samples = self.root / 'examples'
        self.samples.mkdir()

    def copy(self, name):
        return Path(shutil.copyfile(EXAMPLES / name, self.samples / name))

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main([*map(str, args)])
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        return code, out.getvalue(), err.getvalue()

    def test_self_linux_example_fields_paths_and_linux_load(self):
        path = self.copy('watch-dog-self-linux.toml')
        raw = tomllib.loads(path.read_text(encoding='utf-8'))
        catalog = configuration_catalog()['modules']['processes']
        self.assertTrue(set(raw) <= set(catalog['root_fields']))
        self.assertTrue(set(raw['storage']) <= set(catalog['tables']['storage']))
        self.assertTrue(set(raw['cgroup_io']) <= set(catalog['tables']['cgroup_io']))
        for rule in raw['rules']:
            self.assertTrue(set(rule) <= set(catalog['tables']['rules']))
        config = load_processes_config(path, platform='linux')
        expected = (self.root / 'data' / 'watch-dog-self-linux.sqlite3').resolve()
        self.assertEqual(config.storage.path, expected)
        self.assertEqual(config.project_id, 'example')
        self.assertTrue(config.tracked.enabled)
        self.assertTrue(config.census.enabled)
        self.assertEqual(config.census.mode, 'scanner')
        self.assertFalse(config.docker.enabled)
        self.assertTrue(config.cgroup_io.enabled)
        self.assertEqual(
            [(rule.id, rule.systemd_unit, rule.executable) for rule in config.rules],
            [
                ('watch-dog', 'watch-dog.service', None),
                ('watch-dog-metrics', 'watch-dog-metrics.service', None),
                ('watch-dog-processes', 'watch-dog-processes.service', None),
            ],
        )
        self.assertFalse(expected.exists())
        self.assertFalse(expected.parent.exists())

    def test_self_linux_config_check_cli_and_no_implicit_storage_write(self):
        path = self.copy('watch-dog-self-linux.toml')
        before = path.read_bytes()
        expected = (self.root / 'data' / 'watch-dog-self-linux.sqlite3').resolve()
        code, out, err = self.cli('config-check', 'processes', '--config', path, '--json')
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(expected.exists())
        self.assertFalse(expected.parent.exists())
        if sys.platform == 'win32':
            self.assertEqual(code, 2, err)
            self.assertIn('absolute executable path is required on windows', err)
            self.assertEqual(out, '')
            return
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload, {'valid': True, 'module': 'processes', 'storage_path': str(expected)})
