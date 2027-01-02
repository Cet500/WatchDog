"""Regression for bad snapshots, failed replace, and human CLI errors."""

import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from watch_dog import diagnostics as diag
from watch_dog.cli import main as core_main
from watch_dog.diagnostic_cli import format_diagnostics_text
from watch_dog.diagnostics import Diagnostics, read_diagnostics

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
STAMP = '2026-12-31T12:00:00.000000Z'
SHA = 'a' * 40
CLI = {'version': '0.1.0', 'git_commit': SHA, 'source': 'git', 'dirty': False}


def _writer(**kw):
    data = {
        'version': '9.9.9',
        'git_commit': SHA,
        'source': 'package',
        'dirty': False,
        'pid': 7,
        'started_at': STAMP,
    }
    data.update(kw)
    return data


def _snap(**kw):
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
    data.update(kw)
    return data


class DiagnosticsFailureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'journal.sqlite3'
        self.sidecar = Path(str(self.db) + '.diagnostics.json')
        self.mono = {'v': 1000.0}
        utc = patch.object(diag, '_utc_now', lambda: NOW)
        mono = patch.object(diag.time, 'monotonic', lambda: self.mono['v'])
        utc.start()
        mono.start()
        self.addCleanup(utc.stop)
        self.addCleanup(mono.stop)

    def write_raw(self, payload):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        self.sidecar.write_text(text, encoding='utf-8')

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = core_main([*map(str, args)])
        self.assertNotIn('Traceback', err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def opened(self):
        item = Diagnostics(self.db, 'core')
        self.enterContext(item)
        item.cycle(0.01)
        return item

    def test_invalid_counter_types_durations_and_file_type(self):
        self.write_raw(_snap())
        got = read_diagnostics(self.db, 'core')
        self.assertEqual((got['state'], got['writer']['pid'], got['cycles']), ('fresh', 7, 1))
        for payload in (
            '[]',
            _snap(duration_ms=['bad']),
            _snap(skipped_intervals=-1),
            _snap(duration_ms={'last': -0.1, 'mean': 1.0, 'max': 1.0, 'p95': 1.0}),
            _snap(duration_ms={'last': 3.0, 'mean': 1.0, 'max': 2.0, 'p95': 1.0}),
            _snap(duration_ms={'last': 1.0, 'mean': 1.0, 'max': 2.0, 'p95': 3.0}),
            _snap(write_errors=True),
            _snap(cycles=1.5),
        ):
            with self.subTest(payload=payload):
                self.write_raw(payload)
                self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'invalid')
        self.write_raw(_snap())
        info = os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 1, 0, 0, 32, 0, 0, 0))
        with patch.object(diag.os, 'fstat', return_value=info):
            self.assertEqual(read_diagnostics(self.db, 'core')['state'], 'invalid')

    def test_invalid_build_info_falls_back_to_unknown_fields(self):
        with patch('watch_dog.build_info.build_info', return_value=['bad']):
            with Diagnostics(self.db, 'core'):
                self.assertIsNone(read_diagnostics(self.db, 'core')['writer']['git_commit'])
        other = self.root / 'other.sqlite3'
        with patch(
            'watch_dog.build_info.build_info',
            return_value={
                'version': '9.9.9',
                'git_commit': SHA,
                'source': 'package',
                'dirty': 'yes',
            },
        ):
            with Diagnostics(other, 'metrics'):
                self.assertIsNone(read_diagnostics(other, 'metrics')['writer']['dirty'])

    def test_partial_write_replace_oversize_and_race_keep_prior_rules(self):
        item = self.opened()
        before = self.sidecar.read_bytes()
        self.mono['v'] += 60
        with patch.object(diag.os, 'write', return_value=0):
            item.cycle(0.02)
        self.assertEqual(self.sidecar.read_bytes(), before)
        self.mono['v'] += 60
        real_unlink = os.unlink

        def busy_tmp(path):
            if str(path).endswith('.tmp'):
                raise OSError('tmp busy')
            real_unlink(path)

        with (
            patch.object(diag.os, 'replace', side_effect=OSError('replace failed')),
            patch.object(diag.os, 'unlink', busy_tmp),
        ):
            item.cycle(0.03)
        self.assertEqual(self.sidecar.read_bytes(), before)
        self.assertEqual(read_diagnostics(self.db, 'core')['cycles'], 1)
        self.mono['v'] += 60
        with patch.object(diag.json, 'dumps', return_value='x' * 9000):
            item.cycle(0.04)
        self.assertEqual(self.sidecar.read_bytes(), before)
        self.mono['v'] += 60
        real_mkstemp, real_close, held = tempfile.mkstemp, os.close, {'fd': None}

        def tracking_mkstemp(*args, **kwargs):
            fd, tmp = real_mkstemp(*args, **kwargs)
            held['fd'] = fd
            return fd, tmp

        def close_and_poison(fd):
            real_close(fd)
            if fd == held['fd']:
                held['fd'] = None
                self.sidecar.write_text('{"owner":"other"}', encoding='utf-8')

        with (
            patch.object(diag.tempfile, 'mkstemp', tracking_mkstemp),
            patch.object(diag.os, 'close', close_and_poison),
        ):
            item.cycle(0.05)
        self.assertEqual(self.sidecar.read_text(encoding='utf-8'), '{"owner":"other"}')

    def test_human_cli_dirty_duration_and_build_errors(self):
        def shown(snap):
            return format_diagnostics_text(snap, CLI)

        self.assertIn('writer dirty: true', shown(_snap(writer=_writer(dirty=True), state='fresh')))
        self.assertIn(
            'writer dirty: false', shown(_snap(writer=_writer(dirty=False), state='fresh'))
        )
        self.assertIn('duration: none', shown({**_snap(state='fresh'), 'duration_ms': None}))
        self.write_raw(_snap(writer=_writer(dirty=True)))
        with patch('watch_dog.diagnostic_cli.build_info', return_value=dict(CLI)):
            code, text, err = self.invoke('diagnostics', '--database', self.db)
        self.assertEqual(code, 0, err)
        self.assertIn('collector core: fresh', text)
        self.assertIn('writer dirty: true', text)
        with patch('watch_dog.diagnostic_cli.build_info', side_effect=RuntimeError('no-build')):
            human = self.invoke('diagnostics', '--database', self.db)
        self.assertEqual((human[0], human[1]), (3, ''))
        self.assertIn('CLI build information could not be read', human[2])
        config = self.root / 'watch-dog.toml'
        config.write_text(
            'project_id="cov"\njournal_path="journal.sqlite3"\n'
            'interval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\n',
            encoding='utf-8',
        )
        with patch('watch_dog.diagnostic_cli.cli_build_info', side_effect=RuntimeError('no-build')):
            status = self.invoke('status', '--config', config, '--diagnostics')
        self.assertEqual(status[0], 3)
        self.assertIn('CLI build information could not be read', status[2])
        self.assertIn('journal=missing', status[1])
