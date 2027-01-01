"""Source clock for opt-in command.max_age_seconds on synthetic journals."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config, load_config
from watch_dog.journal import Journal, SCHEMA_VERSION
from watch_dog.model import ProbeResult, parse_stamp, stamp
from watch_dog.reader import compact_snapshot, read_history, read_snapshot
from watch_dog.runner import apply_command_freshness, run_check, run_once


UTC = timezone.utc
NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
OLD_SCHEMA5 = '''
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE intervals(
 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('ok','warn','fail','disabled','unknown')),
 reason_code TEXT NOT NULL, detail TEXT NOT NULL,
 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
 samples_count INTEGER NOT NULL, duration_ms INTEGER,
 duration_min_ms INTEGER, duration_max_ms INTEGER, duration_sum_ms INTEGER,
 duration_min_at TEXT, duration_max_at TEXT,
 max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL);
CREATE INDEX check_definition ON intervals(check_id,definition_id,id);
CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,
 PRIMARY KEY(source_id,row_id));
CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
 SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
'''


def probe(status='ok', reason='ready', **extra):
    body = {
        'kind': 'watch_dog.probe', 'version': 1, 'status': status,
        'reason_code': reason, 'detail': extra.pop('detail', 'live'),
    }
    body.update(extra)
    return body


class SourceClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'journal.sqlite3'

    def command_spec(self, max_age=30, definition='cmd-def', env=None):
        options = {'argv': [sys.executable, '-c', 'pass'], 'cwd': str(self.root)}
        if max_age is not None:
            options['max_age_seconds'] = max_age
        if env:
            options['env'] = list(env)
        return CheckSpec('adapter', 'command', True, 5, None, definition, options)

    def disk_spec(self):
        return CheckSpec('disk', 'disk', True, 5, None, 'disk-def', {'path': '.'})

    def config(self, spec, path=None):
        return Config('sourceclock', path or self.db, 60, 120, (spec,))

    def write_cfg(self, check):
        path = self.root / 'watch-dog.toml'
        path.write_text(
            'project_id="sourceclock"\njournal_path="journal.sqlite3"\n'
            'interval_seconds=60\ngap_seconds=120\ntimeout_seconds=5\n' + check,
            encoding='utf-8')
        return path

    def adapter(self, payload, name='adapter.py'):
        script = self.root / name
        text = payload if isinstance(payload, str) else (
            'print(' + repr(json.dumps(payload, allow_nan=True)) + ')\n')
        script.write_text(text, encoding='utf-8')
        return script

    def cmd(self, script, extra=''):
        return (
            f'[[checks]]\nid="adapter"\nkind="command"\n'
            f'argv={json.dumps([sys.executable, str(script)])}\n'
            f'cwd={json.dumps(str(self.root))}\n' + extra
        )

    def snapshot_item(self, cfg, now=NOW):
        snap = read_snapshot(cfg, now)
        self.assertEqual(snap['journal_state'], 'ready')
        return snap['checks'][0]

    def compact_item(self, cfg, now=NOW):
        return compact_snapshot(cfg, now)['checks'][0]

    def test_runner_stores_utc_observed_at_and_collects_at_acceptance(self):
        observed = (datetime.now(UTC) - timedelta(seconds=8)).astimezone(
            timezone(timedelta(hours=10))
        ).replace(microsecond=0)
        cfg = load_config(self.write_cfg(self.cmd(
            self.adapter(probe(observed_at=observed.isoformat(), detail='token-not-a-clock')),
            'max_age_seconds=3600\n',
        )))
        before = datetime.now(UTC)
        result, _duration = run_check(cfg.checks[0])
        after = datetime.now(UTC)
        self.assertEqual((result.status, result.reason_code), ('ok', 'ready'))
        self.assertEqual(result.observed_at, stamp(observed))
        self.assertTrue(result.observed_at.endswith('Z'))
        self.assertNotIn('token-not-a-clock', result.observed_at)
        recorded = run_once(cfg)[0]
        self.assertEqual(recorded['observed_at'], stamp(observed))
        row = read_history(cfg.journal_path, check_id='adapter')['intervals'][0]
        self.assertEqual(row['observed_at'], stamp(observed))
        self.assertEqual(row['detail'], 'token-not-a-clock')
        collected = parse_stamp(row['last_checked_at'])
        self.assertGreaterEqual(collected, before - timedelta(seconds=2))
        self.assertLessEqual(collected, after + timedelta(seconds=5))
        self.assertNotEqual(row['observed_at'], row['last_checked_at'])
        with Journal(cfg) as journal:
            version = journal.conn.execute(
                "SELECT value FROM metadata WHERE key='schema_version'"
            ).fetchone()[0]
        self.assertEqual(version, '5')
        self.assertEqual(SCHEMA_VERSION, '5')

    def test_plain_checks_keep_null_clock_and_ignore_adapter_field(self):
        disk = self.disk_spec()
        cfg = self.config(disk)
        with Journal(cfg) as journal:
            journal.record(disk, ProbeResult('ok', 'space_ok', 'free'), NOW, 4)
            row = journal.conn.execute('SELECT observed_at, last_checked_at FROM intervals').fetchone()
        self.assertIsNone(row['observed_at'])
        self.assertEqual(row['last_checked_at'], stamp(NOW))
        command = load_config(self.write_cfg(self.cmd(
            self.adapter(probe(observed_at='not-a-time', detail='still-ok')),
        )))
        result, _duration = run_check(command.checks[0])
        self.assertEqual((result.status, result.reason_code, result.observed_at), ('ok', 'ready', None))
        run_once(command)
        stored = read_history(command.journal_path, check_id='adapter')['intervals'][0]
        self.assertIsNone(stored['observed_at'])
        self.assertEqual(stored['status'], 'ok')

    def test_redaction_and_slow_response_keep_source_clock(self):
        secret = 'synth-secret-value'
        os.environ['WD_SOURCECLOCK_SECRET'] = secret
        self.addCleanup(lambda: os.environ.pop('WD_SOURCECLOCK_SECRET', None))
        observed = stamp(datetime.now(UTC) - timedelta(seconds=3))
        slow = self.adapter(
            'import time\ntime.sleep(0.05)\n'
            + 'print(' + repr(json.dumps(probe(observed_at=observed, detail='leak ' + secret))) + ')\n',
            name='slow.py',
        )
        cfg = load_config(self.write_cfg(self.cmd(
            slow, 'max_age_seconds=30\nenv=["WD_SOURCECLOCK_SECRET"]\nwarn_after_ms=1\n',
        )))
        result, took = run_check(cfg.checks[0])
        self.assertGreaterEqual(took, 1)
        self.assertEqual((result.status, result.reason_code), ('warn', 'slow_response'))
        self.assertEqual(result.observed_at, observed)
        self.assertNotIn(secret, result.detail)
        self.assertIn('[REDACTED]', result.detail)
        run_once(cfg)
        row = read_history(cfg.journal_path, check_id='adapter')['intervals'][0]
        self.assertEqual(row['observed_at'], observed)
        self.assertNotIn(secret, row['detail'])

    def test_interval_merge_replaces_source_clock(self):
        spec = self.command_spec(30)
        cfg = self.config(spec)
        first = stamp(NOW - timedelta(seconds=8))
        second = stamp(NOW - timedelta(seconds=2))
        with Journal(cfg) as journal:
            journal.record(spec, ProbeResult('ok', 'ready', 'one', observed_at=first), NOW, 4)
            journal.record(
                spec, ProbeResult('ok', 'ready', 'two', observed_at=second),
                NOW + timedelta(seconds=10), 5,
            )
            rows = journal.conn.execute('SELECT samples_count, observed_at, last_checked_at, detail FROM intervals').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['samples_count'], 2)
        self.assertEqual(rows[0]['observed_at'], second)
        self.assertNotEqual(rows[0]['observed_at'], first)
        self.assertEqual(rows[0]['last_checked_at'], stamp(NOW + timedelta(seconds=10)))
        self.assertEqual(rows[0]['detail'], 'two')

    def test_reader_marks_aged_ok_and_warn_stale_without_hiding_confirmed_errors(self):
        spec = self.command_spec(30)
        cfg = self.config(spec)
        observed = stamp(NOW - timedelta(seconds=31))
        collected = NOW - timedelta(seconds=5)
        with Journal(cfg) as journal:
            journal.record(
                # A success cannot bypass age checks by choosing a reserved reason.
                spec, ProbeResult('ok', 'config_disabled', 'live', observed_at=observed), collected, 4,
            )
        item = self.snapshot_item(cfg, NOW)
        self.assertEqual(item['observation_state'], 'stale')
        self.assertEqual(item['last_result']['status'], 'ok')
        self.assertEqual(item['last_result']['observed_at'], observed)
        compact = self.compact_item(cfg, NOW)
        self.assertEqual(compact['observation_state'], 'stale')
        self.assertIsNone(compact['status'])
        self.assertEqual(compact['last_checked_at'], stamp(collected))

        warn_spec = self.command_spec(30, definition='warn-def')
        warn_cfg = self.config(warn_spec, self.root / 'warn.sqlite3')
        with Journal(warn_cfg) as journal:
            journal.record(
                warn_spec, ProbeResult('warn', 'slow_response', 'live', observed_at=observed),
                collected, 40,
            )
        warn_item = self.snapshot_item(warn_cfg, NOW)
        self.assertEqual(warn_item['observation_state'], 'stale')
        self.assertIsNone(self.compact_item(warn_cfg, NOW)['status'])

        confirmed = (
            ('fail', 'result_stale'),
            ('unknown', 'observed_at_invalid'),
            ('unknown', 'observed_at_future'),
            ('unknown', 'observed_at_missing'),
        )
        for index, (status, reason) in enumerate(confirmed):
            with self.subTest(reason=reason):
                path = self.root / f'err-{index}.sqlite3'
                err_spec = self.command_spec(30, definition=f'err-{index}')
                err_cfg = self.config(err_spec, path)
                clock = observed if reason != 'observed_at_missing' else None
                if reason == 'observed_at_invalid':
                    clock = None
                with Journal(err_cfg) as journal:
                    journal.record(
                        err_spec, ProbeResult(status, reason, 'confirmed', observed_at=clock),
                        NOW, 4,
                    )
                found = self.snapshot_item(err_cfg, NOW)
                self.assertEqual(found['observation_state'], 'fresh')
                self.assertEqual(found['last_result']['status'], status)
                self.assertEqual(found['last_result']['reason_code'], reason)
                short = self.compact_item(err_cfg, NOW)
                self.assertEqual(short['observation_state'], 'fresh')
                self.assertEqual(short['status'], status)

    def test_source_age_boundary_clock_invalid_and_check_exit(self):
        spec = self.command_spec(12)
        cfg = self.config(spec)
        exact = stamp(NOW - timedelta(seconds=12))
        over = stamp(NOW - timedelta(seconds=12, microseconds=1))
        with Journal(cfg) as journal:
            journal.record(spec, ProbeResult('ok', 'ready', 'edge', observed_at=exact), NOW, 4)
        self.assertEqual(self.snapshot_item(cfg, NOW)['observation_state'], 'fresh')
        self.assertEqual(self.compact_item(cfg, NOW)['status'], 'ok')
        with Journal(cfg) as journal:
            journal.record(
                spec, ProbeResult('fail', 'down', 'split'), NOW + timedelta(seconds=1), 4,
            )
            journal.record(
                spec, ProbeResult('ok', 'ready', 'over', observed_at=over),
                NOW + timedelta(seconds=2), 4,
            )
        self.assertEqual(self.snapshot_item(cfg, NOW + timedelta(seconds=2))['observation_state'], 'stale')

        bad_path = self.root / 'bad.sqlite3'
        bad_cfg = self.config(spec, bad_path)
        with Journal(bad_cfg) as journal:
            journal.record(spec, ProbeResult('ok', 'ready', 'live', observed_at=stamp(NOW)), NOW, 4)
        conn = sqlite3.connect(bad_path)
        try:
            conn.execute("UPDATE intervals SET observed_at='not-a-stamp'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.snapshot_item(bad_cfg, NOW)['observation_state'], 'clock_invalid')
        self.assertIsNone(self.compact_item(bad_cfg, NOW)['status'])

        future_path = self.root / 'future.sqlite3'
        future_cfg = self.config(spec, future_path)
        with Journal(future_cfg) as journal:
            journal.record(
                spec,
                ProbeResult('ok', 'ready', 'live', observed_at=stamp(NOW + timedelta(seconds=400))),
                NOW, 4,
            )
        self.assertEqual(self.snapshot_item(future_cfg, NOW)['observation_state'], 'clock_invalid')

        kept = apply_command_freshness(
            ProbeResult('ok', 'ready', 'live'),
            {'observed_at': (NOW - timedelta(seconds=12)).timestamp()},
            12, now=NOW,
        )
        self.assertEqual((kept.status, kept.reason_code), ('ok', 'ready'))
        self.assertEqual(kept.observed_at, stamp(NOW - timedelta(seconds=12)))
        stale = apply_command_freshness(
            ProbeResult('ok', 'ready', 'live'),
            {'observed_at': (NOW - timedelta(seconds=12, microseconds=1)).timestamp()},
            12, now=NOW,
        )
        self.assertEqual((stale.status, stale.reason_code), ('fail', 'result_stale'))
        self.assertEqual(stale.observed_at, stamp(NOW - timedelta(seconds=12, microseconds=1)))

    def test_old_schema5_is_readonly_until_writer_adds_nullable_column(self):
        spec = self.command_spec(30)
        cfg = self.config(spec)
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(OLD_SCHEMA5)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','sourceclock')")
            conn.execute(
                '''INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,
                   first_checked_at,last_checked_at,samples_count,duration_ms)
                   VALUES ('adapter','cmd-def','ok','ready','legacy',?,?,1,4)''',
                (stamp(NOW), stamp(NOW)),
            )
            conn.commit()
        finally:
            conn.close()
        before = self.db.read_bytes()
        item = self.snapshot_item(cfg, NOW)
        history = read_history(self.db, check_id='adapter')
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(item['observation_state'], 'stale')
        self.assertEqual(item['last_result']['status'], 'ok')
        self.assertIsNone(item['last_result']['observed_at'])
        self.assertIsNone(history['intervals'][0]['observed_at'])
        self.assertIsNone(self.compact_item(cfg, NOW)['status'])
        with Journal(cfg) as journal:
            version = journal.conn.execute(
                "SELECT value FROM metadata WHERE key='schema_version'"
            ).fetchone()[0]
            columns = {row[1] for row in journal.conn.execute('PRAGMA table_info(intervals)')}
            view_cols = {row[1] for row in journal.conn.execute('PRAGMA table_info(wd_latest_v1)')}
            stored = journal.conn.execute('SELECT status, observed_at FROM intervals').fetchone()
        self.assertEqual(version, '5')
        self.assertIn('observed_at', columns)
        self.assertIn('observed_at', view_cols)
        self.assertEqual(stored['status'], 'ok')
        self.assertIsNone(stored['observed_at'])

    def test_fresh_fail_stays_visible_and_missing_source_is_not_ok(self):
        spec = self.command_spec(30)
        cfg = self.config(spec)
        observed = stamp(NOW - timedelta(seconds=90))
        with Journal(cfg) as journal:
            journal.record(
                spec, ProbeResult('fail', 'source_down', 'down', observed_at=observed), NOW, 4,
            )
        item = self.snapshot_item(cfg, NOW)
        self.assertEqual(item['observation_state'], 'fresh')
        self.assertEqual(item['last_result']['status'], 'fail')
        self.assertEqual(self.compact_item(cfg, NOW)['status'], 'fail')
        missing, _cfg = run_check(load_config(self.write_cfg(self.cmd(
            self.adapter(probe()), 'max_age_seconds=30\n',
        ))).checks[0])
        self.assertEqual((missing.status, missing.reason_code, missing.observed_at),
                         ('unknown', 'observed_at_missing', None))


if __name__ == '__main__':
    unittest.main()
