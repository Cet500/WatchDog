"""Load the Windows and Linux light Metrics profiles from temporary copies."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import tomllib
import unittest

from watch_dog.cli import main
from watch_dog.metrics.config import GROUPS, load_metrics_config


EXAMPLES = Path(__file__).resolve().parents[2] / 'examples'
ENABLED = {'cpu': 30, 'memory': 30, 'volumes': 300}


class LightMetricsProfileTests(unittest.TestCase):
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
            code = main([*map(str, args), '--json'])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def assert_light_profile(self, path, include, storage):
        raw = tomllib.loads(path.read_text(encoding='utf-8'))
        config = load_metrics_config(path)
        self.assertEqual(
            {group.name: group.interval_seconds for group in config.groups if group.enabled},
            ENABLED,
        )
        for name in GROUPS:
            with self.subTest(profile=path.name, group=name):
                self.assertIs(raw[name]['enabled'], name in ENABLED)
        self.assertEqual(config.volume_include, include)
        self.assertEqual(config.storage.retention_seconds, 30 * 86400)
        self.assertEqual(config.storage.path, storage)
        self.assertFalse(storage.exists())
        self.assertFalse(storage.parent.exists())
        before = path.read_bytes()
        result = self.cli('config-check', 'metrics', '--config', path)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(result['storage_path'], str(storage))
        self.assertFalse(storage.exists())
        self.assertFalse(storage.parent.exists())
        return config

    def test_windows_and_linux_light_profiles_load_from_temporary_paths(self):
        windows = self.copy('metrics-minimal.toml')
        linux = self.copy('metrics-minimal-linux.toml')
        windows_db = self.root / 'data' / 'metrics-minimal' / 'metrics.sqlite3'
        linux_db = self.root / 'data' / 'metrics-minimal-linux' / 'metrics.sqlite3'
        windows_config = self.assert_light_profile(windows, ('C:\\',), windows_db)
        linux_config = self.assert_light_profile(linux, ('/',), linux_db)
        self.assertNotEqual(windows_config.storage.path, linux_config.storage.path)
        self.assertNotEqual(windows_config.volume_include, linux_config.volume_include)
        self.assertNotIn('/', windows_config.volume_include)
        self.assertNotIn('C:\\', linux_config.volume_include)
