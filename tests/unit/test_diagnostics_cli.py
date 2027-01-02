"""CLI version and read-only diagnostics for Core, Metrics, and Processes."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
import json
import os
import sys
import tempfile
import threading
import unittest

import watch_dog
from watch_dog.cli import main as core_main
from watch_dog.diagnostics import Diagnostics, read_diagnostics
from watch_dog.metrics.__main__ import main as metrics_main
from watch_dog.processes.__main__ import main as processes_main
from watch_dog.versions import COMPONENTS


CLI_SHA = 'a' * 40
WRITER_SHA = 'b' * 40
SECRET = 'LEAKMARK-clitests-secret'
PASSWORD_ENV = 'WATCHDOG_CLITESTS_PASSWORD'
CLIENTS = (
    ('core', core_main, 'watch-dog.toml', 'journal.sqlite3'),
    ('metrics', metrics_main, 'watch-dog-metrics.toml', 'metrics.sqlite3'),
    ('processes', processes_main, 'watch-dog-processes.toml', 'processes.sqlite3'),
)
CLI_BUILD = {
    'version': '0.1.0-cli',
    'git_commit': CLI_SHA,
    'source': 'git',
    'dirty': False,
}
SNAPSHOT_KEYS = {
    'schema', 'collector', 'state', 'writer', 'updated_at', 'uptime_seconds',
    'cycles', 'skipped_intervals', 'write_errors', 'duration_ms',
}
VERSION_KEYS = {'version', 'git_commit', 'source', 'dirty', 'client', 'component_version', 'components'}
READ_LOOPS = 12
READ_THREADS = 4


def utc_stamp(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def write_snapshot(database, collector, *, updated_at=None, status='running', writer=None, duration=None):
    moment = datetime.now(timezone.utc) if updated_at is None else updated_at
    stamp = utc_stamp(moment)
    payload = {
        'schema': 'watch_dog.diagnostics.v1',
        'collector': collector,
        'status': status,
        'writer': writer if writer is not None else {
            'version': '0.0.8-writer',
            'git_commit': WRITER_SHA,
            'source': 'package',
            'dirty': True,
            'pid': 4242,
            'started_at': stamp,
        },
        'updated_at': stamp,
        'uptime_seconds': 12.3456,
        'cycles': 3,
        'skipped_intervals': 1,
        'write_errors': 0,
        'duration_ms': duration if duration is not None else {
            'last': 8.765, 'mean': 7.891, 'max': 9.123, 'p95': 9.001,
        },
    }
    Path(str(database) + '.diagnostics.json').write_text(
        json.dumps(payload), encoding='utf-8')
    return payload


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.now = datetime.now(timezone.utc)
        self.cwd = Path.cwd()
        self.addCleanup(lambda: os.chdir(self.cwd))

    def patch_cli_build(self, info=None):
        patcher = patch(
            'watch_dog.diagnostic_cli.build_info',
            return_value=dict(CLI_BUILD if info is None else info),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def invoke(self, main, *args):
        out, err = StringIO(), StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = main([*map(str, args)])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        self.assertNotIn('Traceback', err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def write_core(self, name='watch-dog.toml', journal='journal.sqlite3', extra=''):
        path = self.root / name
        path.write_text(
            'project_id="example-site"\n'
            f'journal_path="{journal}"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n'
            f'# {SECRET}\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\nmin_free_pct=10\n'
            + extra,
            encoding='utf-8')
        return path

    def write_metrics(self, name='watch-dog-metrics.toml', database='metrics.sqlite3'):
        path = self.root / name
        path.write_text(
            f'# {SECRET}\n[storage]\npath="{database}"\n',
            encoding='utf-8')
        return path

    def write_processes(self, name='watch-dog-processes.toml', database='processes.sqlite3'):
        path = self.root / name
        path.write_text(
            f'# {SECRET}\nproject_id="example"\nhost_id="localhost"\n'
            f'[storage]\npath="{database}"\n'
            '[tracked]\nenabled=true\ninterval_seconds=60\ntimeout_seconds=20\n'
            '[census]\nenabled=false\n[docker]\nenabled=false\n',
            encoding='utf-8')
        return path

    def writers(self):
        return {
            'core': self.write_core,
            'metrics': self.write_metrics,
            'processes': self.write_processes,
        }

    def expected_db(self, client):
        names = {
            'core': 'journal.sqlite3',
            'metrics': 'metrics.sqlite3',
            'processes': 'processes.sqlite3',
        }
        return (self.root / names[client]).resolve()

    def assert_clean_text(self, *texts):
        for text in texts:
            self.assertNotIn(SECRET, text)
            self.assertNotIn(str(self.root), text)
            self.assertNotIn('://', text)
            self.assertNotIn(PASSWORD_ENV, text)

    def assert_no_storage(self):
        self.assertFalse((self.root / 'journal.sqlite3').exists())
        self.assertFalse((self.root / 'metrics.sqlite3').exists())
        self.assertFalse((self.root / 'processes.sqlite3').exists())

    def test_version_needs_no_config_and_shows_cli_build(self):
        self.patch_cli_build()
        with chdir(self.root):
            for client, main, _config, _db in CLIENTS:
                with self.subTest(client=client):
                    code, text, err = self.invoke(main, 'version')
                    self.assertEqual(code, 0, err)
                    self.assertIn('WatchDog 0.1.0-cli\n', text)
                    self.assertIn(CLI_SHA, text)
                    self.assertIn(f'Client: {client}\n', text)
                    self.assertNotIn('0.0.8-writer', text)
                    flag_code, flag_text, flag_err = self.invoke(main, '--version')
                    self.assertEqual(flag_code, 0, flag_err)
                    self.assertEqual(flag_text, f'0.1.0-cli {CLI_SHA}\n')
                    json_code, json_text, json_err = self.invoke(main, 'version', '--json')
                    self.assertEqual(json_code, 0, json_err)
                    payload = json.loads(json_text)
                    self.assertEqual(set(payload), VERSION_KEYS)
                    self.assertEqual(payload['client'], client)
                    components = payload['components']
                    self.assertEqual(set(components), {'core', 'metrics', 'processes', 'visual', 'config_editor'})
                    self.assertEqual(payload['component_version'], components[client]['version'])
                    for key, name in (('core', 'Core'), ('metrics', 'Metrics'), ('processes', 'Processes'),
                                      ('visual', 'Visual'), ('config_editor', 'Config Editor')):
                        self.assertIn(f"{name} {components[key]['version']}", ' '.join(text.split()))
                    for key, value in CLI_BUILD.items():
                        self.assertEqual(payload[key], value)
                    self.assertNotIn('writer', payload)
                    self.assertNotIn('schema', payload)
                    self.assertEqual(err, '')
                    self.assert_clean_text(text, flag_text, json_text)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_running_cli_version_uses_package_version(self):
        expected = watch_dog.__version__
        with chdir(self.root):
            for client, main, _config, _db in CLIENTS:
                with self.subTest(client=client):
                    code, text, err = self.invoke(main, '--version')
                    self.assertEqual(code, 0, err)
                    self.assertTrue(text.startswith(expected), text)
                    self.assertEqual(text.count('\n'), 1)
                    payload = json.loads(self.invoke(main, 'version', '--json')[1])
                    self.assertEqual(payload['version'], expected)
                    self.assertEqual(payload['client'], client)
                    self.assert_clean_text(text)

    def test_version_without_commit_is_one_line_version(self):
        self.patch_cli_build({
            'version': '0.1.0-cli',
            'git_commit': None,
            'source': 'package',
            'dirty': None,
        })
        code, text, err = self.invoke(core_main, '--version')
        self.assertEqual(code, 0, err)
        self.assertEqual(text, '0.1.0-cli\n')
        code, text, err = self.invoke(core_main, 'version')
        self.assertEqual(code, 0, err)
        self.assertIn('Build: unknown (package)', text)

    def test_components_and_reader_contracts_are_explicit_even_in_a_dirty_checkout(self):
        self.patch_cli_build({**CLI_BUILD, 'dirty': True})
        code, text, err = self.invoke(metrics_main, 'version')
        self.assertEqual(code, 0, err)
        self.assertIn('(dirty)', text)
        self.assertIn('Storage', text)
        self.assertIn('Reader', text)
        payload = json.loads(self.invoke(metrics_main, 'version', '--json')[1])
        self.assertIs(payload['dirty'], True)
        for component, schema in (('core', '5'), ('metrics', '1'), ('processes', '1')):
            row = payload['components'][component]
            self.assertEqual(row['storage_schema'], schema)
            self.assertEqual(row['reader_contract'], 'v1')
            self.assertNotEqual(row['version'], CLI_BUILD['version'])
        for component in ('visual', 'config_editor'):
            self.assertEqual(set(payload['components'][component]), {'version'})

    def test_writer_component_info_is_read_from_its_own_snapshot(self):
        self.patch_cli_build()
        for client, main, _, _ in CLIENTS:
            with self.subTest(client=client):
                db = self.expected_db(client)
                writer = write_snapshot(db, client)['writer']
                writer.update(component_version='7.4.3', storage_schema='77', reader_contract='v8')
                write_snapshot(db, client, writer=writer)
                code, text, err = self.invoke(main, 'diagnostics', '--database', db)
                self.assertEqual(code, 0, err)
                self.assertIn('writer component: 7.4.3', text)
                self.assertIn('storage schema: 77', text)
                self.assertIn('reader contract: v8', text)
                self.assertNotIn('CLI component: 7.4.3', text)
                data = json.loads(self.invoke(main, 'diagnostics', '--database', db, '--json')[1])
                self.assertEqual(data['writer'], writer)
        self.assert_no_storage()

    def test_writer_keeps_its_own_component_version_across_a_partial_update(self):
        self.patch_cli_build()
        for index, (client, main, _, _) in enumerate(CLIENTS, 1):
            with self.subTest(client=client):
                db = self.expected_db(client)
                version = f'3.{index}.0'
                with patch.dict(COMPONENTS[client], version=version):
                    with Diagnostics(db, client) as diag:
                        COMPONENTS[client]['version'] = '4.0.0'
                        diag.cycle(0.01)
                        live = self.invoke(main, 'diagnostics', '--database', db, '--json')
                        current = self.invoke(main, 'version', '--json')
                        self.assertEqual(json.loads(current[1])['component_version'], '4.0.0')
                        self.assertEqual(json.loads(live[1])['writer']['component_version'], version)
                stopped = read_diagnostics(db, client)
                self.assertEqual(stopped['state'], 'stopped')
                self.assertEqual(stopped['writer']['component_version'], version)
        self.assert_no_storage()

    def test_invalid_writer_component_fields_do_not_leak_into_diagnostics(self):
        db = self.expected_db('core')
        for key, value in (('component_version', '1.2.3\n' + SECRET), ('component_version', []),
                           ('component_version', SECRET),
                           ('storage_schema', '../' + SECRET), ('reader_contract', False)):
            with self.subTest(key=key):
                writer = write_snapshot(db, 'core')['writer']
                write_snapshot(db, 'core', writer={**writer, key: value})
                code, text, err = self.invoke(core_main, 'diagnostics', '--database', db, '--json')
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(text)['state'], 'invalid')
                self.assert_clean_text(text, err)

    def test_version_flag_cannot_start_a_following_command(self):
        self.patch_cli_build()
        for client, main, config_name, _db in CLIENTS:
            with self.subTest(client=client):
                code, text, err = self.invoke(
                    main, '--version', 'run', '--config', self.root / config_name)
                self.assertEqual(code, 0, err)
                self.assertEqual(text, f'0.1.0-cli {CLI_SHA}\n')
                self.assertEqual(err, '')
        self.assert_no_storage()

    def test_diagnostics_database_needs_no_config_and_creates_no_file(self):
        missing = self.root / 'absent.sqlite3'
        with chdir(self.root):
            for client, main, _config, _db in CLIENTS:
                with self.subTest(client=client):
                    code, text, err = self.invoke(
                        main, 'diagnostics', '--database', missing, '--json')
                    self.assertEqual(code, 0, err)
                    payload = json.loads(text)
                    self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
                    self.assertEqual(payload['collector'], client)
                    self.assertEqual(payload['state'], 'missing')
                    self.assertIsNone(payload['writer'])
                    self.assertFalse(missing.exists())
                    self.assertFalse(Path(str(missing) + '.diagnostics.json').exists())
                    self.assert_clean_text(text, err)

    def test_diagnostics_default_explicit_and_pointer_configs_resolve_storage(self):
        writers = self.writers()
        with chdir(self.root):
            for client, main, config_name, _db in CLIENTS:
                with self.subTest(client=client):
                    writers[client]()
                    expected = self.expected_db(client)
                    write_snapshot(expected, client, updated_at=self.now)
                    code, text, err = self.invoke(main, 'diagnostics', '--json')
                    self.assertEqual(code, 0, err)
                    payload = json.loads(text)
                    self.assertEqual(payload['collector'], client)
                    self.assertEqual(payload['state'], 'fresh')
                    self.assertFalse(expected.exists())
                    explicit = self.root / f'custom-{config_name}'
                    writers[client](explicit.name, f'custom-{expected.name}')
                    custom_db = (self.root / f'custom-{expected.name}').resolve()
                    write_snapshot(custom_db, client, updated_at=self.now)
                    code, text, err = self.invoke(
                        main, 'diagnostics', '--config', explicit, '--json')
                    self.assertEqual(code, 0, err)
                    self.assertEqual(json.loads(text)['collector'], client)
                    self.assertFalse(custom_db.exists())
                    self.assert_clean_text(text, err)
        target = self.write_core('pointed.toml', 'pointed.sqlite3')
        (self.root / '.watch-dog-config').write_text('pointed.toml\n', encoding='utf-8')
        write_snapshot(self.root / 'pointed.sqlite3', 'core', updated_at=self.now)
        with chdir(self.root):
            code, text, err = self.invoke(core_main, 'diagnostics', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(text)['collector'], 'core')
        self.assertEqual(json.loads(text)['state'], 'fresh')
        self.assertFalse((self.root / 'pointed.sqlite3').exists())
        self.assertTrue(target.is_file())

    def test_json_and_human_diagnostics_show_writer_snapshot(self):
        self.patch_cli_build()
        database = self.root / 'live.sqlite3'
        write_snapshot(database, 'core', updated_at=self.now)
        code, text, err = self.invoke(
            core_main, 'diagnostics', '--database', database, '--json')
        self.assertEqual(code, 0, err)
        payload = json.loads(text)
        self.assertEqual(set(payload), SNAPSHOT_KEYS)
        self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
        self.assertEqual(payload['collector'], 'core')
        self.assertEqual(payload['state'], 'fresh')
        self.assertEqual(set(payload['duration_ms']), {'last', 'mean', 'max', 'p95'})
        self.assertEqual(payload['duration_ms']['p95'], 9.001)
        self.assertEqual(payload['writer']['version'], '0.0.8-writer')
        for field in ('component_version', 'storage_schema', 'reader_contract'):
            self.assertIsNone(payload['writer'][field])
        self.assertNotIn('client', payload)
        self.assertNotIn('CLI', text)
        self.assert_clean_text(text, err)
        self.assertFalse(database.exists())
        for client, main, _config, _db in CLIENTS:
            with self.subTest(client=client):
                write_snapshot(database, client, updated_at=self.now)
                code, text, err = self.invoke(main, 'diagnostics', '--database', database)
                self.assertEqual(code, 0, err)
                self.assertIn(f'CLI: 0.1.0-cli {CLI_SHA}', text)
                self.assertIn(f'collector {client}: fresh', text)
                self.assertIn(f'writer: 0.0.8-writer {WRITER_SHA}', text)
                self.assertIn('writer component: unknown', text)
                self.assertIn('pid: 4242', text)
                self.assertIn('uptime: 12.3 s', text)
                self.assertIn(
                    'duration: last 8.8 ms, mean 7.9 ms, max 9.1 ms, p95 9.0 ms',
                    text)
                self.assertNotIn('12.3456', text)
                self.assertNotIn('8.765', text)
                self.assert_clean_text(text, err)

    def test_missing_stale_and_fresh_snapshots_are_distinct(self):
        self.patch_cli_build()
        missing = self.root / 'ghost.sqlite3'
        missing_out = self.invoke(processes_main, 'diagnostics', '--database', missing)
        self.assertEqual(missing_out[0], 0, missing_out[2])
        self.assertIn(f'CLI: 0.1.0-cli {CLI_SHA}', missing_out[1])
        self.assertIn('collector processes: missing', missing_out[1])
        self.assertIn('writer: none', missing_out[1])
        self.assertNotIn('0.0.8-writer', missing_out[1])
        self.assertNotIn('collector processes: stale', missing_out[1])
        stale_db = self.root / 'stale.sqlite3'
        write_snapshot(
            stale_db, 'processes', updated_at=self.now - timedelta(seconds=181))
        stale_out = self.invoke(processes_main, 'diagnostics', '--database', stale_db)
        self.assertEqual(stale_out[0], 0, stale_out[2])
        self.assertIn('collector processes: stale', stale_out[1])
        self.assertIn(f'writer: 0.0.8-writer {WRITER_SHA}', stale_out[1])
        self.assertNotIn('collector processes: missing', stale_out[1])
        self.assertNotEqual(missing_out[1], stale_out[1])
        fresh_db = self.root / 'fresh.sqlite3'
        write_snapshot(fresh_db, 'processes', updated_at=self.now)
        fresh_out = self.invoke(processes_main, 'diagnostics', '--database', fresh_db)
        self.assertEqual(fresh_out[0], 0, fresh_out[2])
        self.assertIn('collector processes: fresh', fresh_out[1])
        self.assertNotIn('collector processes: stale', fresh_out[1])
        self.assertFalse(missing.exists())

    def test_config_errors_are_clear_and_do_not_create_storage(self):
        missing_db = self.root / 'nope.sqlite3'
        with chdir(self.root):
            for client, main, config_name, _db in CLIENTS:
                with self.subTest(client=client):
                    code, text, err = self.invoke(main, 'diagnostics')
                    self.assertEqual(code, 2)
                    self.assertEqual(text, '')
                    self.assertIn('configuration', err.lower())
                    both = self.invoke(
                        main, 'diagnostics', '--config', self.root / config_name,
                        '--database', missing_db)
                    self.assertEqual(both[0], 2)
                    self.assertFalse(missing_db.exists())
                    bad = self.root / config_name
                    bad.write_text(f'not = [valid {SECRET}\n', encoding='utf-8')
                    code, text, err = self.invoke(main, 'diagnostics', '--config', bad)
                    self.assertEqual(code, 2)
                    self.assertEqual(text, '')
                    self.assertIn('configuration/input error', err)
                    self.assert_clean_text(text, err)
        self.assert_no_storage()

    def test_status_json_diagnostics_are_optional_and_formats_stay_stable(self):
        self.patch_cli_build()
        config = self.write_core()
        write_snapshot(self.root / 'journal.sqlite3', 'core', updated_at=self.now)
        plain = self.invoke(core_main, 'status', '--config', config, '--json')
        self.assertEqual(plain[0], 3, plain[2])
        snapshot = json.loads(plain[1])
        self.assertEqual(snapshot['kind'], 'watch_dog.snapshot')
        self.assertEqual(snapshot['version'], 1)
        self.assertNotIn('diagnostics', snapshot)
        compact = self.invoke(core_main, 'status', '--config', config, '--compact')
        self.assertEqual(compact[0], 3, compact[2])
        compact_payload = json.loads(compact[1])
        self.assertEqual(compact_payload['kind'], 'watch_dog.compact')
        self.assertNotIn('diagnostics', compact_payload)
        with_diag = self.invoke(
            core_main, 'status', '--config', config, '--json', '--diagnostics')
        self.assertEqual(with_diag[0], 3, with_diag[2])
        payload = json.loads(with_diag[1])
        self.assertEqual(payload['kind'], 'watch_dog.snapshot')
        self.assertEqual(payload['journal_state'], 'missing')
        self.assertEqual(payload['diagnostics']['schema'], 'watch_dog.diagnostics.v1')
        self.assertEqual(payload['diagnostics']['collector'], 'core')
        self.assertEqual(payload['diagnostics']['duration_ms']['p95'], 9.001)
        self.assertFalse((self.root / 'journal.sqlite3').exists())
        human = self.invoke(core_main, 'status', '--config', config)
        self.assertEqual(human[0], 3, human[2])
        self.assertIn('journal=missing', human[1])
        self.assertNotIn('writer:', human[1])
        human_diag = self.invoke(core_main, 'status', '--config', config, '--diagnostics')
        self.assertEqual(human_diag[0], 3, human_diag[2])
        self.assertIn('journal=missing', human_diag[1])
        self.assertIn('CLI:', human_diag[1])
        self.assertIn('writer:', human_diag[1])
        conflict = self.invoke(
            core_main, 'status', '--config', config, '--compact', '--diagnostics')
        self.assertEqual(conflict[0], 2)
        self.assertIn('--compact and --diagnostics cannot be combined', conflict[2])
        self.assert_clean_text(
            plain[1], compact[1], with_diag[1], human[1], human_diag[1])

    def test_diagnostics_reads_config_without_runtime_password(self):
        previous = os.environ.pop(PASSWORD_ENV, None)
        if previous is None:
            self.addCleanup(lambda: os.environ.pop(PASSWORD_ENV, None))
        else:
            self.addCleanup(os.environ.__setitem__, PASSWORD_ENV, previous)
        config = self.write_core(
            extra=(
                '[[checks]]\nid="db"\nkind="mysql"\nhost="127.0.0.1"\n'
                f'user="u"\ndatabase="d"\npassword_env="{PASSWORD_ENV}"\n'
            ))
        write_snapshot(self.root / 'journal.sqlite3', 'core', updated_at=self.now)
        diag = self.invoke(core_main, 'diagnostics', '--config', config, '--json')
        self.assertEqual(diag[0], 0, diag[2])
        self.assertEqual(json.loads(diag[1])['state'], 'fresh')
        status = self.invoke(core_main, 'status', '--config', config, '--json')
        self.assertEqual(status[0], 3, status[2])
        runtime = self.invoke(core_main, 'config-check', '--config', config)
        self.assertEqual(runtime[0], 2)
        self.assertIn('password_env', runtime[2])
        self.assert_clean_text(diag[1], status[1], runtime[2])
        self.assertFalse((self.root / 'journal.sqlite3').exists())

    def test_version_and_diagnostics_do_not_write_or_start_collectors(self):
        self.write_metrics()
        self.write_processes()
        self.write_core()
        missing = self.root / 'absent.sqlite3'
        before = {path.name for path in self.root.iterdir()}
        with chdir(self.root):
            for _client, main, _config, _db in CLIENTS:
                self.assertEqual(self.invoke(main, '--version')[0], 0)
                self.assertEqual(self.invoke(main, 'version', '--json')[0], 0)
                diag = self.invoke(main, 'diagnostics', '--database', missing, '--json')
                self.assertEqual(diag[0], 0, diag[2])
                self.assertEqual(json.loads(diag[1])['state'], 'missing')
            for _client, main, _config, _db in CLIENTS:
                default = self.invoke(main, 'diagnostics', '--json')
                self.assertEqual(default[0], 0, default[2])
                self.assertEqual(json.loads(default[1])['state'], 'missing')
        after = {path.name for path in self.root.iterdir()}
        self.assertEqual(after, before)
        self.assertFalse(missing.exists())
        self.assert_no_storage()

    def test_old_status_json_catalog_and_help_stay_compatible(self):
        config = self.write_core()
        status = self.invoke(core_main, 'status', '--config', config, '--json')
        self.assertEqual(status[0], 3, status[2])
        payload = json.loads(status[1])
        self.assertEqual(payload['kind'], 'watch_dog.snapshot')
        self.assertEqual(payload['version'], 1)
        self.assertNotIn('diagnostics', payload)
        catalog = self.invoke(core_main, 'config-catalog')
        self.assertEqual(catalog[0], 0, catalog[2])
        self.assertIsInstance(json.loads(catalog[1]), dict)
        help_out = self.invoke(core_main, '--help')
        self.assertEqual(help_out[0], 0, help_out[2])
        self.assertIn('status', help_out[1])
        self.assertIn('--version', help_out[1])
        for _client, main, _config, _db in CLIENTS[1:]:
            collector_help = self.invoke(main, '--help')
            self.assertEqual(collector_help[0], 0, collector_help[2])
            self.assertIn('--version', collector_help[1])
            self.assertIn('diagnostics', collector_help[1])

    def test_unsafe_build_and_writer_fields_are_not_printed(self):
        dirty = {
            'version': '0.1.0\nsecret',
            'git_commit': 'https://example.invalid/repo.git',
            'source': str(self.root / 'checkout'),
            'dirty': False,
        }
        self.patch_cli_build(dirty)
        version = self.invoke(core_main, '--version')
        json_version = self.invoke(core_main, 'version', '--json')
        database = self.root / 'live.sqlite3'
        write_snapshot(
            database, 'core', updated_at=self.now,
            writer={
                'version': '9.9.9\nleak',
                'git_commit': WRITER_SHA,
                'source': 'package',
                'dirty': False,
                'pid': 7,
                'started_at': utc_stamp(self.now),
            },
        )
        human = self.invoke(core_main, 'diagnostics', '--database', database)
        self.assertEqual(version[0], 0, version[2])
        self.assertEqual(version[1], 'unknown\n')
        payload = json.loads(json_version[1])
        self.assertEqual(payload['version'], 'unknown')
        self.assertIsNone(payload['git_commit'])
        self.assertIsNone(payload['source'])
        blob = version[1] + json_version[1] + human[1]
        self.assertNotIn('example.invalid', blob)
        self.assertNotIn(str(self.root), blob)
        self.assertNotIn('secret', blob)
        self.assertNotIn('leak', blob)
        self.assertIn('collector core: invalid', human[1])
        self.assertIn('writer: none', human[1])

    def test_stopped_error_clock_and_invalid_states_are_visible(self):
        stopped_db = self.root / 'stopped.sqlite3'
        write_snapshot(stopped_db, 'core', updated_at=self.now, status='stopped')
        stopped = self.invoke(core_main, 'diagnostics', '--database', stopped_db, '--json')
        self.assertEqual(stopped[0], 0, stopped[2])
        self.assertEqual(json.loads(stopped[1])['state'], 'stopped')
        error_db = self.root / 'error.sqlite3'
        write_snapshot(error_db, 'metrics', updated_at=self.now, status='error')
        error = self.invoke(metrics_main, 'diagnostics', '--database', error_db, '--json')
        self.assertEqual(error[0], 0, error[2])
        self.assertEqual(json.loads(error[1])['state'], 'error')
        clock_db = self.root / 'clock.sqlite3'
        write_snapshot(
            clock_db, 'processes', updated_at=self.now + timedelta(hours=1))
        clock = self.invoke(
            processes_main, 'diagnostics', '--database', clock_db, '--json')
        self.assertEqual(clock[0], 0, clock[2])
        self.assertEqual(json.loads(clock[1])['state'], 'clock_invalid')
        broken = self.root / 'broken.sqlite3'
        Path(str(broken) + '.diagnostics.json').write_text('{', encoding='utf-8')
        invalid = self.invoke(core_main, 'diagnostics', '--database', broken)
        self.assertEqual(invalid[0], 0, invalid[2])
        self.assertIn('collector core: invalid', invalid[1])
        self.assertIn('writer: none', invalid[1])
        self.assertFalse(broken.exists())

    def test_os_failures_on_snapshot_path_are_reported_as_invalid(self):
        directory_db = self.root / 'dir.sqlite3'
        Path(str(directory_db) + '.diagnostics.json').mkdir()
        directory = self.invoke(
            core_main, 'diagnostics', '--database', directory_db, '--json')
        self.assertEqual(directory[0], 0, directory[2])
        self.assertEqual(json.loads(directory[1])['state'], 'invalid')
        empty_db = self.root / 'empty.sqlite3'
        Path(str(empty_db) + '.diagnostics.json').write_bytes(b'')
        empty = self.invoke(
            metrics_main, 'diagnostics', '--database', empty_db, '--json')
        self.assertEqual(empty[0], 0, empty[2])
        self.assertEqual(json.loads(empty[1])['state'], 'invalid')
        huge_db = self.root / 'huge.sqlite3'
        Path(str(huge_db) + '.diagnostics.json').write_bytes(b'x' * 9000)
        huge = self.invoke(
            processes_main, 'diagnostics', '--database', huge_db, '--json')
        self.assertEqual(huge[0], 0, huge[2])
        self.assertEqual(json.loads(huge[1])['state'], 'invalid')
        self.assertFalse(directory_db.exists())
        self.assertFalse(empty_db.exists())
        self.assertFalse(huge_db.exists())

    def test_cli_read_failures_return_error_without_traceback(self):
        with patch(
                'watch_dog.diagnostic_cli.build_info',
                side_effect=RuntimeError('build unavailable')):
            version = self.invoke(core_main, 'version')
        self.assertEqual(version[0], 3)
        self.assertEqual(version[1], '')
        self.assertIn('CLI build information could not be read', version[2])
        database = self.root / 'live.sqlite3'
        write_snapshot(database, 'core', updated_at=self.now)
        with patch(
                'watch_dog.diagnostic_cli.read_diagnostics',
                side_effect=OSError('snapshot locked')):
            diag = self.invoke(
                core_main, 'diagnostics', '--database', database, '--json')
        self.assertEqual(diag[0], 3)
        self.assertEqual(diag[1], '')
        self.assertIn('collector diagnostics could not be read', diag[2])
        config = self.write_core()
        with patch(
                'watch_dog.diagnostics.read_diagnostics',
                side_effect=OSError('snapshot locked')):
            status = self.invoke(
                core_main, 'status', '--config', config, '--json', '--diagnostics')
        self.assertEqual(status[0], 3)
        self.assertIn('collector diagnostics could not be read', status[2])

    def test_concurrent_diagnostics_reads_stay_consistent(self):
        database = self.root / 'live.sqlite3'
        write_snapshot(database, 'core', updated_at=self.now)
        sidecar = Path(str(database) + '.diagnostics.json')
        before = sidecar.read_bytes()
        seen = []
        errors = []

        def reader():
            try:
                for _ in range(READ_LOOPS):
                    seen.append(read_diagnostics(database, 'core'))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(READ_THREADS)]
        for thread in threads:
            thread.start()
        code, text, err = self.invoke(
            core_main, 'diagnostics', '--database', database, '--json')
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(code, 0, err)
        payload = json.loads(text)
        self.assertEqual(payload['state'], 'fresh')
        self.assertEqual(payload['collector'], 'core')
        self.assertEqual(len(seen), READ_LOOPS * READ_THREADS)
        for item in seen:
            self.assertEqual(item['state'], 'fresh')
            self.assertEqual(item['writer']['pid'], 4242)
            self.assertEqual(item['duration_ms']['p95'], 9.001)
        self.assertEqual(sidecar.read_bytes(), before)
        self.assertFalse(database.exists())

    def test_pointer_config_errors_do_not_create_storage(self):
        pointer = self.root / '.watch-dog-config'
        with chdir(self.root):
            pointer.write_text('\n', encoding='utf-8')
            empty = self.invoke(core_main, 'diagnostics')
            self.assertEqual(empty[0], 2)
            self.assertIn('configuration/input error', empty[2])
            pointer.write_text('one.toml\ntwo.toml\n', encoding='utf-8')
            multi = self.invoke(core_main, 'diagnostics')
            self.assertEqual(multi[0], 2)
            pointer.write_text('missing.toml\n', encoding='utf-8')
            missing = self.invoke(core_main, 'diagnostics')
            self.assertEqual(missing[0], 2)
            self.assertIn('configuration', missing[2].lower())
        self.assert_no_storage()

    def test_status_diagnostics_when_snapshot_is_missing(self):
        config = self.write_core()
        result = self.invoke(
            core_main, 'status', '--config', config, '--json', '--diagnostics')
        self.assertEqual(result[0], 3, result[2])
        payload = json.loads(result[1])
        self.assertEqual(payload['diagnostics']['state'], 'missing')
        self.assertIsNone(payload['diagnostics']['writer'])
        self.assertFalse((self.root / 'journal.sqlite3').exists())

    def test_version_preserves_package_state_and_working_directory(self):
        version_before = watch_dog.__version__
        modules_before = set(sys.modules)
        cwd_before = Path.cwd()
        with chdir(self.root):
            code, text, err = self.invoke(core_main, '--version')
        self.assertEqual(code, 0, err)
        self.assertTrue(text.startswith(version_before), text)
        self.assertEqual(watch_dog.__version__, version_before)
        self.assertEqual(Path.cwd(), cwd_before)
        leftover = set(sys.modules) - modules_before
        for name in leftover:
            self.assertTrue(
                name == 'watch_dog' or name.startswith('watch_dog.'),
                name)
        self.assertEqual(list(self.root.iterdir()), [])
