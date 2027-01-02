"""CLI build_info and diagnostics acceptance against a copied package."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from watch_dog import __version__, build_info

CLI_SHA = 'a' * 40
WRITER_SHA = 'b' * 40
OTHER_SHA = 'c' * 40
MISSING_PROBE_ENV = 'WATCHDOG_CLIACCEPT_PROBE'
SUBPROCESS_TIMEOUT = 20
VERSION_KEYS = {'version', 'git_commit', 'source', 'dirty', 'client', 'component_version', 'components'}
DIAG_KEYS = {
    'schema', 'collector', 'state', 'writer', 'updated_at',
    'uptime_seconds', 'cycles', 'skipped_intervals', 'write_errors',
    'duration_ms',
}
WRITER_KEYS = {
    'version', 'git_commit', 'source', 'dirty', 'pid', 'started_at',
    'component_version', 'storage_schema', 'reader_contract',
}
CLIENTS = (
    ('core', 'watch_dog', 'watch-dog.toml', 'journal.sqlite3'),
    ('metrics', 'watch_dog.metrics', 'watch-dog-metrics.toml', 'metrics.sqlite3'),
    ('processes', 'watch_dog.processes', 'watch-dog-processes.toml', 'processes.sqlite3'),
)
WRITER_SCRIPT = '''\
import sys
from watch_dog.diagnostics import Diagnostics

database, collector = sys.argv[1], sys.argv[2]
with Diagnostics(database, collector) as diag:
    diag.cycle(0.015, skipped=1)
'''


def _project_root():
    return Path(__file__).resolve().parents[2]


def _copy_package(dest_parent):
    source = _project_root() / 'watch_dog'
    shutil.copytree(
        source,
        dest_parent / 'watch_dog',
        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'),
    )
    # This fixture is a loose package, even when the suite runs from git archive.
    path = dest_parent / 'watch_dog' / 'build_info.py'
    path.write_text(path.read_text(encoding='utf-8').replace(
        build_info._ARCHIVE_COMMIT, '$Format:%H$'), encoding='utf-8')
    return dest_parent


def _child_env(pythonpath, sha=None):
    env = os.environ.copy()
    env['PYTHONPATH'] = str(pythonpath)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTHONUTF8'] = '1'
    env.pop('WATCH_DOG_BUILD_SHA', None)
    env.pop(MISSING_PROBE_ENV, None)
    if sha is not None:
        env['WATCH_DOG_BUILD_SHA'] = sha
    return env


class CliPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pkg_tmp = tempfile.TemporaryDirectory()
        cls.pkg_root = Path(cls._pkg_tmp.name).resolve()
        _copy_package(cls.pkg_root)
        cls.writer_script = cls.pkg_root / 'publish_writer.py'
        cls.writer_script.write_text(WRITER_SCRIPT, encoding='utf-8')

    @classmethod
    def tearDownClass(cls):
        cls._pkg_tmp.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.outside = self.work / 'cwd-outside'
        self.outside.mkdir()
        self.data = self.work / 'data'
        self.data.mkdir()

    def run_cli(self, module, args, *, sha=CLI_SHA, cwd=None):
        completed = subprocess.run(
            [sys.executable, '-B', '-m', module, *map(str, args)],
            cwd=str(cwd or self.outside),
            env=_child_env(self.pkg_root, sha),
            capture_output=True,
            timeout=SUBPROCESS_TIMEOUT,
            text=True,
            encoding='utf-8',
        )
        self.assertNotIn('Traceback', completed.stderr)
        self.assertNotIn('Traceback', completed.stdout)
        return completed

    def publish_writer(self, database, collector, *, sha=WRITER_SHA):
        completed = subprocess.run(
            [sys.executable, '-B', str(self.writer_script), str(database), collector],
            cwd=str(self.outside),
            env=_child_env(self.pkg_root, sha),
            capture_output=True,
            timeout=SUBPROCESS_TIMEOUT,
            text=True,
            encoding='utf-8',
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn('Traceback', completed.stderr)
        sidecar = Path(str(database) + '.diagnostics.json')
        self.assertTrue(sidecar.is_file(), completed.stderr)
        self.assertFalse(Path(database).exists())
        return sidecar

    def write_core_config(self, *, journal='journal.sqlite3', missing_probe=False):
        path = self.data / 'watch-dog.toml'
        body = (
            'project_id="cliaccept"\n'
            f'journal_path="{journal}"\n'
            'interval_seconds=60\n'
            'gap_seconds=120\n'
            'timeout_seconds=5\n'
            '[[checks]]\n'
            'id="disk"\n'
            'kind="disk"\n'
            'path="."\n'
            'min_free_pct=10\n'
        )
        if missing_probe:
            body += (
                '[[checks]]\n'
                'id="needs-env"\n'
                'kind="command"\n'
                'argv=["cliaccept-unused-probe"]\n'
                f'env=["{MISSING_PROBE_ENV}"]\n'
            )
        path.write_text(body, encoding='utf-8')
        return path

    def write_metrics_config(self, database='metrics.sqlite3'):
        path = self.data / 'watch-dog-metrics.toml'
        path.write_text(f'[storage]\npath="{database}"\n', encoding='utf-8')
        return path

    def write_processes_config(self, database='processes.sqlite3'):
        path = self.data / 'watch-dog-processes.toml'
        path.write_text(
            'project_id="cliaccept"\n'
            'host_id="localhost"\n'
            f'[storage]\npath="{database}"\n'
            '[tracked]\nenabled=false\ninterval_seconds=60\ntimeout_seconds=20\n'
            '[census]\nenabled=false\n'
            '[docker]\nenabled=false\n',
            encoding='utf-8',
        )
        return path

    def assert_no_storage(self, database):
        path = Path(database)
        self.assertFalse(path.exists())
        extras = [
            path.with_name(path.name + suffix)
            for suffix in ('-wal', '-shm', '-journal')
        ]
        for extra in extras:
            self.assertFalse(extra.exists())

    def assert_machine_diagnostics(self, payload, collector, *, state, writer_sha=None):
        self.assertEqual(set(payload), DIAG_KEYS)
        self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
        self.assertEqual(payload['collector'], collector)
        self.assertEqual(payload['state'], state)
        if writer_sha is None:
            self.assertIsNone(payload['duration_ms'])
        else:
            self.assertEqual(set(payload['duration_ms']), {'last', 'mean', 'max', 'p95'})
        encoded = json.dumps(payload)
        self.assertNotIn(str(self.work), encoded)
        self.assertNotIn(str(self.pkg_root), encoded)
        if writer_sha is None:
            self.assertIsNone(payload['writer'])
            self.assertIsNone(payload['cycles'])
            return
        writer = payload['writer']
        self.assertEqual(set(writer), WRITER_KEYS)
        self.assertEqual(writer['git_commit'], writer_sha)
        self.assertEqual(writer['source'], 'build_sha')
        self.assertIsNone(writer['dirty'])
        self.assertEqual(writer['version'], __version__)
        from watch_dog.versions import COMPONENTS
        self.assertEqual(writer['component_version'], COMPONENTS[collector]['version'])
        self.assertEqual(writer['storage_schema'], COMPONENTS[collector]['storage_schema'])
        self.assertEqual(writer['reader_contract'], COMPONENTS[collector]['reader_contract'])
        self.assertIsInstance(writer['pid'], int)
        self.assertGreater(writer['pid'], 0)
        self.assertNotEqual(writer['git_commit'], CLI_SHA)

    def test_copied_package_is_outside_checkout_layout(self):
        self.assertFalse((self.pkg_root / '.git').exists())
        self.assertTrue((self.pkg_root / 'watch_dog' / 'cli.py').is_file())
        self.assertNotEqual(self.pkg_root, _project_root())

    def test_archived_commit_is_part_of_package_and_beats_unrelated_environment(self):
        path = self.pkg_root / 'watch_dog' / 'build_info.py'
        self.addCleanup(path.write_bytes, path.read_bytes())
        path.write_text(path.read_text(encoding='utf-8').replace(
            '$Format:%H$', OTHER_SHA), encoding='utf-8')
        for client, module, _, _ in CLIENTS:
            with self.subTest(client=client):
                out = self.run_cli(module, ['version', '--json'], sha=CLI_SHA)
                self.assertEqual(out.returncode, 0, out.stderr)
                payload = json.loads(out.stdout)
                self.assertEqual(set(payload), VERSION_KEYS)
                components = payload.pop('components')
                self.assertEqual(payload.pop('component_version'), components[client]['version'])
                self.assertEqual(payload, {
                    'version': __version__, 'client': client, 'git_commit': OTHER_SHA,
                    'source': 'archive', 'dirty': None,
                })

    def test_version_json_from_copied_package_and_build_sha(self):
        for client, module, _config, _db in CLIENTS:
            with self.subTest(client=client):
                bare = self.run_cli(module, ['version', '--json'], sha=None)
                self.assertEqual(bare.returncode, 0, bare.stderr)
                packaged = json.loads(bare.stdout)
                self.assertEqual(set(packaged), VERSION_KEYS)
                self.assertEqual(packaged['client'], client)
                self.assertEqual(packaged['version'], __version__)
                self.assertIsNone(packaged['git_commit'])
                self.assertEqual(packaged['source'], 'package')
                self.assertIsNone(packaged['dirty'])

                flagged = self.run_cli(module, ['--version'], sha=CLI_SHA)
                named = self.run_cli(module, ['version'], sha=CLI_SHA)
                self.assertEqual(flagged.returncode, 0, flagged.stderr)
                self.assertEqual(named.returncode, 0, named.stderr)
                self.assertEqual(flagged.stdout.strip(), f"{packaged['version']} {CLI_SHA}")
                self.assertIn(f"WatchDog {packaged['version']}\n", named.stdout)
                self.assertIn('Config Editor', named.stdout)
                self.assertIn(CLI_SHA, named.stdout)

                marked = self.run_cli(module, ['version', '--json'], sha=CLI_SHA)
                self.assertEqual(marked.returncode, 0, marked.stderr)
                payload = json.loads(marked.stdout)
                self.assertEqual(payload['git_commit'], CLI_SHA)
                self.assertEqual(payload['source'], 'build_sha')
                self.assertIsNone(payload['dirty'])
                self.assertEqual(payload['client'], client)

                invalid = self.run_cli(module, ['version', '--json'], sha='not-a-sha')
                self.assertEqual(invalid.returncode, 0, invalid.stderr)
                ignored = json.loads(invalid.stdout)
                self.assertIsNone(ignored['git_commit'])
                self.assertEqual(ignored['source'], 'package')

    def test_cli_and_writer_different_revisions_machine_diagnostics(self):
        writers = {
            'core': self.write_core_config,
            'metrics': self.write_metrics_config,
            'processes': self.write_processes_config,
        }
        databases = {
            'core': self.data / 'journal.sqlite3',
            'metrics': self.data / 'metrics.sqlite3',
            'processes': self.data / 'processes.sqlite3',
        }
        for client, module, _config, _db in CLIENTS:
            with self.subTest(client=client):
                writers[client]()
                database = databases[client]
                self.publish_writer(database, client, sha=WRITER_SHA)
                completed = self.run_cli(
                    module,
                    ['diagnostics', '--database', database, '--json'],
                    sha=CLI_SHA,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                payload = json.loads(completed.stdout)
                self.assert_machine_diagnostics(
                    payload, client, state='stopped', writer_sha=WRITER_SHA)
                self.assertEqual(payload['cycles'], 1)
                self.assertEqual(payload['skipped_intervals'], 1)
                self.assertAlmostEqual(payload['duration_ms']['last'], 15.0)
                version = json.loads(
                    self.run_cli(module, ['version', '--json'], sha=CLI_SHA).stdout)
                self.assertEqual(version['git_commit'], CLI_SHA)
                self.assertNotEqual(version['git_commit'], payload['writer']['git_commit'])
                self.assert_no_storage(database)

    def test_status_json_diagnostics_keeps_snapshot_and_writer(self):
        config = self.write_core_config()
        database = self.data / 'journal.sqlite3'
        self.publish_writer(database, 'core', sha=WRITER_SHA)
        plain = self.run_cli(
            'watch_dog', ['status', '--config', config, '--json'], sha=CLI_SHA)
        self.assertEqual(plain.returncode, 3, plain.stderr)
        snapshot = json.loads(plain.stdout)
        self.assertEqual(snapshot['kind'], 'watch_dog.snapshot')
        self.assertEqual(snapshot['version'], 1)
        self.assertEqual(snapshot['project_id'], 'cliaccept')
        self.assertEqual(snapshot['journal_state'], 'missing')
        self.assertNotIn('diagnostics', snapshot)

        combined = self.run_cli(
            'watch_dog',
            ['status', '--config', config, '--json', '--diagnostics'],
            sha=CLI_SHA,
        )
        self.assertEqual(combined.returncode, 3, combined.stderr)
        payload = json.loads(combined.stdout)
        self.assertEqual(payload['kind'], 'watch_dog.snapshot')
        self.assertEqual(payload['journal_state'], 'missing')
        self.assertIn('checks', payload)
        self.assert_machine_diagnostics(
            payload['diagnostics'], 'core', state='stopped', writer_sha=WRITER_SHA)
        self.assert_no_storage(database)
        sidecar = Path(str(database) + '.diagnostics.json')
        self.assertTrue(sidecar.is_file())

    def test_cli_cwd_outside_root_uses_absolute_config(self):
        config = self.write_core_config()
        database = self.data / 'journal.sqlite3'
        self.assertNotEqual(self.outside, _project_root())
        self.assertFalse((self.outside / 'watch-dog.toml').exists())
        completed = self.run_cli(
            'watch_dog',
            ['diagnostics', '--config', config, '--json'],
            sha=CLI_SHA,
            cwd=self.outside,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assert_machine_diagnostics(payload, 'core', state='missing')
        status = self.run_cli(
            'watch_dog',
            ['status', '--config', config, '--json', '--diagnostics'],
            sha=OTHER_SHA,
            cwd=self.outside,
        )
        self.assertEqual(status.returncode, 3, status.stderr)
        body = json.loads(status.stdout)
        self.assertEqual(body['diagnostics']['state'], 'missing')
        self.assert_no_storage(database)
        self.assertFalse((self.outside / 'journal.sqlite3').exists())

    def test_missing_database_is_not_created_by_readonly_cli(self):
        missing = self.data / 'absent.sqlite3'
        sidecar = Path(str(missing) + '.diagnostics.json')
        for client, module, _config, _db in CLIENTS:
            with self.subTest(client=client):
                completed = self.run_cli(
                    module,
                    ['diagnostics', '--database', missing, '--json'],
                    sha=CLI_SHA,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                payload = json.loads(completed.stdout)
                self.assert_machine_diagnostics(payload, client, state='missing')
                self.assert_no_storage(missing)
                self.assertFalse(sidecar.exists())
        config = self.write_core_config(journal='absent.sqlite3')
        status = self.run_cli(
            'watch_dog',
            ['status', '--config', config, '--json', '--diagnostics'],
            sha=CLI_SHA,
        )
        self.assertEqual(status.returncode, 3, status.stderr)
        body = json.loads(status.stdout)
        self.assertEqual(body['journal_state'], 'missing')
        self.assertEqual(body['diagnostics']['state'], 'missing')
        self.assert_no_storage(missing)
        self.assertFalse(sidecar.exists())

    def test_missing_probe_variable_does_not_block_readonly_commands(self):
        config = self.write_core_config(missing_probe=True)
        database = self.data / 'journal.sqlite3'
        blocked = self.run_cli(
            'watch_dog', ['config-check', '--config', config], sha=CLI_SHA)
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        self.assertIn('missing environment variable', blocked.stderr)
        diagnostics = self.run_cli(
            'watch_dog',
            ['diagnostics', '--config', config, '--json'],
            sha=CLI_SHA,
        )
        self.assertEqual(diagnostics.returncode, 0, diagnostics.stderr)
        self.assert_machine_diagnostics(
            json.loads(diagnostics.stdout), 'core', state='missing')
        status = self.run_cli(
            'watch_dog',
            ['status', '--config', config, '--json', '--diagnostics'],
            sha=CLI_SHA,
        )
        self.assertEqual(status.returncode, 3, status.stderr)
        payload = json.loads(status.stdout)
        self.assertEqual(payload['journal_state'], 'missing')
        self.assertEqual(payload['diagnostics']['collector'], 'core')
        self.assert_no_storage(database)

    def test_broken_snapshot_is_invalid_without_stand_in_counters(self):
        database = self.data / 'journal.sqlite3'
        sidecar = Path(str(database) + '.diagnostics.json')
        sidecar.write_text('{', encoding='utf-8')
        completed = self.run_cli(
            'watch_dog',
            ['diagnostics', '--database', database, '--json'],
            sha=CLI_SHA,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assert_machine_diagnostics(payload, 'core', state='invalid')
        self.assertIsNone(payload['updated_at'])
        self.assertIsNone(payload['duration_ms'])
        config = self.write_core_config()
        status = self.run_cli(
            'watch_dog',
            ['status', '--config', config, '--json', '--diagnostics'],
            sha=CLI_SHA,
        )
        self.assertEqual(status.returncode, 3, status.stderr)
        nested = json.loads(status.stdout)['diagnostics']
        self.assert_machine_diagnostics(nested, 'core', state='invalid')
        self.assertEqual(sidecar.read_text(encoding='utf-8'), '{')
        self.assert_no_storage(database)

    def test_collectors_are_not_mixed_across_modules(self):
        metrics_db = self.data / 'metrics.sqlite3'
        processes_db = self.data / 'processes.sqlite3'
        core_db = self.data / 'journal.sqlite3'
        self.publish_writer(metrics_db, 'metrics', sha=WRITER_SHA)
        self.publish_writer(processes_db, 'processes', sha=OTHER_SHA)
        self.publish_writer(core_db, 'core', sha=WRITER_SHA)

        metrics = json.loads(self.run_cli(
            'watch_dog.metrics',
            ['diagnostics', '--database', metrics_db, '--json'],
            sha=CLI_SHA,
        ).stdout)
        self.assert_machine_diagnostics(
            metrics, 'metrics', state='stopped', writer_sha=WRITER_SHA)

        processes = json.loads(self.run_cli(
            'watch_dog.processes',
            ['diagnostics', '--database', processes_db, '--json'],
            sha=CLI_SHA,
        ).stdout)
        self.assert_machine_diagnostics(
            processes, 'processes', state='stopped', writer_sha=OTHER_SHA)

        core_on_metrics = json.loads(self.run_cli(
            'watch_dog',
            ['diagnostics', '--database', metrics_db, '--json'],
            sha=CLI_SHA,
        ).stdout)
        self.assertEqual(core_on_metrics['collector'], 'core')
        self.assertEqual(core_on_metrics['state'], 'invalid')
        self.assertIsNone(core_on_metrics['writer'])
        self.assertIsNone(core_on_metrics['cycles'])

        metrics_on_core = json.loads(self.run_cli(
            'watch_dog.metrics',
            ['diagnostics', '--database', core_db, '--json'],
            sha=CLI_SHA,
        ).stdout)
        self.assertEqual(metrics_on_core['collector'], 'metrics')
        self.assertEqual(metrics_on_core['state'], 'invalid')
        self.assertIsNone(metrics_on_core['writer'])

        processes_on_metrics = json.loads(self.run_cli(
            'watch_dog.processes',
            ['diagnostics', '--database', metrics_db, '--json'],
            sha=CLI_SHA,
        ).stdout)
        self.assertEqual(processes_on_metrics['collector'], 'processes')
        self.assertEqual(processes_on_metrics['state'], 'invalid')

        self.write_metrics_config()
        default_metrics = json.loads(self.run_cli(
            'watch_dog.metrics',
            ['diagnostics', '--config', self.data / 'watch-dog-metrics.toml', '--json'],
            sha=CLI_SHA,
        ).stdout)
        self.assertEqual(default_metrics['collector'], 'metrics')
        self.assertEqual(default_metrics['writer']['git_commit'], WRITER_SHA)
        self.assert_no_storage(metrics_db)
        self.assert_no_storage(processes_db)
        self.assert_no_storage(core_db)
