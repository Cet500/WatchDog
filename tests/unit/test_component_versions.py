"""The release check runs on a checkout, not inside a collector."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from tools import check_versions as check
from watch_dog import __version__
from watch_dog.versions import COMPONENTS


ROOT = Path(__file__).resolve().parents[2]
COLLECTORS = {'core', 'metrics', 'processes'}


def files(version='1.0.0', entries=None):
    entries = deepcopy(COMPONENTS if entries is None else entries)
    return {
        'pyproject.toml': f'[project]\nname="watch-dog-core"\nversion="{version}"\n',
        'uv.lock': f'[[package]]\nname="watch-dog-core"\nversion="{version}"\n',
        'watch_dog/__init__.py': f'__version__ = "{version}"\n',
        'watch_dog/versions.py': f'COMPONENTS = {entries!r}\n',
    }


class VersionChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.owners = check.dependents(ROOT)

    def test_release_and_package_metadata_match_even_without_git(self):
        current = check.read_manifest(lambda path: (ROOT / path).read_text(encoding='utf-8'))
        self.assertEqual(current.version, __version__)
        self.assertEqual(current.components, COMPONENTS)

    def test_separate_helpers_and_shared_imports(self):
        for path, clients in (
            ('processes/runner.py', {'processes'}),
            ('metrics/runner.py', {'metrics'}),
            ('config_editor/terminal.py', {'config_editor'}),
            ('processes/screen.py', {'visual'}),
            ('metrics/screen.py', {'visual'}),
            ('diagnostics.py', COLLECTORS),
            ('terminal_output.py', {'visual', 'config_editor'}),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.owners['watch_dog/' + path], clients)
        self.assertLessEqual({'core', 'metrics'}, self.owners['watch_dog/metrics/volumes_linux.py'])
        self.assertLessEqual(COLLECTORS | {'visual'}, self.owners['watch_dog/storage.py'])

    def test_imports_also_load_each_parent_package(self):
        for component in ('metrics', 'processes'):
            key = f'watch_dog/{component}/__init__.py'
            self.assertLessEqual({component, 'visual'}, self.owners[key])
        self.assertEqual(self.owners['watch_dog/__init__.py'], set(COMPONENTS))

    def test_downgrades_and_version_only_changes(self):
        previous = files('1.0.1')
        self.assertEqual(self.report(previous, files())['review'], ['package'])
        bumped = deepcopy(COMPONENTS)
        bumped['metrics']['version'] = '8.0.0'
        report = self.report(files(entries=bumped), files('1.1.0'))
        self.assertIn('metrics', report['review'])

    def test_changed_init_code_is_not_confused_with_a_version_only_change(self):
        inputs = files('1.0.1')
        inputs['watch_dog/__init__.py'] += 'ENABLED = True\n'
        report = self.report(files(), inputs, *inputs)
        self.assertEqual(set(report['review']), set(COMPONENTS))

    def report(self, old, new, *paths):
        return check.compare(check.read_manifest(old.get, legacy=True),
                             check.read_manifest(new.get), paths, self.owners)

    def test_only_changed_collector_needs_a_bump(self):
        before = files()
        entries = deepcopy(COMPONENTS)
        entries['processes']['version'] = '8.0.0'
        after = files('2.0.0', entries)
        report = self.report(before, after, *after, 'watch_dog/processes/runner.py')
        self.assertEqual(report['review'], [])
        self.assertEqual(list(report['affected']), ['processes'])

    def test_detects_missed_shared_bump_and_lesser_package_bump(self):
        entries = deepcopy(COMPONENTS)
        entries['processes']['version'] = '8.0.0'
        report = self.report(files(), files('1.0.1', entries), 'watch_dog/diagnostics.py')
        self.assertEqual(set(report['affected']), COLLECTORS)
        self.assertEqual(set(report['review']), {'core', 'metrics', 'package'})

    def test_format_only_change_requires_review_and_unknown_code_is_conservative(self):
        entries = deepcopy(COMPONENTS)
        entries['metrics']['reader_contract'] = 'v9'
        report = self.report(files(), files(entries=entries), 'watch_dog/versions.py')
        self.assertIn('metrics', report['review'])
        for path in ('watch_dog/not_yet_classified.py', 'watch_dog/removed.py'):
            report = self.report(files(), files(), path)
            self.assertLessEqual(set(COMPONENTS), set(report['review']))

    def test_dependencies_are_distinguished_from_package_version_only(self):
        before, after = files(), files('1.0.1')
        self.assertEqual(self.report(before, after, *after)['affected'], {})
        after['uv.lock'] += '[[package]]\nname="psutil"\nversion="7.0.0"\n'
        self.assertLessEqual(COLLECTORS, set(self.report(before, after, *after)['review']))
        self.assertEqual(self.report(before, before, 'docs/README.md', 'tests/test_demo.py')['review'], [])

    def test_unknown_legacy_versions_are_not_the_package_version(self):
        before = files()
        del before['watch_dog/versions.py']
        report = self.report(before, files('1.1.0'), 'watch_dog/diagnostics.py')
        self.assertIsNone(report['previous_components'])
        self.assertEqual(report['review'], [])
        with self.assertRaises(ValueError):
            check.read_manifest(before.get)

    def test_invalid_component_versions_and_inconsistent_metadata_are_rejected(self):
        for wrong in ('1.3', '2.1.bad', '0.1.01', True, None):
            entries = deepcopy(COMPONENTS)
            entries['core']['version'] = wrong
            with self.subTest(value=wrong), self.assertRaises(ValueError):
                check.read_manifest(files(entries=entries).get)
        for path in ('uv.lock', 'pyproject.toml', 'watch_dog/__init__.py'):
            inputs = files()
            inputs[path] = files('1.1.0')[path]
            with self.subTest(path=path), self.assertRaises(ValueError):
                check.read_manifest(inputs.get)

    def test_old_code_is_data_only(self):
        inputs = files()
        inputs['watch_dog/versions.py'] += 'raise RuntimeError("do not run")\n'
        self.assertEqual(check.read_manifest(inputs.get).components, COMPONENTS)
        inputs['watch_dog/versions.py'] = 'COMPONENTS = dict()\n'
        with self.assertRaises(ValueError):
            check.read_manifest(inputs.get)

    def test_metadata_check_can_run_without_git_or_a_checkout(self):
        out = StringIO()
        with patch.object(check, '_git', side_effect=AssertionError), redirect_stdout(out):
            self.assertEqual(check.main(['--json']), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report['status'], 'ok')
        self.assertEqual(report['components'], COMPONENTS)
        self.assertNotIn('base_commit', report)

    def test_cli_handles_missing_base_and_untracked_code(self):
        sha = 'a' * 40

        def fake_git(command, *args):
            if command == 'rev-parse':
                return str(ROOT) if '--show-toplevel' in args else sha
            if command == 'ls-tree':
                return check.REGISTRY
            if command == 'cat-file':
                return (ROOT / args[-1].split(':', 1)[1]).read_text(encoding='utf-8')
            if command == 'diff':
                return 'watch_dog/processes/runner.py\0'
            if command == 'ls-files':
                return 'watch_dog/metrics/runner.py\0'
            raise AssertionError(command)

        out = StringIO()
        with patch.object(check, '_git', side_effect=fake_git), redirect_stdout(out):
            self.assertEqual(check.main(['--base', 'previous', '--json']), 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report['base_commit'], sha)
        self.assertEqual(set(report['review']), {'metrics', 'processes', 'package'})
        self.assertEqual(report['status'], 'review')
        out = StringIO()
        with patch.object(check, '_git', side_effect=ValueError('bad ref')), redirect_stdout(out):
            self.assertEqual(check.main(['--base', 'missing', '--json']), 2)
        self.assertEqual(json.loads(out.getvalue())['status'], 'error')

    def test_empty_base_cannot_silently_skip_comparison(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(check.main(['--base', '', '--json']), 2)
        self.assertEqual(json.loads(out.getvalue())['status'], 'error')
