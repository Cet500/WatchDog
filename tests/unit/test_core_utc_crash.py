"""Core journal crash at a known SQLite transaction point on a UTC-hour split."""
from datetime import datetime, timezone
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CHILD_FLAG = '--n31-cutcore-child'
EXIT_BEFORE_COMMIT = 71
EXIT_AFTER_COMMIT = 72
EXIT_MISSED_POINT = 73
EXIT_CHILD_ERROR = 74
UTC = timezone.utc
H10 = datetime(2026, 11, 12, 10, tzinfo=UTC)
H11 = datetime(2026, 11, 12, 11, tzinfo=UTC)
T_BASE_A = H10.replace(minute=58)
T_BASE_B = H10.replace(minute=59)
T_MERGE = H10.replace(minute=59, second=50)
T_SPLIT = H11.replace(second=10)
T_FAIL = H11.replace(second=20)
T_CONT_OK = H11.replace(second=10)
T_CONT_FAIL = H11.replace(second=40)
CONFIG_TEXT = (
    'project_id = "cutcore-n31"\n'
    'journal_path = "journal.sqlite3"\n'
    'interval_seconds = 60\n'
    'gap_seconds = 180\n'
    'split_utc_hour = true\n'
    '\n[[checks]]\n'
    'id = "disk"\n'
    'kind = "disk"\n'
    'path = "."\n'
    'min_free_pct = 10\n'
)


def _sql_kind(statement):
    return statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ''


def _child_main(argv):
    # Abrupt exit is allowed only in this disposable child process.
    try:
        mode, config_path = argv[0], argv[1]
        from watch_dog.config import load_config
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult

        cfg = load_config(config_path, require_runtime=False)
        journal = Journal(cfg)
        seen = []

        def trace(statement):
            seen.append(statement)

        journal.conn.set_trace_callback(trace)
        spec = cfg.checks[0]
        ok = ProbeResult('ok', 'disk_ok', 'hour-split')
        fail = ProbeResult('fail', 'disk_low', 'status-change')
        journal.record(spec, ok, T_MERGE, 1, commit=False)
        journal.record(spec, ok, T_SPLIT, 1, commit=False)
        journal.record(spec, fail, T_FAIL, 1, commit=False)
        dml = [item for item in seen if _sql_kind(item) in ('INSERT', 'UPDATE')]
        commits = [item for item in seen if _sql_kind(item) == 'COMMIT']
        if mode == 'before' and len(dml) >= 3 and not commits:
            os._exit(EXIT_BEFORE_COMMIT)
        if mode == 'after':
            journal.conn.commit()
            commits = [item for item in seen if _sql_kind(item) == 'COMMIT']
            if len(dml) >= 3 and commits:
                os._exit(EXIT_AFTER_COMMIT)
        os._exit(EXIT_MISSED_POINT)
    except Exception:
        os._exit(EXIT_CHILD_ERROR)


class CutcoreUtcCrashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _prepare(self, name):
        from watch_dog.config import load_config
        folder = self.root / name
        folder.mkdir()
        self.config_path = folder / 'watch-dog.toml'
        self.config_path.write_text(CONFIG_TEXT, encoding='utf-8')
        self.cfg = load_config(self.config_path, require_runtime=False)
        self.assertTrue(self.cfg.split_utc_hour)
        self.spec = self.cfg.checks[0]

    def _ok(self):
        from watch_dog.model import ProbeResult
        return ProbeResult('ok', 'disk_ok', 'baseline')

    def _fail(self):
        from watch_dog.model import ProbeResult
        return ProbeResult('fail', 'disk_low', 'continue-fail')

    def _write_baseline(self):
        from watch_dog.journal import Journal
        with Journal(self.cfg) as journal:
            journal.record(self.spec, self._ok(), T_BASE_A, 1)
            journal.record(self.spec, self._ok(), T_BASE_B, 1)
            rows = journal.conn.execute('SELECT status, samples_count FROM intervals').fetchall()
            self.assertEqual([(row['status'], row['samples_count']) for row in rows], [('ok', 2)])

    def _run_child(self, mode):
        completed = subprocess.run(
            [sys.executable, '-B', '-m', 'tests.unit.test_core_utc_crash', CHILD_FLAG, mode, str(self.config_path)],
            cwd=str(ROOT),
            timeout=10,
            capture_output=True,
            text=True,
        )
        expected = EXIT_BEFORE_COMMIT if mode == 'before' else EXIT_AFTER_COMMIT
        self.assertEqual(
            completed.returncode, expected,
            msg=f'child missed crash point: code={completed.returncode} stderr={completed.stderr!r}',
        )
        return completed

    def _open_parent(self):
        from watch_dog.journal import Journal
        journal = Journal(self.cfg)
        self.addCleanup(journal.close)
        self.assertEqual(journal.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        return journal

    def _history(self):
        from watch_dog.reader import read_history
        return read_history(
            self.cfg.journal_path, check_id=self.spec.id,
        )['intervals']

    def _latest(self, now):
        from watch_dog.reader import read_snapshot
        snap = read_snapshot(self.cfg, now=now)
        self.assertEqual(snap['journal_state'], 'ready')
        return snap['checks'][0]['last_result']

    def _hour(self, moment):
        from watch_dog.reader import read_hour_counts
        return read_hour_counts(
            self.cfg.journal_path, moment,
            check_id=self.spec.id,
            definition_id=self.spec.definition_id,
            project_id=self.cfg.project_id,
        )

    def _assert_ids_unique(self, rows):
        ids = [row['id'] for row in rows]
        self.assertEqual(len(ids), len(set(ids)))

    def _hour_samples(self, payload):
        self.assertEqual(payload['journal_state'], 'ready')
        self.assertEqual(payload['precision'], 'exact')
        if not payload['groups']:
            return 0
        return payload['groups'][0]['samples_count']

    def test_uncommitted_multiline_txn_keeps_confirmed_hour_counts(self):
        from watch_dog.journal import Journal
        for _repeat in range(2):
            with self.subTest(repeat=_repeat):
                self._prepare(f'before-{_repeat}')
                self._write_baseline()
                self._run_child('before')
                journal = self._open_parent()
                rows = list(journal.conn.execute(
                    'SELECT id, status, samples_count, last_checked_at FROM intervals ORDER BY id'
                ))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['status'], 'ok')
                self.assertEqual(rows[0]['samples_count'], 2)
                history = self._history()
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]['samples_count'], 2)
                latest = self._latest(T_BASE_B)
                self.assertEqual(latest['status'], 'ok')
                self.assertEqual(latest['last_checked_at'], history[0]['last_checked_at'])
                self.assertEqual(self._hour_samples(self._hour(H10)), 2)
                self.assertEqual(self._hour_samples(self._hour(H11)), 0)
                journal.close()
                with Journal(self.cfg) as writer:
                    writer.record(self.spec, self._ok(), T_MERGE, 1)
                    writer.record(self.spec, self._ok(), T_CONT_OK, 1)
                    writer.record(self.spec, self._fail(), T_FAIL, 1)
                continued = self._history()
                self._assert_ids_unique(continued)
                self.assertEqual(len(continued), 3)
                self.assertEqual(self._hour_samples(self._hour(H10)), 3)
                self.assertEqual(self._hour_samples(self._hour(H11)), 2)
                self.assertEqual(self._latest(T_FAIL)['status'], 'fail')
                with Journal(self.cfg) as again:
                    self.assertEqual(again.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                    self.assertEqual(
                        again.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0], 3,
                    )

    def test_committed_multiline_txn_survives_writer_exit(self):
        from watch_dog.journal import Journal
        for _repeat in range(2):
            with self.subTest(repeat=_repeat):
                self._prepare(f'after-{_repeat}')
                self._write_baseline()
                self._run_child('after')
                journal = self._open_parent()
                rows = list(journal.conn.execute(
                    'SELECT id, status, reason_code, samples_count, first_checked_at, last_checked_at '
                    'FROM intervals ORDER BY id'
                ))
                self.assertEqual(len(rows), 3)
                self.assertEqual(
                    [(row['status'], row['samples_count']) for row in rows],
                    [('ok', 3), ('ok', 1), ('fail', 1)],
                )
                history = self._history()
                self._assert_ids_unique(history)
                self.assertEqual(len(history), 3)
                latest = self._latest(T_FAIL)
                self.assertEqual(latest['status'], 'fail')
                self.assertEqual(latest['reason_code'], 'disk_low')
                self.assertEqual(latest['samples_count'], 1)
                self.assertEqual(self._hour_samples(self._hour(H10)), 3)
                hour11 = self._hour(H11)
                self.assertEqual(self._hour_samples(hour11), 2)
                self.assertEqual(hour11['groups'][0]['counts']['ok'], 1)
                self.assertEqual(hour11['groups'][0]['counts']['fail'], 1)
                journal.close()
                with Journal(self.cfg) as writer:
                    writer.record(self.spec, self._fail(), T_CONT_FAIL, 1)
                continued = self._history()
                self._assert_ids_unique(continued)
                self.assertEqual(len(continued), 3)
                self.assertEqual(continued[0]['status'], 'fail')
                self.assertEqual(continued[0]['samples_count'], 2)
                self.assertEqual(self._hour_samples(self._hour(H10)), 3)
                self.assertEqual(self._hour_samples(self._hour(H11)), 3)
                self.assertEqual(self._latest(T_CONT_FAIL)['status'], 'fail')
                with Journal(self.cfg) as again:
                    self.assertEqual(again.conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                    self.assertEqual(
                        [(row[0], row[1]) for row in again.conn.execute(
                            'SELECT status, samples_count FROM intervals ORDER BY id'
                        )],
                        [('ok', 3), ('ok', 1), ('fail', 2)],
                    )


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == CHILD_FLAG:
        _child_main(sys.argv[2:])
        os._exit(EXIT_MISSED_POINT)
    unittest.main()
