"""Dense and native layouts share one observer.

Relative journal, check, and command paths follow the TOML file. Absolute paths
are used as given. The process working directory does not select either.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def quote(value):
    return json.dumps(str(value))


class LayoutEquivalenceTests(unittest.TestCase):
    def invoke(self, entry, command, config, cwd):
        return subprocess.run(
            [sys.executable, *entry, command, '--config', str(config), '--json'],
            cwd=cwd, capture_output=True, text=True, timeout=30)

    def signatures(self, payload):
        rows = []
        for item in payload['results']:
            detail = '' if item['check_id'] == 'disk' else item['detail']
            rows.append((item['check_id'], item['status'], item['reason_code'], detail))
        return rows

    def test_relative_and_absolute_layouts_match_from_another_directory(self):
        from watch_dog.config import load_config
        entries = ([str(ROOT / 'main.py')], ['-m', 'watch_dog'])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            elsewhere = base / 'elsewhere'
            (elsewhere / 'data').mkdir(parents=True)
            (elsewhere / 'markers').mkdir()
            dense = base / 'dense'
            (dense / 'markers').mkdir(parents=True)
            (dense / 'markers' / 'present.txt').write_text('ok', encoding='utf-8')
            adapters = dense / 'adapters'
            adapters.mkdir()
            script = adapters / 'probe.py'
            script.write_text(
                'import json, os\n'
                'print(json.dumps({"kind":"watch_dog.probe","version":1,"status":"ok",'
                '"reason_code":"cwd_ok","detail":os.getcwd()}))\n',
                encoding='utf-8')
            dense_cfg = dense / 'watch-dog.toml'
            dense_cfg.write_text(
                'project_id="layout"\n'
                'journal_path="data/watch-dog.sqlite3"\n'
                'interval_seconds=300\ngap_seconds=600\n'
                '[[checks]]\nid="present"\nkind="file"\npath="markers/present.txt"\n'
                '[[checks]]\nid="missing"\nkind="file"\npath="markers/missing.txt"\n'
                '[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=0\nmin_free_bytes=0\n'
                '[[checks]]\nid="adapter"\nkind="command"\n'
                f'argv={json.dumps([sys.executable, str(script)])}\n'
                'cwd="adapters"\n',
                encoding='utf-8')
            journal = (base / 'var' / 'lib' / 'watch-dog.sqlite3').resolve()
            native_cfg = base / 'etc' / 'watch-dog.toml'
            native_cfg.parent.mkdir()
            native_cfg.write_text(
                'project_id="layout"\n'
                f'journal_path={quote(journal)}\n'
                'interval_seconds=300\ngap_seconds=600\n'
                '[[checks]]\nid="present"\nkind="file"\n'
                f'path={quote((dense / "markers" / "present.txt").resolve())}\n'
                '[[checks]]\nid="missing"\nkind="file"\n'
                f'path={quote((dense / "markers" / "missing.txt").resolve())}\n'
                '[[checks]]\nid="disk"\nkind="disk"\n'
                f'path={quote(dense.resolve())}\nmin_free_pct=0\nmin_free_bytes=0\n'
                '[[checks]]\nid="adapter"\nkind="command"\n'
                f'argv={json.dumps([sys.executable, str(script)])}\n'
                f'cwd={quote(adapters.resolve())}\n',
                encoding='utf-8')
            previous = Path.cwd()
            os.chdir(elsewhere)
            try:
                dense_loaded = load_config(dense_cfg)
                native_loaded = load_config(native_cfg)
            finally:
                os.chdir(previous)
            self.assertEqual(dense_loaded.journal_path, (dense / 'data' / 'watch-dog.sqlite3').resolve())
            self.assertEqual(native_loaded.journal_path, journal)
            self.assertEqual(dense_loaded.checks[0].options['path'], str((dense / 'markers' / 'present.txt').resolve()))
            self.assertEqual(native_loaded.checks[0].options['path'], str((dense / 'markers' / 'present.txt').resolve()))
            self.assertEqual(dense_loaded.checks[3].options['cwd'], str((dense / 'adapters').resolve()))
            self.assertEqual(native_loaded.checks[3].options['cwd'], str((dense / 'adapters').resolve()))

            seen = {}
            layouts = (
                ('dense', dense_cfg, dense / 'data' / 'watch-dog.sqlite3'),
                ('native', native_cfg, journal),
            )
            for name, config, journal_path in layouts:
                for entry in entries:
                    checked = self.invoke(entry, 'config-check', config, elsewhere)
                    self.assertEqual(checked.returncode, 0, checked.stderr)
                    self.assertEqual(checked.stderr, '')
                    self.assertTrue(json.loads(checked.stdout)['valid'])
                first = self.invoke(entries[0], 'once', config, elsewhere)
                second = self.invoke(entries[1], 'once', config, elsewhere)
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertIn('watch-dog: pass', first.stderr)
                self.assertIn('watch-dog: pass', second.stderr)
                self.assertNotIn('watch-dog:', first.stdout)
                self.assertNotIn('watch-dog:', second.stdout)
                left = self.signatures(json.loads(first.stdout))
                right = self.signatures(json.loads(second.stdout))
                self.assertEqual(left, right)
                seen[name] = left
                self.assertTrue(journal_path.is_file(), journal_path)
                self.assertFalse((elsewhere / 'data' / 'watch-dog.sqlite3').exists())
                history = self.invoke(entries[0], 'history', config, base)
                status = self.invoke(entries[1], 'status', config, base)
                self.assertEqual(history.returncode, 0, history.stderr)
                self.assertEqual(status.returncode, 0, status.stderr)
                intervals = json.loads(history.stdout)['intervals']
                self.assertEqual(sorted(row['check_id'] for row in intervals), ['adapter', 'disk', 'missing', 'present'])
                self.assertTrue(all(row['samples_count'] == 2 for row in intervals))
                snapshot = json.loads(status.stdout)
                self.assertEqual(snapshot['journal_state'], 'ready')
                self.assertEqual(snapshot['project_id'], 'layout')
            self.assertEqual(seen['dense'], seen['native'])
            self.assertEqual(
                [(item[0], item[1], item[2]) for item in seen['dense']],
                [
                    ('present', 'ok', 'file_present'),
                    ('missing', 'fail', 'file_missing'),
                    ('disk', 'ok', 'space_ok'),
                    ('adapter', 'ok', 'cwd_ok'),
                ])

    def test_missing_command_directory_fails_away_from_its_config(self):
        entries = ([str(ROOT / 'main.py')], ['-m', 'watch_dog'])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            install = base / 'install'
            install.mkdir()
            elsewhere = base / 'elsewhere'
            elsewhere.mkdir()
            config = install / 'watch-dog.toml'
            config.write_text(
                'project_id="layout"\njournal_path="data/watch-dog.sqlite3"\n'
                '[[checks]]\nid="adapter"\nkind="command"\n'
                f'argv={json.dumps([sys.executable])}\ncwd="adapters"\n',
                encoding='utf-8')
            outputs = [self.invoke(entry, 'config-check', config, elsewhere) for entry in entries]
            self.assertEqual([item.returncode for item in outputs], [2, 2])
            self.assertEqual(outputs[0].stdout, outputs[1].stdout)
            self.assertEqual(outputs[0].stderr, outputs[1].stderr)
            self.assertIn('command.cwd', outputs[0].stderr)
            self.assertFalse((install / 'data' / 'watch-dog.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()
