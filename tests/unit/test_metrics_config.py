import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from watch_dog.config import ConfigError, load_config
from watch_dog.metrics.config import (
    MetricsConfigError, default_metrics_config_path, effective_stages, load_metrics_config,
)


class MetricsConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, text, name='watch-dog-metrics.toml'):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def test_defaults_periods_stages_and_path_follow_the_config_file(self):
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        nested = self.root / 'nested'
        nested.mkdir()
        path = nested / 'watch-dog-metrics.toml'
        path.write_text('# defaults\n', encoding='utf-8')
        config = load_metrics_config(path)
        self.assertEqual(
            [group.interval_seconds for group in config.groups],
            [5, 5, 5, 60, 5, 5, 5, 5, 30, 3600])
        self.assertTrue(all(group.enabled for group in config.groups))
        self.assertIsNone(config.volume_include)
        self.assertIsNone(config.network_include)
        self.assertEqual(config.storage.retention_seconds, 31536000)
        self.assertEqual(
            [(stage.start_age_seconds, stage.bucket_seconds) for stage in config.storage.stages],
            [(0, 5), (14400, 10), (43200, 30), (86400, 60), (1296000, 300), (2592000, 1800)])
        self.assertEqual(config.storage.path, (nested / 'data' / 'watch-dog-metrics.sqlite3').resolve())
        self.assertFalse(config.storage.path.exists())
        with self.assertRaises(MetricsConfigError):
            default_metrics_config_path()

    def test_effective_profile_keeps_only_multiples_of_the_collection_period(self):
        stages = load_metrics_config(self.write('# defaults\n')).storage.stages
        self.assertEqual(
            [(stage.start_age_seconds, stage.bucket_seconds) for stage in effective_stages(5, stages)],
            [(0, 5), (14400, 10), (43200, 30), (86400, 60), (1296000, 300), (2592000, 1800)])
        self.assertEqual(
            [(stage.start_age_seconds, stage.bucket_seconds) for stage in effective_stages(60, stages)],
            [(0, 60), (1296000, 300), (2592000, 1800)])
        self.assertEqual(
            [(stage.start_age_seconds, stage.bucket_seconds) for stage in effective_stages(7, stages)],
            [(0, 7)])
        self.assertEqual(
            [(stage.start_age_seconds, stage.bucket_seconds) for stage in effective_stages(3600, stages)],
            [(0, 3600)])

    def test_invalid_periods_widths_and_unknown_keys_are_rejected(self):
        samples = [
            '[cpu]\ninterval_seconds=0\n',
            '[cpu]\ninterval_seconds=-5\n',
            '[cpu]\ninterval_seconds=1.5\n',
            '[cpu]\ninterval_seconds=true\n',
            '[cpu]\ninterval_seconds="5"\n',
            '[cpu]\nenabled="yes"\n',
            'extra=1\n',
            '[cpu]\ncolor="red"\n',
            '[storage]\nretention_seconds=0\n',
            '[[storage.stages]]\nstart_age_seconds=10\nbucket_seconds=5\n'
            '[[storage.stages]]\nstart_age_seconds=0\nbucket_seconds=10\n',
            '[[storage.stages]]\nstart_age_seconds=0\nbucket_seconds=5\n'
            '[[storage.stages]]\nstart_age_seconds=10\nbucket_seconds=8\n',
            '[[storage.stages]]\nstart_age_seconds=0\nbucket_seconds=5\n'
            '[[storage.stages]]\nstart_age_seconds=10\nbucket_seconds=5\n',
            '[volumes]\ninclude="/tmp"\n',
            '[network]\ninclude="eth0"\n',
            '[network]\ninclude=[""]\n',
        ]
        for text in samples:
            with self.subTest(text=text):
                with self.assertRaises(MetricsConfigError):
                    load_metrics_config(self.write(text))

    def test_volume_include_normalizes_paths_and_keeps_an_empty_selection(self):
        config = load_metrics_config(self.write(
            '[volumes]\ninclude=["c:", "C:/Windows/", "C:\\\\Windows", "/", "/mnt/data/", '
            '"/mnt/foo/../data", "D:"]\n'))
        self.assertEqual(config.volume_include, ('C:\\', 'C:\\Windows', '/', '/mnt/data', 'D:\\'))
        empty = load_metrics_config(self.write('[volumes]\ninclude=[]\n'))
        self.assertEqual(empty.volume_include, ())
        network = load_metrics_config(self.write('[network]\ninclude=["lo", "eth0", "Eth0"]\n'))
        self.assertEqual(network.network_include, ('lo', 'eth0'))
        self.assertEqual(load_metrics_config(self.write('[network]\ninclude=[]\n')).network_include, ())
        selection = load_metrics_config(self.write(
            '[disk]\ninclude=["sda"]\n[network]\nexternal=["eth0"]\ndocker=[]\n'))
        self.assertEqual(selection.disk_include, ('sda',))
        self.assertEqual(selection.network_external, ('eth0',))
        self.assertEqual(selection.network_docker, ())
        absent = load_metrics_config(self.write('[temperature]\nenabled=true\n'))
        self.assertEqual(absent.temperature_exclude, ())
        empty = load_metrics_config(self.write('[temperature]\nexclude=[]\n'))
        self.assertEqual(empty.temperature_exclude, ())
        chosen = load_metrics_config(self.write(
            '[temperature]\nexclude=["temp:nouveau:0", "temp:nouveau:0", " temp:k10temp:Tctl "]\n'))
        self.assertEqual(chosen.temperature_exclude, ('temp:nouveau:0', 'temp:k10temp:Tctl'))
        for text in (
            '[temperature]\nexclude="temp:nouveau:0"\n',
            '[temperature]\nexclude=[""]\n',
            '[temperature]\nexclude=[" "]\n',
        ):
            with self.subTest(text=text):
                with self.assertRaises(MetricsConfigError):
                    load_metrics_config(self.write(text))
        for token in ('data', 'C:relative', '//server/share', '\\\\server\\share', '/../etc'):
            with self.subTest(token=token):
                with self.assertRaises(MetricsConfigError):
                    load_metrics_config(self.write('[volumes]\ninclude=[' + json.dumps(token) + ']\n'))

    def test_example_uses_its_own_database(self):
        example = Path(__file__).parents[2] / 'examples' / 'watch-dog-metrics.toml'
        config = load_metrics_config(example)
        self.assertEqual(config.storage.path.name, 'watch-dog-metrics.sqlite3')
        self.assertEqual(config.storage.path.parent.name, 'data')
        self.assertNotEqual(config.storage.path.name, 'watch-dog.sqlite3')

    def test_service_config_and_cli_stay_unchanged(self):
        service = self.write('project_id="test"\njournal_path="journal.db"\n', 'watch-dog.toml')
        loaded = load_config(service, require_runtime=False)
        self.assertEqual(loaded.project_id, 'test')
        with self.assertRaises(MetricsConfigError):
            load_metrics_config(service)
        metrics = self.write('[cpu]\ninterval_seconds=5\n')
        with self.assertRaises(ConfigError):
            load_config(metrics, require_runtime=False)
        result = subprocess.run(
            [sys.executable, '-m', 'watch_dog', 'config-check', '--config', str(service)],
            cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        empty = self.root / 'empty'
        empty.mkdir()
        missing = subprocess.run(
            [sys.executable, '-m', 'watch_dog.metrics', 'run'],
            cwd=empty, capture_output=True, text=True, timeout=30)
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertIn('watch-dog-metrics.toml', missing.stderr)
        rejected = subprocess.run(
            [sys.executable, '-m', 'watch_dog.metrics', 'run', '--config', str(self.write('[cpu]\ninterval_seconds=0\n'))],
            cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        self.assertFalse((self.root / 'data' / 'watch-dog-metrics.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()
