import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import watch_dog
import watch_dog.build_info as build_info_mod


SHA1 = 'a' * 40
SHA256 = 'b' * 64
OTHER = 'c' * 40


class _FakeDist:
    def __init__(self, init_path, direct_url=None, name='watch-dog-core'):
        self._init_path = Path(init_path)
        self._direct_url = direct_url
        self.metadata = {'Name': name}

    def locate_file(self, path):
        if str(path).replace('\\', '/') == 'watch_dog/__init__.py':
            return self._init_path
        return self._init_path.parent.parent / path

    def read_text(self, name):
        if name != 'direct_url.json' or self._direct_url is None:
            raise FileNotFoundError(name)
        return self._direct_url


class BuildInfoTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(build_info_mod, '_ARCHIVE_COMMIT', '$Format:%H$'))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.installed = self.root / 'site' / 'watch_dog'
        self.installed.mkdir(parents=True)
        (self.installed / '__init__.py').write_text('', encoding='utf-8')
        self._clear_cache()
        self.addCleanup(self._clear_cache)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('WATCH_DOG_BUILD_SHA', None)
        self.package_dir = patch.object(build_info_mod, '_package_dir', return_value=self.installed)
        self.package_dir.start()
        self.addCleanup(self.package_dir.stop)
        self.git = patch.object(
            build_info_mod.subprocess, 'run',
            side_effect=AssertionError('tests must not invoke git'))
        self.git_run = self.git.start()
        self.addCleanup(self.git.stop)
        self.dist = patch.object(build_info_mod.metadata, 'distribution',
                                 side_effect=build_info_mod.metadata.PackageNotFoundError('watch-dog-core'))
        self.dist.start()
        self.addCleanup(self.dist.stop)
        self.owners = patch.object(build_info_mod.metadata, 'packages_distributions', return_value={})
        self.owners.start()
        self.addCleanup(self.owners.stop)

    def _clear_cache(self):
        build_info_mod._cached = None

    def _info(self):
        self._clear_cache()
        return build_info_mod.build_info()

    def _checkout(self, *, git_marker='dir', project_name='watch-dog-core', pyproject=True):
        package = self.root / 'watch_dog'
        package.mkdir(exist_ok=True)
        (package / '__init__.py').write_text("__version__ = '0.1.0'\n", encoding='utf-8')
        if pyproject:
            (self.root / 'pyproject.toml').write_text(
                f'[project]\nname = "{project_name}"\nversion = "0.1.0"\n', encoding='utf-8')
        marker = self.root / '.git'
        if git_marker == 'dir':
            marker.mkdir(exist_ok=True)
        elif git_marker == 'file':
            marker.write_text('gitdir: /tmp/watchdog-worktree/git\n', encoding='utf-8')
        elif git_marker == 'broken':
            marker.write_text('not a gitfile\n', encoding='utf-8')
        return package

    def _allow_git(self, commit=SHA1, status='', toplevel=None):
        def run(command, **kwargs):
            self.assertNotIn('cwd', kwargs)
            self.assertEqual(command[0], 'git')
            self.assertIn('--no-optional-locks', command)
            self.assertIn('-C', command)
            env = kwargs.get('env') or {}
            self.assertFalse(any(key.upper().startswith('GIT_') and key != 'GIT_TERMINAL_PROMPT'
                                 for key in env))
            if 'rev-parse' in command:
                top = toplevel or command[command.index('-C') + 1]
                stdout = (str(top) + '\n' + commit + '\n').encode('utf-8')
            elif 'status' in command:
                stdout = status.encode('utf-8')
            else:
                raise AssertionError(command)
            return subprocess.CompletedProcess(command, 0, stdout, b'')
        self.git_run.side_effect = run
        return self.git_run

    def test_keys_and_version_from_package(self):
        info = self._info()
        self.assertEqual(set(info), {'version', 'git_commit', 'source', 'dirty'})
        self.assertEqual(info['version'], watch_dog.__version__)
        self.assertIsNone(info['git_commit'])
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['dirty'])
        self.git_run.assert_not_called()

    def test_result_has_no_paths_urls_or_raw_strings(self):
        os.environ['WATCH_DOG_BUILD_SHA'] = 'https://example.invalid/repo.git'
        info = self._info()
        blob = json.dumps(info)
        self.assertNotIn('http', blob)
        self.assertNotIn(str(self.root), blob)
        self.assertNotIn('example.invalid', blob)
        self.assertIsNone(info['git_commit'])

    def test_import_does_not_invoke_git(self):
        with patch.object(build_info_mod.subprocess, 'run',
                          side_effect=AssertionError('import must not invoke git')) as run:
            spec = importlib.util.spec_from_file_location('build_info_isolated', build_info_mod.__file__)
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
            run.assert_not_called()
        self.package_dir = patch.object(build_info_mod, '_package_dir', return_value=self.installed)
        self.package_dir.start()
        self.addCleanup(self.package_dir.stop)
        self._clear_cache()

    def test_cached_result_does_not_repeat_git(self):
        package = self._checkout()
        self._allow_git()
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            first = build_info_mod.build_info()
            second = build_info_mod.build_info()
        self.assertEqual(first, second)
        self.assertEqual(self.git_run.call_count, 2)

    def test_valid_env_sha_marks_build_sha_source(self):
        os.environ['WATCH_DOG_BUILD_SHA'] = SHA1.upper()
        info = self._info()
        self.assertEqual(info['git_commit'], SHA1)
        self.assertEqual(info['source'], 'build_sha')
        self.assertIsNone(info['dirty'])
        self.git_run.assert_not_called()

    def test_sha256_env_accepted(self):
        os.environ['WATCH_DOG_BUILD_SHA'] = SHA256
        info = self._info()
        self.assertEqual(info['git_commit'], SHA256)
        self.assertEqual(info['source'], 'build_sha')

    def test_invalid_env_sha_ignored(self):
        for value in ('abc', SHA1[:12], SHA1 + '0', 'g' * 40, ' ' + SHA1[:10], ''):
            with self.subTest(value=value):
                os.environ['WATCH_DOG_BUILD_SHA'] = value
                info = self._info()
                self.assertIsNone(info['git_commit'])
                self.assertEqual(info['source'], 'package')

    def test_checkout_git_identity_and_clean_tree(self):
        package = self._checkout()
        self._allow_git(commit=SHA1, status='')
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertEqual(info['git_commit'], SHA1)
        self.assertEqual(info['source'], 'git')
        self.assertIs(info['dirty'], False)
        command = self.git_run.call_args_list[0].args[0]
        self.assertEqual(command[0], 'git')
        self.assertIn('--no-optional-locks', command)
        self.assertEqual(command[command.index('-C') + 1], str(self.root))

    def test_worktree_git_file_is_accepted(self):
        package = self._checkout(git_marker='file')
        self._allow_git()
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertEqual(info['source'], 'git')
        self.assertEqual(info['git_commit'], SHA1)

    def test_dirty_tracked_and_untracked_code(self):
        package = self._checkout()
        for status in (' M watch_dog/cli.py\n', '?? watch_dog/new_module.py\n'):
            with self.subTest(status=status):
                self._allow_git(status=status)
                with patch.object(build_info_mod, '_package_dir', return_value=package):
                    info = self._info()
                self.assertIs(info['dirty'], True)
                self.assertEqual(info['source'], 'git')

    def test_foreign_pyproject_does_not_run_git(self):
        package = self._checkout(project_name='other-project')
        os.environ['WATCH_DOG_BUILD_SHA'] = SHA1
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.git_run.assert_not_called()
        self.assertEqual(info['source'], 'build_sha')
        self.assertEqual(info['git_commit'], SHA1)

    def test_missing_git_marker_skips_checkout(self):
        package = self._checkout(git_marker=None)
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.git_run.assert_not_called()
        self.assertEqual(info['source'], 'package')

    def test_git_env_is_stripped_and_cwd_unchanged(self):
        package = self._checkout()
        os.environ['GIT_DIR'] = str(self.root / 'foreign.git')
        os.environ['GIT_WORK_TREE'] = str(self.root / 'foreign')
        self._allow_git()
        before = os.getcwd()
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            self._info()
        self.assertEqual(os.getcwd(), before)
        env = self.git_run.call_args_list[0].kwargs['env']
        self.assertNotIn('GIT_DIR', env)
        self.assertNotIn('GIT_WORK_TREE', env)

    def test_git_timeout_falls_back_without_env_override_on_checkout(self):
        package = self._checkout()
        os.environ['WATCH_DOG_BUILD_SHA'] = OTHER
        self.git_run.side_effect = subprocess.TimeoutExpired(cmd='git', timeout=2)
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['git_commit'])
        self.assertEqual(info['version'], watch_dog.__version__)

    def test_abbreviated_git_sha_rejected(self):
        package = self._checkout()
        self._allow_git(commit=SHA1[:12])
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertIsNone(info['git_commit'])
        self.assertEqual(info['source'], 'package')

    def test_checkout_prefers_git_over_env(self):
        package = self._checkout()
        os.environ['WATCH_DOG_BUILD_SHA'] = OTHER
        self._allow_git(commit=SHA1)
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertEqual(info['git_commit'], SHA1)
        self.assertEqual(info['source'], 'git')

    def _install_direct_url(self, payload, *, name='watch-dog-core', owners=None, init_path=None):
        init_path = init_path or (self.installed / '__init__.py')
        dist = _FakeDist(init_path, direct_url=json.dumps(payload) if not isinstance(payload, str) else payload,
                         name=name)
        dist_patch = patch.object(build_info_mod.metadata, 'distribution', return_value=dist)
        owners_patch = patch.object(
            build_info_mod.metadata, 'packages_distributions',
            return_value={'watch_dog': owners if owners is not None else ['watch-dog-core']})
        dist_patch.start()
        owners_patch.start()
        self.addCleanup(dist_patch.stop)
        self.addCleanup(owners_patch.stop)
        return dist

    def test_direct_url_vcs_commit_when_package_owns_module(self):
        self._install_direct_url({
            'url': 'https://example.invalid/WatchDog.git',
            'vcs_info': {'vcs': 'git', 'commit_id': SHA1, 'requested_revision': 'main'},
        })
        info = self._info()
        self.assertEqual(info['git_commit'], SHA1)
        self.assertEqual(info['source'], 'direct_url')
        self.assertIsNone(info['dirty'])
        self.assertNotIn('example.invalid', json.dumps(info))
        self.git_run.assert_not_called()

    def test_direct_url_rejected_for_foreign_distribution(self):
        self._install_direct_url({
            'url': 'https://example.invalid/other.git',
            'vcs_info': {'vcs': 'git', 'commit_id': SHA1},
        }, name='other-project')
        info = self._info()
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['git_commit'])

    def test_direct_url_rejected_when_loaded_module_differs(self):
        foreign = self.root / 'other' / 'watch_dog' / '__init__.py'
        foreign.parent.mkdir(parents=True)
        foreign.write_text('', encoding='utf-8')
        self._install_direct_url({
            'vcs_info': {'vcs': 'git', 'commit_id': SHA1},
        }, init_path=foreign)
        info = self._info()
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['git_commit'])

    def test_direct_url_rejects_short_or_non_git_commit(self):
        cases = [
            {'vcs_info': {'vcs': 'git', 'commit_id': SHA1[:8]}},
            {'vcs_info': {'vcs': 'hg', 'commit_id': SHA1}},
            {'archive_info': {'hash': 'sha256=' + SHA256}},
            {'dir_info': {'editable': True}},
            'not-json',
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                self._install_direct_url(payload)
                info = self._info()
                self.assertIsNone(info['git_commit'])
                self.assertEqual(info['source'], 'package')

    def test_env_sha_preferred_over_direct_url(self):
        os.environ['WATCH_DOG_BUILD_SHA'] = OTHER
        self._install_direct_url({
            'vcs_info': {'vcs': 'git', 'commit_id': SHA1},
        })
        info = self._info()
        self.assertEqual(info['git_commit'], OTHER)
        self.assertEqual(info['source'], 'build_sha')

    def test_status_failure_keeps_commit_with_unknown_dirty(self):
        package = self._checkout()

        def run(command, **kwargs):
            if 'rev-parse' in command:
                top = command[command.index('-C') + 1]
                payload = (str(top) + '\n' + SHA1 + '\n').encode()
                return subprocess.CompletedProcess(command, 0, payload, b'')
            return subprocess.CompletedProcess(command, 1, b'', b'error')

        self.git_run.side_effect = run
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertEqual(info['git_commit'], SHA1)
        self.assertEqual(info['source'], 'git')
        self.assertIsNone(info['dirty'])

    def test_does_not_scan_all_distributions(self):
        with patch.object(
                build_info_mod.metadata, 'packages_distributions',
                side_effect=AssertionError('must not scan all packages')):
            info = self._info()
        self.assertEqual(info['source'], 'package')
        self.git_run.assert_not_called()

    def test_dirty_status_is_limited_to_sources_and_pyproject(self):
        package = self._checkout()
        self._allow_git(status='')
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertIs(info['dirty'], False)
        status_cmd = self.git_run.call_args_list[1].args[0]
        self.assertEqual(status_cmd[status_cmd.index('--') + 1:], ['watch_dog', 'pyproject.toml'])

    def test_parent_toplevel_is_rejected(self):
        package = self._checkout(git_marker='broken')
        parent = self.root.parent
        self._allow_git(commit=OTHER, toplevel=parent)
        os.environ['WATCH_DOG_BUILD_SHA'] = SHA1
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['git_commit'])
        self.assertEqual(info['version'], watch_dog.__version__)

    def test_missing_pyproject_does_not_run_git(self):
        package = self._checkout(pyproject=False)
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.git_run.assert_not_called()
        self.assertEqual(info['source'], 'package')

    def test_broken_pyproject_does_not_run_git(self):
        package = self._checkout()
        (self.root / 'pyproject.toml').write_text('[[[not toml', encoding='utf-8')
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.git_run.assert_not_called()
        self.assertEqual(info['source'], 'package')

    def test_metadata_garbage_does_not_break_collector(self):
        self.dist.stop()
        broken = patch.object(
            build_info_mod.metadata, 'distribution', side_effect=ValueError('broken metadata'))
        broken.start()
        self.addCleanup(broken.stop)
        info = self._info()
        self.assertEqual(set(info), {'version', 'git_commit', 'source', 'dirty'})
        self.assertEqual(info['version'], watch_dog.__version__)
        self.assertIsNone(info['git_commit'])
        self.assertEqual(info['source'], 'package')

    def test_direct_url_garbage_is_unknown(self):
        dist = _FakeDist(self.installed / '__init__.py', direct_url='{"vcs_info":')
        dist_patch = patch.object(build_info_mod.metadata, 'distribution', return_value=dist)
        dist_patch.start()
        self.addCleanup(dist_patch.stop)
        info = self._info()
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['git_commit'])
        self.assertNotIn('vcs_info', json.dumps(info))

    def test_direct_url_uses_commit_id_not_url_or_branch(self):
        payload = {
            'url': 'https://example.invalid/WatchDog.git',
            'vcs_info': {
                'vcs': 'git',
                'commit_id': SHA1,
                'requested_revision': 'main',
            },
        }
        dist = _FakeDist(self.installed / '__init__.py', direct_url=json.dumps(payload))
        dist_patch = patch.object(build_info_mod.metadata, 'distribution', return_value=dist)
        dist_patch.start()
        self.addCleanup(dist_patch.stop)
        info = self._info()
        self.assertEqual(info['git_commit'], SHA1)
        self.assertEqual(info['source'], 'direct_url')
        blob = json.dumps(info)
        self.assertNotIn('example.invalid', blob)
        self.assertNotIn('main', blob)

    def test_oversized_direct_url_ignored(self):
        dist = _FakeDist(
            self.installed / '__init__.py',
            direct_url='{"vcs_info":{"vcs":"git","commit_id":"%s"},"pad":"%s"}' % (SHA1, 'x' * 70000),
        )
        dist_patch = patch.object(build_info_mod.metadata, 'distribution', return_value=dist)
        dist_patch.start()
        self.addCleanup(dist_patch.stop)
        info = self._info()
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['git_commit'])

    def test_collect_failure_returns_package_identity(self):
        with patch.object(build_info_mod, '_collect', side_effect=RuntimeError('boom')):
            info = self._info()
        self.assertEqual(info['version'], watch_dog.__version__)
        self.assertIsNone(info['git_commit'])
        self.assertEqual(info['source'], 'package')
        self.assertIsNone(info['dirty'])

    def test_unrelated_status_paths_are_not_requested(self):
        package = self._checkout()
        self._allow_git(status=' M watch_dog/cli.py\n')
        with patch.object(build_info_mod, '_package_dir', return_value=package):
            info = self._info()
        self.assertIs(info['dirty'], True)
        status_cmd = self.git_run.call_args_list[1].args[0]
        self.assertEqual(status_cmd[status_cmd.index('--') + 1:], ['watch_dog', 'pyproject.toml'])
