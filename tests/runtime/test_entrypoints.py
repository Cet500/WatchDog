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


class ConfigEditEntrypointTests(unittest.TestCase):
    def run_edit(self, args, cwd, entry='main'):
        if entry == 'main':
            command = [sys.executable, str(ROOT / 'main.py'), 'config-edit', *args]
        else:
            command = [sys.executable, '-m', 'watch_dog', 'config-edit', *args]
        return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=15)

    def test_help_lists_modules_and_config(self):
        result = self.run_edit(['--help'], ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--config', result.stdout)
        for word in ('core', 'metrics', 'processes'):
            self.assertIn(word, result.stdout)
        top = subprocess.run(
            [sys.executable, str(ROOT / 'main.py'), '--help'],
            cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(top.returncode, 0, top.stderr)
        self.assertIn('config-edit', top.stdout)

    def test_core_without_arguments_reports_the_default_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'watch-dog.toml'
            config.write_bytes(b'project_id = "core"\n')
            before = sorted(path.name for path in root.iterdir())
            result = self.run_edit([], root)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn('not a terminal', result.stderr)
            self.assertIn('watch-dog.toml', result.stderr)
            self.assertEqual(config.read_bytes(), b'project_id = "core"\n')
            self.assertEqual(sorted(path.name for path in root.iterdir()), before)

    def test_pointer_metrics_processes_and_explicit_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / 'nested'
            nested.mkdir()
            pointed = nested / 'demo.toml'
            pointed.write_text('project_id = "pointed"\n', encoding='utf-8')
            (root / '.watch-dog-config').write_text('nested/demo.toml\n', encoding='utf-8')
            (root / 'watch-dog.toml').write_text('project_id = "default"\n', encoding='utf-8')
            metrics = root / 'watch-dog-metrics.toml'
            processes = root / 'watch-dog-processes.toml'
            explicit = root / 'other.toml'
            metrics.write_text('storage = {}\n', encoding='utf-8')
            processes.write_text('project_id = "procs"\n', encoding='utf-8')
            explicit.write_text('project_id = "explicit"\n', encoding='utf-8')
            snapshots = {path: path.read_bytes() for path in (pointed, metrics, processes, explicit)}

            pointed_result = self.run_edit([], root)
            self.assertEqual(pointed_result.returncode, 2, pointed_result.stderr)
            self.assertIn('not a terminal', pointed_result.stderr)
            self.assertIn('demo.toml', pointed_result.stderr)
            self.assertNotIn('watch-dog.toml', pointed_result.stderr.replace('demo.toml', ''))

            core_result = self.run_edit(['core'], root)
            self.assertIn('demo.toml', core_result.stderr)

            metrics_result = self.run_edit(['metrics'], root)
            self.assertEqual(metrics_result.returncode, 2, metrics_result.stderr)
            self.assertIn('watch-dog-metrics.toml', metrics_result.stderr)
            self.assertNotIn('demo.toml', metrics_result.stderr)

            processes_result = self.run_edit(['processes'], root)
            self.assertEqual(processes_result.returncode, 2, processes_result.stderr)
            self.assertIn('watch-dog-processes.toml', processes_result.stderr)

            override = self.run_edit(['core', '--config', 'other.toml'], root)
            self.assertEqual(override.returncode, 2, override.stderr)
            self.assertIn('other.toml', override.stderr)
            self.assertNotIn('demo.toml', override.stderr)

            missing = self.run_edit(['metrics', '--config', 'missing.toml'], root)
            self.assertEqual(missing.returncode, 2)
            self.assertIn('missing.toml', missing.stderr)
            self.assertIn('--config', missing.stderr)
            self.assertFalse((root / 'missing.toml').exists())
            for path, payload in snapshots.items():
                self.assertEqual(path.read_bytes(), payload)

    def test_module_entry_matches_main_without_a_tty(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'watch-dog.toml'
            config.write_text('project_id = "entry"\n', encoding='utf-8')
            args = ['--config', str(config)]
            main = self.run_edit(args, ROOT, entry='main')
            module = self.run_edit(args, ROOT, entry='module')
            self.assertEqual(main.returncode, 2, main.stderr)
            self.assertEqual(module.returncode, 2, module.stderr)
            self.assertEqual(main.stderr, module.stderr)
            self.assertIn('not a terminal', main.stderr)
            self.assertIn(str(config), main.stderr)
            self.assertEqual(config.read_text(encoding='utf-8'), 'project_id = "entry"\n')


if __name__ == '__main__':
    unittest.main()
