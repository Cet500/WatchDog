import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class EntrypointTests(unittest.TestCase):
    def test_config_catalog_without_local_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, str(ROOT / 'main.py'), 'config-catalog'],
                cwd=tmp, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        catalog = json.loads(result.stdout)
        self.assertEqual(catalog['version'], 1)
        modules = catalog['modules']
        self.assertEqual(set(modules), {'core', 'metrics', 'processes'})
        self.assertEqual(modules['core']['default_file'], 'watch-dog.toml')
        self.assertIn('password_env', modules['core']['check_kinds']['mysql'])
        self.assertIn('warn_after_ms', modules['core']['tables']['checks'])
        self.assertEqual(modules['metrics']['default_file'], 'watch-dog-metrics.toml')
        self.assertEqual(
            modules['metrics']['tables']['network'],
            ['docker', 'enabled', 'external', 'include', 'interval_seconds'],
        )
        self.assertEqual(modules['processes']['default_file'], 'watch-dog-processes.toml')
        self.assertIn('systemd_unit', modules['processes']['tables']['rules'])

    def test_default_config_and_explicit_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = [sys.executable, str(ROOT / 'main.py'), 'config-check', '--json']
            missing = subprocess.run(entry, cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(missing.returncode, 2)
            self.assertIn('watch-dog.toml', missing.stderr)

            (root / 'watch-dog.toml').write_text('project_id="default"\n')
            (root / 'alternate.toml').write_text('project_id="alternate"\n')
            examples = root / 'examples'
            examples.mkdir()
            (examples / 'demo.toml').write_text('project_id="demo"\n')
            for pointer, options, project in (
                (None, [], 'default'),
                ('examples/demo.toml', [], 'demo'),
                ('missing.toml', ['--config', 'alternate.toml'], 'alternate'),
            ):
                with self.subTest(project=project):
                    if pointer:
                        (root / '.watch-dog-config').write_text(pointer + '\n')
                    result = subprocess.run(entry + options, cwd=root, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)['project_id'], project)

    def invoke(self, entry, command, config):
        return subprocess.run([sys.executable, *entry, command, '--config', str(config), '--json'],
                              cwd=ROOT, capture_output=True, text=True, timeout=10)

    def test_same_validation_observations_and_history(self):
        entries = ([str(ROOT / 'main.py')], ['-m', 'watch_dog'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'config.toml'
            config.write_text('project_id="entrypoints"\njournal_path="data/journal.db"\n'
                              '[[checks]]\nid="missing-file"\nkind="file"\npath="missing"\n')
            outputs = [self.invoke(entry, 'config-check', config) for entry in entries]
            self.assertEqual([p.returncode for p in outputs], [0, 0])
            self.assertEqual(outputs[0].stdout, outputs[1].stdout)
            self.assertEqual(outputs[0].stderr, outputs[1].stderr)
            observations = []
            for entry in entries:
                result = self.invoke(entry, 'once', config)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                for item in data['results']:
                    item.pop('duration_ms')
                observations.append(data)
            self.assertEqual(observations[0], observations[1])
            self.assertEqual(observations[0]['results'][0]['status'], 'fail')
            for command in ('status', 'history'):
                outputs = [self.invoke(entry, command, config) for entry in entries]
                self.assertEqual([p.returncode for p in outputs], [0, 0])
                values = [json.loads(p.stdout) for p in outputs]
                for value in values:
                    value.pop('generated_at', None)
                self.assertEqual(values[0], values[1])
                if command == 'history':
                    self.assertEqual(len(values[0]['intervals']), 1)
                    self.assertEqual(values[0]['intervals'][0]['samples_count'], 2)

    def test_same_configuration_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'bad.toml'
            config.write_text('project_id="entrypoints"\ninterval_seconds=-1\n')
            outputs = [self.invoke(entry, 'run', config)
                       for entry in ([str(ROOT / 'main.py')], ['-m', 'watch_dog'])]
            self.assertEqual([p.returncode for p in outputs], [2, 2])
            self.assertEqual(outputs[0].stdout, outputs[1].stdout)
            self.assertEqual(outputs[0].stderr, outputs[1].stderr)


if __name__ == '__main__':
    unittest.main()
