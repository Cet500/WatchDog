"""Load small-VPS examples with real parsers; do not collect or store."""
from pathlib import Path
import shutil
import tempfile
import unittest

from watch_dog.config import load_config
from watch_dog.metrics.config import GROUPS, load_metrics_config


ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / 'examples' / 'small-vps'
METRICS_ON = {'cpu': 60, 'memory': 60, 'swap': 60, 'volumes': 300}


def exec_config(text):
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('ExecStart=') and '--config' in line:
            return line.split('--config', 1)[1].strip().replace('\\', '/')
    raise AssertionError('unit ExecStart has no --config')


class SmallVpsProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.samples = self.root / 'examples' / 'small-vps'
        shutil.copytree(EXAMPLES, self.samples)

    def test_core_identity_period_and_enabled_sources(self):
        config = load_config(self.samples / 'core.toml', require_runtime=False)
        self.assertEqual(config.project_id, 'small-vps')
        self.assertEqual((config.interval_seconds, config.gap_seconds), (300, 600))
        self.assertEqual(
            [(item.kind, item.enabled) for item in config.checks],
            [('disk', True), ('http', False)],
        )
        self.assertFalse(config.journal_path.exists())
        self.assertFalse((self.root / 'data').exists())

    def test_metrics_period_and_enabled_sources(self):
        config = load_metrics_config(self.samples / 'metrics.toml')
        self.assertEqual(
            {group.name: group.interval_seconds for group in config.groups if group.enabled},
            METRICS_ON,
        )
        for name in GROUPS:
            with self.subTest(group=name):
                self.assertIs(config.group(name).enabled, name in METRICS_ON)
        self.assertEqual(config.volume_include, ('/',))
        self.assertFalse(config.storage.path.exists())
        self.assertFalse((self.root / 'data').exists())

    def test_mysql_example_disabled_without_passwords(self):
        config = load_config(self.samples / 'mysql.toml', require_runtime=False)
        self.assertEqual(config.project_id, 'small-vps-mysql')
        self.assertEqual(config.interval_seconds, 300)
        mysql = next(item for item in config.checks if item.kind == 'mysql')
        self.assertFalse(mysql.enabled)
        self.assertIn('password_env', mysql.options)
        self.assertNotIn('password', mysql.options)
        env_name = mysql.options['password_env']
        secret_lines = [
            line.strip()
            for line in (self.samples / 'secrets.env.example').read_text(encoding='utf-8').splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        self.assertEqual(secret_lines, [f'{env_name}='])
        for path in sorted(self.samples.iterdir()):
            text = path.read_text(encoding='utf-8')
            with self.subTest(file=path.name):
                self.assertNotRegex(text, r'(?im)^\s*password\s*=')
                self.assertNotRegex(text, rf'(?m)^{env_name}=.+')
        self.assertFalse(config.journal_path.exists())

    def test_units_use_matching_files_without_collecting(self):
        core_target = exec_config((self.samples / 'watch-dog.service').read_text(encoding='utf-8'))
        metrics_target = exec_config(
            (self.samples / 'watch-dog-metrics.service').read_text(encoding='utf-8'))
        self.assertTrue(core_target.endswith('/examples/small-vps/core.toml'))
        self.assertTrue(metrics_target.endswith('/examples/small-vps/metrics.toml'))
        load_config(self.samples / 'core.toml', require_runtime=False)
        load_metrics_config(self.samples / 'metrics.toml')
        self.assertFalse((self.root / 'data').exists())
        self.assertFalse((self.samples / 'core.toml').with_suffix('.sqlite3').exists())
