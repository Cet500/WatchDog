"""Guard checks for diagnostics sidecar identity, CLI output and publication."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch
import errno
import json
import os
import sys
import tempfile
import unittest

from watch_dog.cli import main as core_main
from watch_dog.config import ConfigError, load_config, reserved_log_paths
from watch_dog.diagnostic_cli import cli_build_info, emit_diagnostics, emit_version
from watch_dog.diagnostics import Diagnostics, read_diagnostics, snapshot_path
from watch_dog import diagnostics as diag


NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
STAMP = '2026-12-31T12:00:00.000000Z'
SHA = 'a' * 40
CLI_BUILD = {
    'version': '0.1.0',
    'git_commit': SHA,
    'source': 'git',
    'dirty': False,
}


def _writer(**overrides):
    data = {
        'version': '0.1.0',
        'git_commit': SHA,
        'source': 'package',
        'dirty': False,
        'pid': 7,
        'started_at': STAMP,
    }
    data.update(overrides)
    return data


def _snapshot(**overrides):
    data = {
        'schema': 'watch_dog.diagnostics.v1',
        'collector': 'core',
        'status': 'running',
        'writer': _writer(),
        'updated_at': STAMP,
        'uptime_seconds': 1.0,
        'cycles': 1,
        'skipped_intervals': 0,
        'write_errors': 0,
        'duration_ms': {'last': 1.0, 'mean': 1.0, 'max': 1.0, 'p95': 1.0},
    }
    data.update(overrides)
    return data


class DiagnosticsSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / 'journal.sqlite3'
        self.db.write_bytes(b'synthetic-db')
        self.sidecar = Path(str(self.db) + '.diagnostics.json')
        patcher = patch('watch_dog.diagnostic_cli.build_info', return_value=dict(CLI_BUILD))
        patcher.start()
        self.addCleanup(patcher.stop)
        utc = patch.object(diag, '_utc_now', lambda: NOW)
        utc.start()
        self.addCleanup(utc.stop)

    def write_raw(self, payload, database=None):
        path = Path(str(self.db if database is None else database) + '.diagnostics.json')
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        elif isinstance(payload, str):
            path.write_text(payload, encoding='utf-8')
        else:
            path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = core_main([*map(str, args)])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        self.assertNotIn('Traceback', err.getvalue())
        self.assertNotIn('Traceback', out.getvalue())
        return code, out.getvalue(), err.getvalue()

    def write_core_config(self, journal='journal.sqlite3', log_path=None):
        path = self.root / 'watch-dog.toml'
        body = (
            'project_id="guarddiag"\n'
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
        if log_path is not None:
            body = body.replace(
                'timeout_seconds=5\n',
                f'timeout_seconds=5\nlog_path="{log_path}"\n',
            )
        path.write_text(body, encoding='utf-8')
        return path

    def assert_invalid_snapshot(self, database=None):
        result = read_diagnostics(self.db if database is None else database, 'core')
        self.assertEqual(result['state'], 'invalid')
        self.assertIsNone(result['writer'])
        self.assertIsNone(result['cycles'])
        self.assertNotEqual(result['state'], 'fresh')
        return result

    def assert_clean_output(self, *texts):
        banned = (
            '://', str(self.root), '\nleak', '\x00', '\x1b',
            'not-a-sha', 'evil-source', '\ud800',
        )
        for text in texts:
            for item in banned:
                self.assertNotIn(item, text)
            self.assertNotIn('Infinity', text)
            self.assertNotIn('NaN', text)

    def test_reserved_log_paths_include_diagnostics_sidecar(self):
        config = self.write_core_config()
        reserved = reserved_log_paths(config, self.db)
        sidecar = Path(str(self.db) + '.diagnostics.json')
        self.assertIn(sidecar, reserved)
        blocked = self.write_core_config(log_path='journal.sqlite3.diagnostics.json')
        with self.assertRaises(ConfigError) as caught:
            load_config(blocked, require_runtime=False)
        self.assertIn('log_path', str(caught.exception))
        allowed = self.write_core_config(log_path='observer.log')
        loaded = load_config(allowed, require_runtime=False)
        self.assertEqual(loaded.log_path, (self.root / 'observer.log').resolve())

    def test_untrusted_writer_fields_make_snapshot_invalid(self):
        cases = [
            _writer(version='https://example.invalid/pkg'),
            _writer(version=str(self.root / 'secret')),
            _writer(version='0.1.0\nleak'),
            _writer(version='0.1.0\x1b[31m'),
            _writer(version='0.1.0\ud800'),
            _writer(git_commit='not-a-sha'),
            _writer(source='evil-source'),
        ]
        for writer in cases:
            with self.subTest(writer=writer):
                self.write_raw(_snapshot(writer=writer))
                self.assert_invalid_snapshot()
                json_out = self.invoke('diagnostics', '--database', self.db, '--json')
                text_out = self.invoke('diagnostics', '--database', self.db)
                self.assertEqual(json_out[0], 0, json_out[2])
                self.assertEqual(text_out[0], 0, text_out[2])
                payload = json.loads(json_out[1])
                self.assertEqual(payload['state'], 'invalid')
                self.assertIsNone(payload['writer'])
                self.assertIn('collector core: invalid', text_out[1])
                self.assertIn('writer: none', text_out[1])
                self.assertNotIn('collector core: fresh', text_out[1])
                self.assert_clean_output(json_out[1], text_out[1], json_out[2], text_out[2])

    def test_cli_hides_garbage_build_identity_and_surrogates(self):
        dirty = {
            'version': '0.1.0\ud800',
            'git_commit': 'not-a-sha',
            'source': 'evil-source',
            'dirty': False,
        }
        with patch('watch_dog.diagnostic_cli.build_info', return_value=dirty):
            info = cli_build_info()
            self.assertEqual(info['version'], 'unknown')
            self.assertIsNone(info['git_commit'])
            self.assertIsNone(info['source'])
            version = self.invoke('--version')
            payload = self.invoke('version', '--json')
        self.assertEqual(version[0], 0, version[2])
        self.assertEqual(version[1], 'unknown\n')
        parsed = json.loads(payload[1])
        self.assertEqual(parsed['version'], 'unknown')
        self.assertIsNone(parsed['git_commit'])
        self.assertIsNone(parsed['source'])
        self.assert_clean_output(version[1], payload[1], version[2], payload[2])

        path_build = {
            'version': 'https://example.invalid/cli',
            'git_commit': str(self.root / 'repo'),
            'source': 'file://local',
            'dirty': 'yes',
        }
        with patch('watch_dog.diagnostic_cli.build_info', return_value=path_build):
            hidden = self.invoke('version', '--json')
        body = json.loads(hidden[1])
        self.assertEqual(body['version'], 'unknown')
        self.assertIsNone(body['git_commit'])
        self.assertIsNone(body['source'])
        self.assertIsNone(body['dirty'])
        self.assert_clean_output(hidden[1], hidden[2])

    def test_database_symlink_matches_config_without_following_json_link(self):
        config = self.write_core_config()
        self.write_raw(_snapshot())
        alias = self.root / 'alias.sqlite3'
        created = False
        try:
            os.symlink(self.db, alias)
            created = alias.is_symlink()
        except (OSError, NotImplementedError, AttributeError):
            created = False
        before = {path.name for path in self.root.iterdir()}
        via_config = self.invoke('diagnostics', '--config', config, '--json')
        self.assertEqual(via_config[0], 0, via_config[2])
        config_payload = json.loads(via_config[1])
        self.assertEqual(config_payload['state'], 'fresh')
        if created:
            self.assertEqual(snapshot_path(alias), self.sidecar)
            via_alias = self.invoke('diagnostics', '--database', alias, '--json')
            self.assertEqual(via_alias[0], 0, via_alias[2])
            self.assertEqual(json.loads(via_alias[1]), config_payload)
            self.assertFalse(Path(str(alias) + '.diagnostics.json').exists())
        else:
            via_db = self.invoke('diagnostics', '--database', self.db, '--json')
            self.assertEqual(json.loads(via_db[1]), config_payload)
        after = {path.name for path in self.root.iterdir()}
        self.assertEqual(after, before | ({alias.name} if created else set()))
        self.assertEqual(self.db.read_bytes(), b'synthetic-db')

        secret = self.root / 'secret.json'
        secret.write_text('{"secret":true}', encoding='utf-8')
        self.sidecar.unlink()
        linked = False
        try:
            os.symlink(secret, self.sidecar)
            linked = self.sidecar.is_symlink()
        except (OSError, NotImplementedError, AttributeError):
            linked = False
        if linked:
            result = read_diagnostics(self.db, 'core')
            self.assertEqual(result['state'], 'invalid')
            with Diagnostics(self.db, 'core') as item:
                item.cycle(0.01)
            self.assertTrue(self.sidecar.is_symlink())
            self.assertEqual(secret.read_text(encoding='utf-8'), '{"secret":true}')
            cli = self.invoke('diagnostics', '--database', self.db, '--json')
            self.assertEqual(json.loads(cli[1])['state'], 'invalid')
            self.assertNotIn('secret', cli[1])
        else:
            info = os.stat_result((0o120777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            with patch.object(diag.os, 'lstat', return_value=info):
                self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'invalid')

    def test_readonly_diagnostics_does_not_create_files(self):
        missing = self.root / 'absent.sqlite3'
        before = {path.name for path in self.root.iterdir()}
        code, text, err = self.invoke('diagnostics', '--database', missing, '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(text)['state'], 'missing')
        self.assertEqual({path.name for path in self.root.iterdir()}, before)
        self.assertFalse(missing.exists())
        self.assertFalse(Path(str(missing) + '.diagnostics.json').exists())

    def test_huge_duration_does_not_poison_json(self):
        with Diagnostics(self.db, 'core') as item:
            with self.assertRaises(ValueError):
                item.cycle(1e308)
            item.cycle(0.1)
            payload = item._duration_payload()
            for key in ('last', 'mean', 'max', 'p95'):
                self.assertTrue(payload[key] is None or payload[key] < float('inf'))
            published = json.loads(self.sidecar.read_text(encoding='utf-8'))
            encoded = json.dumps(published, allow_nan=False)
            self.assertNotIn('Infinity', encoded)
            self.assertNotIn('NaN', encoded)
        result = read_diagnostics(self.db, 'core')
        self.assertEqual(result['state'], 'stopped')
        self.assertTrue(all(
            value is None or value < float('inf')
            for value in result['duration_ms'].values()
        ))
        cli = self.invoke('diagnostics', '--database', self.db, '--json')
        self.assertEqual(cli[0], 0, cli[2])
        self.assert_clean_output(cli[1], cli[2])
        json.loads(cli[1])

    def test_enospc_and_os_errors_are_not_retried(self):
        writes = []

        def boom(fd, data):
            writes.append(len(data))
            raise OSError(errno.ENOSPC, 'disk full')

        with patch.object(diag.os, 'write', side_effect=boom):
            with Diagnostics(self.db, 'core') as item:
                self.assertEqual(len(writes), 1)
                item.cycle(0.01)
                self.assertEqual(len(writes), 2)
                for _ in range(20):
                    item.cycle(0.01)
                    item.write_error()
                    item.heartbeat()
                self.assertEqual(len(writes), 2)
        self.assertFalse(self.sidecar.exists())

        attempts = []

        def denied(path, collector, payload):
            attempts.append(payload['status'])
            raise OSError(errno.EACCES, 'denied')

        with patch.object(diag, '_publish', denied):
            with Diagnostics(self.db, 'core') as item:
                self.assertEqual(attempts, ['running'])
                item.heartbeat()
                item.cycle(0.02)
                self.assertEqual(attempts, ['running', 'running'])

    def test_main_exception_is_not_hidden_when_publish_fails(self):
        with self.assertRaisesRegex(RuntimeError, 'keep-main'):
            with patch.object(diag, '_publish', side_effect=OSError(errno.ENOSPC, 'full')):
                with Diagnostics(self.db, 'core'):
                    raise RuntimeError('keep-main')
        item = Diagnostics(self.db, 'core')
        item.__enter__()
        with patch.object(diag, '_publish', side_effect=RuntimeError('publish-failed')):
            with self.assertRaisesRegex(ValueError, 'keep-exit'):
                try:
                    raise ValueError('keep-exit')
                except ValueError:
                    item.__exit__(*sys.exc_info())
                    raise

    def test_emit_helpers_keep_json_finite(self):
        self.write_raw(_snapshot())
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = emit_diagnostics(self.db, 'core', True)
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['state'], 'fresh')
        json.dumps(payload, allow_nan=False)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = emit_version('core', True)
        self.assertEqual(code, 0, err.getvalue())
        json.loads(out.getvalue())
