import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class EntrypointTests(unittest.TestCase):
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
