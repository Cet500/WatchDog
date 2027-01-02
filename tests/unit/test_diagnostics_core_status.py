"""Core collector status through the CLI after a real daemon run."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
import json
import os
import tempfile
import threading
import time
import unittest

from watch_dog.cli import main as core_main
from watch_dog.config import load_config
from watch_dog.diagnostics import read_diagnostics, snapshot_path
from watch_dog.journal import Journal, JournalError
from watch_dog.runner import run_daemon, run_once


DIAG_KEYS = {
    'schema', 'collector', 'state', 'writer', 'updated_at',
    'uptime_seconds', 'cycles', 'skipped_intervals', 'write_errors',
    'duration_ms',
}
WAIT_SECONDS = 3.0
POLL_SECONDS = 0.02


class HoldClock:
    """Public scheduler clock that stays blocked until the test releases it."""

    def __init__(self):
        self.now = 0.0
        self._waiting = threading.Event()
        self._release = threading.Event()

    def monotonic(self):
        return self.now

    def wait(self, seconds, stop, done=None):
        self._waiting.set()
        try:
            while not stop.is_set():
                if self._release.wait(POLL_SECONDS):
                    self._release.clear()
                    if stop.is_set():
                        return 'stop'
                    if done is not None and done.is_set():
                        return 'done'
                    return 'due'
                if done is not None and done.is_set():
                    return 'done'
            return 'stop'
        finally:
            self._waiting.clear()

    def wait_until_blocked(self, timeout=WAIT_SECONDS):
        if not self._waiting.wait(timeout):
            raise AssertionError('aligned scheduler is not waiting')

    def unblock(self):
        self._release.set()


class CoreStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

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

    def wait_until(self, predicate, message, timeout=WAIT_SECONDS):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(POLL_SECONDS)
        raise AssertionError(message)

    def write_flag(self, name='ready.flag'):
        path = self.root / name
        path.write_text('ok\n', encoding='utf-8')
        return path

    def write_legacy(self, *, flag='ready.flag', journal='legacy.sqlite3', name='legacy.toml'):
        path = self.root / name
        path.write_text(
            'project_id="clientcross-legacy"\n'
            f'journal_path="{journal}"\n'
            'interval_seconds=1\n'
            'gap_seconds=2\n'
            'timeout_seconds=2\n'
            '[[checks]]\n'
            'id="ready-file"\n'
            'kind="file"\n'
            f'path="{flag}"\n',
            encoding='utf-8',
        )
        return path, load_config(path)

    def write_aligned(self, *, flag='ready.flag', journal='aligned.sqlite3', name='aligned.toml'):
        path = self.root / name
        path.write_text(
            'project_id="clientcross-aligned"\n'
            f'journal_path="{journal}"\n'
            'interval_seconds=5\n'
            'gap_seconds=10\n'
            'timeout_seconds=2\n'
            '[[checks]]\n'
            'id="ready-file"\n'
            'kind="file"\n'
            f'path="{flag}"\n'
            'interval_seconds=5\n',
            encoding='utf-8',
        )
        return path, load_config(path)

    def sidecar_payload(self, cfg):
        path = snapshot_path(cfg.journal_path)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None

    def wait_cycles(self, cfg, minimum=1):
        self.wait_until(
            lambda: (payload := self.sidecar_payload(cfg)) is not None
            and type(payload.get('cycles')) is int
            and payload['cycles'] >= minimum,
            f'diagnostics cycles did not reach {minimum}',
        )

    def start_legacy(self, cfg):
        stop = threading.Event()
        ready = threading.Event()
        errors = []

        def run():
            try:
                run_daemon(cfg, stop, on_ready=ready.set)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, name='clientcross-legacy')
        thread.start()
        self.addCleanup(lambda: (stop.set(), thread.join(WAIT_SECONDS)))
        self.assertTrue(ready.wait(WAIT_SECONDS), 'legacy daemon did not become ready')
        self.wait_cycles(cfg)
        return stop, thread, errors

    def start_aligned(self, cfg, clock):
        stop = threading.Event()
        ready = threading.Event()
        errors = []

        def run():
            try:
                run_daemon(cfg, stop, clock=clock, on_ready=ready.set)
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, name='clientcross-aligned')
        thread.start()
        self.addCleanup(lambda: (stop.set(), clock.unblock(), thread.join(WAIT_SECONDS)))
        self.assertTrue(ready.wait(WAIT_SECONDS), 'aligned daemon did not become ready')
        self.wait_cycles(cfg)
        clock.wait_until_blocked()
        return stop, thread, errors

    def stop_legacy(self, stop, thread, errors):
        stop.set()
        thread.join(WAIT_SECONDS)
        self.assertFalse(thread.is_alive(), 'legacy daemon did not stop')
        self.assertEqual(errors, [])

    def stop_aligned(self, stop, clock, thread, errors):
        stop.set()
        clock.unblock()
        thread.join(WAIT_SECONDS)
        self.assertFalse(thread.is_alive(), 'aligned daemon did not stop')
        self.assertEqual(errors, [])

    def cli_diagnostics(self, config_path):
        code, text, err = self.invoke('diagnostics', '--config', config_path, '--json')
        self.assertEqual(code, 0, err)
        payload = json.loads(text)
        self.assertEqual(set(payload), DIAG_KEYS)
        self.assertEqual(payload['schema'], 'watch_dog.diagnostics.v1')
        self.assertEqual(payload['collector'], 'core')
        duration = payload['duration_ms']
        if payload['state'] in ('missing', 'invalid'):
            self.assertIsNone(duration)
        else:
            self.assertEqual(set(duration), {'last', 'mean', 'max', 'p95'})
        return payload

    def assert_live_writer(self, payload):
        self.assertEqual(payload['state'], 'fresh')
        self.assertIsInstance(payload['writer'], dict)
        self.assertEqual(payload['writer']['pid'], os.getpid())
        self.assertGreaterEqual(payload['cycles'], 1)
        self.assertEqual(payload['write_errors'], 0)

    def assert_stopped_not_running(self, payload, cfg):
        sidecar = self.sidecar_payload(cfg)
        self.assertIsNotNone(sidecar)
        self.assertEqual(sidecar['status'], 'stopped')
        self.assertEqual(payload['state'], 'stopped')
        self.assertNotEqual(payload['state'], 'fresh')
        self.assertEqual(payload['writer']['pid'], os.getpid())
        self.assertGreaterEqual(payload['cycles'], 1)
        live = read_diagnostics(cfg.journal_path, 'core')
        self.assertEqual(live['state'], 'stopped')

    def test_legacy_cli_reads_live_and_stopped_daemon(self):
        self.write_flag()
        config_path, cfg = self.write_legacy()
        self.assertFalse(cfg.aligned_schedule)
        before = self.cli_diagnostics(config_path)
        self.assertEqual(before['state'], 'missing')
        self.assertFalse(cfg.journal_path.exists())

        stop, thread, errors = self.start_legacy(cfg)
        live_reads = [self.cli_diagnostics(config_path) for _ in range(3)]
        for payload in live_reads:
            self.assert_live_writer(payload)
        status_code, status_text, status_err = self.invoke(
            'status', '--config', config_path, '--json', '--diagnostics')
        self.assertEqual(status_code, 0, status_err)
        status = json.loads(status_text)
        self.assertEqual(status['kind'], 'watch_dog.snapshot')
        self.assertEqual(status['journal_state'], 'ready')
        self.assertEqual(status['checks'][0]['last_result']['status'], 'ok')
        self.assertEqual(status['diagnostics']['collector'], 'core')
        self.assertEqual(status['diagnostics']['state'], 'fresh')
        self.assertEqual(status['diagnostics']['writer']['pid'], os.getpid())

        self.stop_legacy(stop, thread, errors)
        stopped = self.cli_diagnostics(config_path)
        self.assert_stopped_not_running(stopped, cfg)
        human_code, human_text, human_err = self.invoke(
            'diagnostics', '--config', config_path)
        self.assertEqual(human_code, 0, human_err)
        self.assertIn('collector core: stopped', human_text)
        self.assertNotIn('state: fresh', human_text)

        after_code, after_text, after_err = self.invoke(
            'status', '--config', config_path, '--json', '--diagnostics')
        self.assertEqual(after_code, 0, after_err)
        after = json.loads(after_text)
        self.assertEqual(after['diagnostics']['state'], 'stopped')
        self.assertEqual(after['journal_state'], 'ready')

    def test_aligned_cli_reads_live_and_stopped_daemon(self):
        self.write_flag()
        config_path, cfg = self.write_aligned()
        self.assertTrue(cfg.aligned_schedule)
        clock = HoldClock()
        stop, thread, errors = self.start_aligned(cfg, clock)

        live_reads = [self.cli_diagnostics(config_path) for _ in range(3)]
        for payload in live_reads:
            self.assert_live_writer(payload)
        by_database = self.invoke(
            'diagnostics', '--database', cfg.journal_path, '--json')
        self.assertEqual(by_database[0], 0, by_database[2])
        database_payload = json.loads(by_database[1])
        self.assertEqual(database_payload['state'], 'fresh')
        self.assertEqual(database_payload['writer']['started_at'], live_reads[0]['writer']['started_at'])

        self.stop_aligned(stop, clock, thread, errors)
        stopped = self.cli_diagnostics(config_path)
        self.assert_stopped_not_running(stopped, cfg)
        again = self.cli_diagnostics(config_path)
        self.assertEqual(again['state'], 'stopped')
        self.assertEqual(again['writer']['started_at'], stopped['writer']['started_at'])

    def test_second_writer_cannot_overwrite_cli_status(self):
        self.write_flag()
        config_path, cfg = self.write_aligned(journal='locked.sqlite3', name='locked.toml')
        clock = HoldClock()
        stop, thread, errors = self.start_aligned(cfg, clock)
        first = self.cli_diagnostics(config_path)
        self.assert_live_writer(first)

        with self.assertRaises(JournalError):
            run_daemon(cfg, threading.Event(), clock=HoldClock())
        blocked = self.cli_diagnostics(config_path)
        self.assertEqual(blocked['state'], 'fresh')
        self.assertEqual(blocked['writer']['pid'], first['writer']['pid'])
        self.assertEqual(blocked['writer']['started_at'], first['writer']['started_at'])
        self.assertEqual(blocked['cycles'], first['cycles'])

        self.stop_aligned(stop, clock, thread, errors)
        stopped = self.cli_diagnostics(config_path)
        self.assert_stopped_not_running(stopped, cfg)
        self.assertEqual(stopped['writer']['started_at'], first['writer']['started_at'])

    def test_probe_failure_differs_from_save_error_in_cli(self):
        missing_flag = 'absent.flag'
        fail_path, fail_cfg = self.write_legacy(
            flag=missing_flag, journal='probe-fail.sqlite3', name='probe-fail.toml')
        self.assertFalse((self.root / missing_flag).exists())
        stop, thread, errors = self.start_legacy(fail_cfg)
        live = self.cli_diagnostics(fail_path)
        self.assertEqual(live['state'], 'fresh')
        self.assertEqual(live['write_errors'], 0)
        status_code, status_text, status_err = self.invoke(
            'status', '--config', fail_path, '--json')
        self.assertEqual(status_code, 0, status_err)
        status = json.loads(status_text)
        self.assertEqual(status['checks'][0]['last_result']['status'], 'fail')
        self.assertEqual(status['checks'][0]['last_result']['reason_code'], 'file_missing')
        self.stop_legacy(stop, thread, errors)
        probe_done = self.cli_diagnostics(fail_path)
        self.assertEqual(probe_done['state'], 'stopped')
        self.assertEqual(probe_done['write_errors'], 0)
        self.assertGreaterEqual(probe_done['cycles'], 1)

        self.write_flag('save.flag')
        save_path, save_cfg = self.write_aligned(
            flag='save.flag', journal='save-error.sqlite3', name='save-error.toml')
        clock = HoldClock()
        save_stop = threading.Event()
        save_errors = []

        def boom(*_args, **_kwargs):
            raise JournalError('cannot write journal')

        def run_save():
            try:
                run_daemon(save_cfg, save_stop, clock=clock)
            except JournalError as exc:
                save_errors.append(exc)

        with patch.object(Journal, 'record', boom):
            worker = threading.Thread(target=run_save, name='clientcross-save-error')
            worker.start()
            self.addCleanup(lambda: (save_stop.set(), clock.unblock(), worker.join(WAIT_SECONDS)))
            worker.join(WAIT_SECONDS)
        self.assertFalse(worker.is_alive(), 'save-error daemon did not exit')
        self.assertTrue(save_errors)
        saved = self.cli_diagnostics(save_path)
        self.assertEqual(saved['state'], 'error')
        self.assertGreaterEqual(saved['write_errors'], 1)
        self.assertNotEqual(saved['state'], probe_done['state'])
        self.assertNotEqual(saved['write_errors'], probe_done['write_errors'])

    def test_old_cli_interfaces_stay_stable_after_daemon(self):
        self.write_flag()
        config_path, cfg = self.write_legacy(journal='stable.sqlite3', name='stable.toml')
        once_results = run_once(cfg)
        self.assertEqual(once_results[0]['status'], 'ok')
        missing = self.cli_diagnostics(config_path)
        self.assertEqual(missing['state'], 'missing')
        self.assertFalse(snapshot_path(cfg.journal_path).exists())

        stop, thread, errors = self.start_legacy(cfg)
        self.stop_legacy(stop, thread, errors)

        check_code, check_text, check_err = self.invoke(
            'config-check', '--config', config_path, '--json')
        self.assertEqual(check_code, 0, check_err)
        checked = json.loads(check_text)
        self.assertEqual(checked, {
            'valid': True,
            'project_id': 'clientcross-legacy',
            'checks': 1,
        })

        plain_code, plain_text, plain_err = self.invoke(
            'status', '--config', config_path, '--json')
        self.assertEqual(plain_code, 0, plain_err)
        plain = json.loads(plain_text)
        self.assertEqual(plain['kind'], 'watch_dog.snapshot')
        self.assertEqual(plain['version'], 1)
        self.assertEqual(plain['journal_state'], 'ready')
        self.assertNotIn('diagnostics', plain)

        compact_code, compact_text, compact_err = self.invoke(
            'status', '--config', config_path, '--compact')
        self.assertEqual(compact_code, 0, compact_err)
        compact = json.loads(compact_text)
        self.assertEqual(compact['kind'], 'watch_dog.compact')
        self.assertNotIn('diagnostics', compact)

        history_code, history_text, history_err = self.invoke(
            'history', '--config', config_path, '--json')
        self.assertEqual(history_code, 0, history_err)
        history = json.loads(history_text)
        self.assertEqual(history['kind'], 'watch_dog.history')
        self.assertEqual(history['journal_state'], 'ready')
        self.assertGreaterEqual(len(history['intervals']), 1)
        self.assertEqual(history['intervals'][0]['check_id'], 'ready-file')

        version_code, version_text, version_err = self.invoke('version')
        self.assertEqual(version_code, 0, version_err)
        json_code, json_text, json_err = self.invoke('version', '--json')
        self.assertEqual(json_code, 0, json_err)
        info = json.loads(json_text)
        self.assertEqual(info['client'], 'core')
        expected = ' '.join(filter(None, (info['version'], info['git_commit'])))
        short_code, short_text, short_err = self.invoke('--version')
        self.assertEqual(short_code, 0, short_err)
        self.assertEqual(short_text, expected + (' (dirty)' if info['dirty'] else '') + '\n')
        self.assertIn(f"WatchDog {info['version']}\n", version_text)
        self.assertIn(f"Core {info['component_version']}", ' '.join(version_text.split()))
        self.assertEqual(info['component_version'], info['components']['core']['version'])
        self.assertNotIn('writer build', version_text)

        conflict = self.invoke(
            'status', '--config', config_path, '--compact', '--diagnostics')
        self.assertEqual(conflict[0], 2)
        self.assertIn('--compact and --diagnostics cannot be combined', conflict[2])

        stopped = self.cli_diagnostics(config_path)
        self.assertEqual(stopped['state'], 'stopped')
        samples_before = history['intervals'][0]['samples_count']
        reread = self.invoke('history', '--config', config_path, '--json')
        self.assertEqual(reread[0], 0, reread[2])
        samples_after = json.loads(reread[1])['intervals'][0]['samples_count']
        self.assertEqual(samples_after, samples_before)
