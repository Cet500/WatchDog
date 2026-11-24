import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
BASE = datetime(2026, 11, 12, 10, tzinfo=UTC)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('watch_dog'), 'WatchDog core is not implemented')
        from watch_dog.config import load_config
        self.load = load_config
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, extra='', checks=None):
        p = self.root / 'watch.toml'
        p.write_text('project_id="demo"\njournal_path="history.db"\ninterval_seconds=300\ngap_seconds=600\n'
                     + extra + (checks or '\n[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1:1"\n'), encoding='utf-8')
        return self.load(p)

    def test_config_paths_and_definition(self):
        cfg = self.config()
        self.assertEqual(cfg.journal_path, self.root / 'history.db')
        a = cfg.checks[0].definition_id
        b = self.config(checks='\n[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1:2"\n').checks[0].definition_id
        self.assertNotEqual(a, b)

    def test_bad_config_rejected_without_secret_in_error(self):
        from watch_dog.config import ConfigError
        cases = ['interval_seconds=0', 'timeout_seconds=nan', 'gap_seconds=1']
        for line in cases:
            p = self.root / 'bad.toml'
            p.write_text('project_id="demo"\n' + line, encoding='utf-8')
            with self.subTest(line=line), self.assertRaises(ConfigError):
                self.load(p)
        with self.assertRaises(ConfigError):
            self.config(checks='\n[[checks]]\nid="x"\nkind="disk"\n[[checks]]\nid="x"\nkind="disk"\n')

    def test_unknown_fields_and_missing_secret_rejected(self):
        from watch_dog.config import ConfigError
        with self.assertRaises(ConfigError):
            self.config(extra='intervall_seconds=4\n')
        with self.assertRaises(ConfigError):
            self.config(checks='\n[[checks]]\nid="x"\nkind="http"\nurl="http://localhost"\npassword_env="WD_TEST_MISSING_SECRET_834"\n')
        cfg = self.config(checks='\n[[checks]]\nid="off"\nkind="mysql"\nenabled=false\npassword_env="WD_TEST_MISSING_SECRET_834"\n')
        self.assertFalse(cfg.checks[0].enabled)

    def journal(self, cfg):
        from watch_dog.journal import Journal
        j = Journal(cfg)
        self.addCleanup(j.close)
        return j

    def test_thousand_successes_merge_and_detail_latency_do_not_split(self):
        from watch_dog.model import ProbeResult
        cfg = self.config(extra='')
        j = self.journal(cfg)
        for n in range(1000):
            j.record(cfg.checks[0], ProbeResult('ok', 'reachable', f'latency {n}'), BASE + timedelta(seconds=n), n)
        rows = j.conn.execute('SELECT * FROM intervals').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['samples_count'], 1000)
        self.assertEqual(rows[0]['duration_ms'], 999)
        self.assertEqual(rows[0]['duration_min_ms'], 0)
        self.assertEqual(rows[0]['duration_max_ms'], 999)
        self.assertEqual(rows[0]['duration_sum_ms'], sum(range(1000)))
        self.assertEqual(rows[0]['duration_min_at'], rows[0]['first_checked_at'])
        self.assertEqual(rows[0]['duration_max_at'], rows[0]['last_checked_at'])
        self.assertEqual(rows[0]['max_gap_ms'], 1000)
        self.assertEqual(rows[0]['clock_reversed'], 0)

    def test_equal_extrema_keep_the_first_observation_time(self):
        from watch_dog.model import ProbeResult, stamp
        from watch_dog.reader import read_history
        cfg = self.config()
        j = self.journal(cfg)
        result = ProbeResult('ok', 'up', '')
        for offset, duration in ((0, 5), (10, 5), (20, 3), (30, 3), (40, 9), (50, 9)):
            j.record(cfg.checks[0], result, BASE + timedelta(seconds=offset), duration)
        row = j.conn.execute('SELECT * FROM intervals').fetchone()
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0], 1)
        self.assertEqual(row['duration_ms'], 9)
        self.assertEqual(row['duration_min_ms'], 3)
        self.assertEqual(row['duration_max_ms'], 9)
        self.assertEqual(row['duration_sum_ms'], 34)
        self.assertEqual(row['samples_count'], 6)
        history = read_history(cfg.journal_path)
        item = history['intervals'][0]
        self.assertEqual(item['duration_min_at'], stamp(BASE + timedelta(seconds=20)))
        self.assertEqual(item['duration_max_at'], stamp(BASE + timedelta(seconds=40)))
        self.assertEqual(item['duration_avg_ms'], 34 / 6)
        columns = {info[1] for info in j.conn.execute('PRAGMA table_info(intervals)')}
        self.assertNotIn('duration_avg_ms', columns)

    def test_old_journal_keeps_unknown_duration_facts(self):
        from watch_dog.config import CheckSpec, Config
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult, stamp
        from watch_dog.reader import read_history
        path = self.root / 'old.db'
        conn = sqlite3.connect(path)
        try:
            conn.executescript('''
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE intervals(
                 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
                 status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL,
                 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
                 samples_count INTEGER NOT NULL, duration_ms INTEGER);
                CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,
                 PRIMARY KEY(source_id,row_id));
                CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
                CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
                 SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
            ''')
            conn.execute("INSERT INTO metadata VALUES ('schema_version','1'),('project_id','demo')")
            first = stamp(BASE)
            conn.execute('''INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms)
                VALUES ('web','legacy-def','ok','up','',?, ?,3,40)''', (first, first))
            conn.commit()
        finally:
            conn.close()
        before = path.read_bytes()
        history = read_history(path)
        self.assertEqual(path.read_bytes(), before)
        old = history['intervals'][0]
        self.assertEqual(old['duration_ms'], 40)
        self.assertEqual(old['samples_count'], 3)
        self.assertIsNone(old['duration_min_ms'])
        self.assertIsNone(old['duration_max_ms'])
        self.assertIsNone(old['duration_sum_ms'])
        self.assertIsNone(old['duration_min_at'])
        self.assertIsNone(old['duration_max_at'])
        self.assertIsNone(old['duration_avg_ms'])
        spec = CheckSpec('web', 'http', True, 5, None, 'legacy-def', {})
        cfg = Config('demo', path, 300, 600, (spec,))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        self.assertEqual(journal.conn.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0], '5')
        journal.record(spec, ProbeResult('ok', 'up', ''), BASE + timedelta(seconds=30), 7)
        kept = journal.conn.execute('SELECT * FROM intervals').fetchone()
        self.assertEqual(kept['samples_count'], 4)
        self.assertEqual(kept['duration_ms'], 7)
        self.assertIsNone(kept['duration_min_ms'])
        self.assertIsNone(kept['duration_sum_ms'])
        self.assertIsNone(kept['max_gap_ms'])
        self.assertIsNone(kept['clock_reversed'])
        journal.record(spec, ProbeResult('fail', 'down', ''), BASE + timedelta(seconds=60), 8)
        rows = journal.conn.execute('SELECT * FROM intervals ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]['duration_max_ms'])
        self.assertEqual(rows[1]['duration_min_ms'], 8)
        self.assertEqual(rows[1]['duration_max_ms'], 8)
        self.assertEqual(rows[1]['duration_sum_ms'], 8)
        self.assertEqual(rows[1]['samples_count'], 1)
        self.assertEqual(journal.conn.execute('SELECT duration_min_ms FROM wd_intervals_v1 WHERE id=?', (rows[1]['id'],)).fetchone()[0], 8)

    def test_opening_gap_survives_split_and_backwards_clock_is_not_a_delay(self):
        from watch_dog.model import ProbeResult
        from watch_dog.reader import read_history
        cfg = self.config()
        j = self.journal(cfg)
        result = ProbeResult('ok', 'up', '')
        j.record(cfg.checks[0], result, BASE, 1)
        self.assertIsNone(j.conn.execute('SELECT max_gap_ms,clock_reversed FROM intervals').fetchone()['max_gap_ms'])
        j.record(cfg.checks[0], result, BASE + timedelta(seconds=300), 1)
        j.record(cfg.checks[0], result, BASE + timedelta(seconds=1300), 1)
        j.record(cfg.checks[0], result, BASE + timedelta(seconds=1400), 1)
        rows = j.conn.execute('SELECT * FROM intervals ORDER BY id').fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['max_gap_ms'], 300_000)
        self.assertEqual(rows[1]['max_gap_ms'], 1_000_000)
        self.assertEqual(rows[1]['samples_count'], 2)
        self.assertEqual(rows[1]['schedule_interval_seconds'], 300)
        opened = next(item for item in read_history(cfg.journal_path)['intervals'] if item['id'] == rows[1]['id'])
        self.assertEqual(opened['gap_deviation'], (1000 - 300) / 300)
        j.record(cfg.checks[0], result, BASE + timedelta(seconds=1390), 1)
        rows = j.conn.execute('SELECT * FROM intervals ORDER BY id').fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]['max_gap_ms'], 1_000_000)
        self.assertIsNone(rows[2]['max_gap_ms'])
        self.assertEqual(rows[2]['clock_reversed'], 1)
        self.assertIsNone(read_history(cfg.journal_path)['intervals'][0]['gap_deviation'])
        j.close()
        changed = self.root / 'period.toml'
        changed.write_text('project_id="demo"\njournal_path="history.db"\ninterval_seconds=60\ngap_seconds=600\n'
                           '[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1:1"\n', encoding='utf-8')
        cfg2 = self.load(changed)
        j2 = self.journal(cfg2)
        j2.record(cfg2.checks[0], result, BASE + timedelta(seconds=1500), 1)
        latest = j2.conn.execute('SELECT * FROM intervals ORDER BY id DESC LIMIT 1').fetchone()
        self.assertEqual(latest['schedule_interval_seconds'], 60)
        self.assertEqual(latest['max_gap_ms'], 110_000)
        self.assertNotEqual(latest['definition_id'], rows[0]['definition_id'])

    def test_state_reason_gap_and_midnight_split(self):
        from watch_dog.model import ProbeResult
        cfg = self.config()
        j = self.journal(cfg)
        for seconds, status, reason in [(0,'ok','up'), (300,'warn','slow'), (600,'fail','timeout'), (900,'fail','timeout'), (1200,'fail','auth'), (1801,'fail','auth')]:
            j.record(cfg.checks[0], ProbeResult(status,reason,''), BASE+timedelta(seconds=seconds),1)
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0], 5)
        late = datetime(2026,11,12,23,59,tzinfo=UTC)
        j.record(cfg.checks[0],ProbeResult('ok','up',''),late,1)
        j.record(cfg.checks[0],ProbeResult('ok','up',''),late+timedelta(minutes=2),1)
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0],7)

    def test_restart_gap_boundary_and_backwards_clock(self):
        from watch_dog.model import ProbeResult
        cfg=self.config(); j=self.journal(cfg); r=ProbeResult('fail','timeout','')
        j.record(cfg.checks[0],r,BASE,1); j.close()
        j=self.journal(cfg)
        j.record(cfg.checks[0],r,BASE+timedelta(seconds=600),1)
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0],1)
        j.record(cfg.checks[0],r,BASE+timedelta(seconds=599),1)
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0],2)
        self.assertEqual(j.conn.execute('PRAGMA integrity_check').fetchone()[0],'ok')

    def test_reader_freshness_is_per_check_and_readonly(self):
        from watch_dog.model import ProbeResult
        from watch_dog.reader import read_snapshot, read_history
        cfg=self.config(checks='\n[[checks]]\nid="old"\nkind="disk"\n[[checks]]\nid="new"\nkind="disk"\n')
        j=self.journal(cfg)
        j.record(cfg.checks[0],ProbeResult('ok','up',''),BASE,1)
        j.record(cfg.checks[1],ProbeResult('fail','full',''),BASE+timedelta(hours=1),1)
        snapshot=read_snapshot(cfg,BASE+timedelta(hours=1))
        self.assertEqual([c['observation_state'] for c in snapshot['checks']],['stale','fresh'])
        self.assertEqual(snapshot['checks'][1]['last_result']['status'],'fail')
        j.close(); before=cfg.journal_path.read_bytes()
        self.assertEqual(len(read_history(cfg.journal_path)['intervals']),2)
        self.assertEqual(before,cfg.journal_path.read_bytes())
        json.dumps(snapshot,allow_nan=False)

    def test_disabled_interval_is_not_a_measurement(self):
        from watch_dog.model import ProbeResult
        from watch_dog.reader import read_snapshot
        cfg = self.config(checks='\n[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1:1"\nenabled=false\n')
        j = self.journal(cfg)
        self.assertEqual(read_snapshot(cfg, BASE)['checks'][0]['observation_state'], 'missing')
        result = ProbeResult('disabled', 'config_disabled', '')
        j.record(cfg.checks[0], result, BASE, None)
        j.record(cfg.checks[0], result, BASE + timedelta(minutes=5), None)
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0], 1)
        row = j.conn.execute('SELECT * FROM intervals').fetchone()
        self.assertEqual(row['status'], 'disabled')
        self.assertEqual(row['reason_code'], 'config_disabled')
        self.assertEqual(row['samples_count'], 0)
        self.assertIsNone(row['duration_ms'])
        self.assertIsNone(row['duration_min_ms'])
        self.assertIsNone(row['duration_sum_ms'])
        self.assertEqual(row['max_gap_ms'], 300_000)
        snapshot = read_snapshot(cfg, BASE + timedelta(minutes=5))
        self.assertEqual(snapshot['checks'][0]['observation_state'], 'disabled')
        self.assertEqual(snapshot['checks'][0]['last_result']['status'], 'disabled')
        j.record(cfg.checks[0], result, datetime(2026, 11, 13, 0, 1, tzinfo=UTC), None)
        self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0], 2)
        enabled = self.config(checks='\n[[checks]]\nid="web"\nkind="http"\nurl="http://127.0.0.1:1"\n')
        j.record(enabled.checks[0], ProbeResult('fail', 'connection_error', ''), datetime(2026, 11, 13, 0, 2, tzinfo=UTC), 4)
        rows = j.conn.execute('SELECT status,samples_count,duration_ms FROM intervals ORDER BY id').fetchall()
        self.assertEqual([tuple(item) for item in rows], [('disabled', 0, None), ('disabled', 0, None), ('fail', 1, 4)])

    def test_old_fail_is_not_relabeled_and_unknown_is_distinct(self):
        from watch_dog.config import CheckSpec, Config
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult, stamp
        from watch_dog.reader import read_snapshot
        path = self.root / 'legacy-fail.db'
        conn = sqlite3.connect(path)
        try:
            conn.executescript('''
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE intervals(
                 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
                 status TEXT NOT NULL CHECK(status IN ('ok','warn','fail')),
                 reason_code TEXT NOT NULL, detail TEXT NOT NULL,
                 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
                 samples_count INTEGER NOT NULL, duration_ms INTEGER);
                CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL, raw_json TEXT NOT NULL,
                 PRIMARY KEY(source_id,row_id));
                CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
            ''')
            moment = stamp(BASE)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','1'),('project_id','demo')")
            conn.execute('''INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms)
                VALUES ('old','old-def','fail','timeout','historical',?,?,1,40)''', (moment, moment))
            conn.commit()
        finally:
            conn.close()
        spec = CheckSpec('old', 'http', True, 5, None, 'old-def', {})
        quiet = CheckSpec('quiet', 'http', True, 5, None, 'quiet-def', {})
        off = CheckSpec('off', 'http', False, 5, None, 'off-def', {})
        lost = CheckSpec('lost', 'http', True, 5, None, 'lost-def', {})
        cfg = Config('demo', path, 300, 600, (spec, quiet, off, lost))
        journal = Journal(cfg)
        self.addCleanup(journal.close)
        kept = journal.conn.execute("SELECT status,reason_code FROM intervals WHERE check_id='old'").fetchone()
        self.assertEqual(tuple(kept), ('fail', 'timeout'))
        journal.record(off, ProbeResult('disabled', 'config_disabled', ''), BASE, None)
        journal.record(lost, ProbeResult('unknown', 'adapter_timeout', 'no result'), BASE, 400)
        snapshot = read_snapshot(cfg, BASE)
        found = {item['check_id']: item for item in snapshot['checks']}
        self.assertEqual(found['old']['last_result']['status'], 'fail')
        self.assertEqual(found['quiet']['observation_state'], 'missing')
        self.assertIsNone(found['quiet']['last_result'])
        self.assertEqual(found['off']['observation_state'], 'disabled')
        self.assertEqual(found['lost']['last_result']['status'], 'unknown')
        self.assertEqual(found['lost']['last_result']['samples_count'], 1)
        self.assertEqual(found['lost']['last_result']['duration_ms'], 400)
        self.assertNotEqual(found['lost']['observation_state'], 'missing')
        self.assertNotEqual(found['lost']['last_result']['status'], 'disabled')

    def test_shutdown_gap_keeps_old_results_and_a_separate_early_fail(self):
        from watch_dog.model import ProbeResult
        from watch_dog.reader import read_history
        from watch_dog.visual import duration_lines, format_history

        paused = datetime(2026, 11, 24, 11, 7, 27, tzinfo=UTC)
        failed = datetime(2026, 11, 24, 12, 57, 31, tzinfo=UTC)
        recovered = datetime(2026, 11, 24, 12, 58, 32, tzinfo=UTC)
        cfg = self.config(checks='''
[[checks]]
id = "steady"
kind = "http"
url = "http://127.0.0.1:1"
[[checks]]
id = "dependent"
kind = "http"
url = "http://127.0.0.1:2"
''')
        steady, dependent = cfg.checks
        journal = self.journal(cfg)
        journal.record(steady, ProbeResult('ok', 'reachable', 'up'), paused, 10)
        journal.record(dependent, ProbeResult('ok', 'reachable', 'up'), paused, 12)
        journal.close()
        journal = self.journal(cfg)
        journal.record(steady, ProbeResult('ok', 'reachable', 'up'), failed, 11)
        journal.record(dependent, ProbeResult('fail', 'dependency_down', 'not ready'), failed, 20)
        journal.record(steady, ProbeResult('ok', 'reachable', 'up'), recovered, 9)
        journal.record(dependent, ProbeResult('ok', 'reachable', 'up'), recovered, 8)
        history = read_history(cfg.journal_path)
        by_check = {}
        for row in history['intervals']:
            by_check.setdefault(row['check_id'], []).append(row)
        steady_rows = list(reversed(by_check['steady']))
        dependent_rows = list(reversed(by_check['dependent']))
        self.assertEqual([row['status'] for row in steady_rows], ['ok', 'ok'])
        self.assertEqual([row['status'] for row in dependent_rows], ['ok', 'fail', 'ok'])
        self.assertEqual(dependent_rows[1]['reason_code'], 'dependency_down')
        self.assertEqual(dependent_rows[1]['max_gap_ms'], 6_604_000)
        self.assertEqual(steady_rows[1]['max_gap_ms'], 6_604_000)
        self.assertEqual(dependent_rows[2]['max_gap_ms'], 61_000)
        stamps = [row['first_checked_at'] for row in history['intervals']]
        self.assertTrue(all('T11:07:27' in stamp or 'T12:57:31' in stamp or 'T12:58:32' in stamp
                            for stamp in stamps))
        fail_line = str(format_history([
            ('11:07:27', 'ok', 'reachable'),
            ('12:57:31', 'fail', 'dependency_down'),
            ('12:58:32', 'ok', 'reachable'),
        ], 1)[1])
        self.assertIn('fail', fail_line)
        self.assertIn('dependency_down', fail_line)
        gap_line = ' '.join(str(line) for line in duration_lines(dependent_rows[1]))
        self.assertIn('gap', gap_line)
        self.assertIn('6604 s', gap_line)
        self.assertNotIn('dependency_down', gap_line)

    def test_missing_disabled_identity_and_schema(self):
        from watch_dog.reader import read_snapshot
        cfg=self.config()
        self.assertEqual(read_snapshot(cfg,BASE)['journal_state'],'missing')
        self.assertFalse(cfg.journal_path.exists())
        j=self.journal(cfg)
        j.conn.execute("UPDATE metadata SET value='other' WHERE key='project_id'"); j.conn.commit()
        self.assertEqual(read_snapshot(cfg,BASE)['journal_state'],'identity_mismatch')
        j.conn.execute("UPDATE metadata SET value='99' WHERE key='schema_version'"); j.conn.commit()
        self.assertEqual(read_snapshot(cfg,BASE)['journal_state'],'unsupported')


if __name__ == '__main__':
    unittest.main()
