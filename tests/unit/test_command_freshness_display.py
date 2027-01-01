"""Role-age: source clock, clocks, secrets, schema-5 A-B-A, Visual frames."""
from datetime import datetime, timedelta, timezone
import json, os, sqlite3, sys, tempfile, unittest
from pathlib import Path
from watch_dog.config import CheckSpec, Config, load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import compact_snapshot, read_history, read_snapshot
from watch_dog.runner import run_once
from watch_dog.visual import Board, line_colors

TZ, NOW = timezone.utc, datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
V5 = (
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
    "CREATE TABLE intervals(id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,"
    "status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL, first_checked_at TEXT NOT NULL,"
    "last_checked_at TEXT NOT NULL, samples_count INTEGER NOT NULL, duration_ms INTEGER, duration_min_ms INTEGER,"
    "duration_max_ms INTEGER, duration_sum_ms INTEGER, duration_min_at TEXT, duration_max_at TEXT,"
    "max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL);"
    "CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;"
    "CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=("
    "SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);"
)
def spec(definition='cmd-a', max_age=30):
    return CheckSpec('adapter', 'command', True, 5, None, definition,
                     {'argv': [sys.executable, '-c', 'pass'], 'cwd': '.', 'max_age_seconds': max_age})
def cfg_for(path, checks):
    return Config('roleage', path, 60, 120, tuple(checks))
def frames(config, now, opened=False):
    board = Board(config); board.refresh(now); board.opened = opened; lines = board.lines(24, 120)
    return '\n'.join(lines), [t for line in lines for _s, _e, t in line_colors(line) if t == 'fresh']
def adapter_toml(root, name, payload, extra=''):
    script, path = root / f'{name}.py', root / f'{name}.toml'
    script.write_text('print(' + repr(json.dumps(payload)) + ')\n', encoding='utf-8')
    path.write_text(
        'project_id="roleage"\njournal_path="' + name + '.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
        'timeout_seconds=5\n[[checks]]\nid="adapter"\nkind="command"\n'
        f'argv={json.dumps([sys.executable, "-B", str(script)])}\ncwd="."\nmax_age_seconds=30\n' + extra,
        encoding='utf-8')
    return load_config(path)
def probe(observed, detail='live'):
    return {'kind': 'watch_dog.probe', 'version': 1, 'status': 'ok', 'reason_code': 'ready',
            'detail': detail, 'observed_at': observed}
class SourceFreshnessDisplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.db = self.root / 'journal.sqlite3'

    def snap(self, cfg, now=NOW):
        return read_snapshot(cfg, now)['checks'][0], compact_snapshot(cfg, now)['checks'][0]

    def test_json_clocks_sqlite_alias_and_core_age_gates(self):
        observed = stamp(datetime.now(TZ) - timedelta(seconds=4))
        cfg = adapter_toml(self.root, 'once', probe(observed))
        recorded = run_once(cfg)[0]; row = read_history(cfg.journal_path, check_id='adapter')['intervals'][0]
        self.assertEqual((recorded['status'], recorded['observed_at'], row['observed_at']), ('ok', observed, observed))
        self.assertEqual((recorded['collected_at'], row['collected_at']), (row['last_checked_at'], row['last_checked_at']))
        self.assertNotEqual(row['observed_at'], row['last_checked_at'])
        old = run_once(adapter_toml(self.root, 'old', probe(stamp(datetime.now(TZ) - timedelta(hours=2)))))[0]
        fut = run_once(adapter_toml(self.root, 'fut', probe((datetime.now(TZ) + timedelta(hours=1)).timestamp())))[0]
        self.assertEqual((old['status'], old['reason_code'], fut['status'], fut['reason_code']),
                         ('fail', 'result_stale', 'unknown', 'observed_at_future'))

    def test_old_source_fresh_core_is_not_green(self):
        check = spec(); cfg = cfg_for(self.db, [check])
        with Journal(cfg) as journal:
            journal.record(check, ProbeResult('ok', 'ready', 'live', observed_at=stamp(NOW - timedelta(seconds=90))), NOW - timedelta(seconds=5), 4)
        item, compact = self.snap(cfg); listed, greens = frames(cfg, NOW); detail, _ = frames(cfg, NOW, True)
        self.assertEqual((item['observation_state'], item['last_result']['status'], compact['status']), ('stale', 'ok', None))
        self.assertIn('stale', listed); self.assertEqual(greens, []); self.assertNotRegex(listed + detail, r'\bfresh\b')
        self.assertIn('stale', detail)

    def test_future_source_and_clock_jump(self):
        check = spec(); cfg = cfg_for(self.db, [check])
        with Journal(cfg) as journal:
            journal.record(check, ProbeResult('ok', 'ready', 'live', observed_at=stamp(NOW + timedelta(seconds=8))), NOW, 4)
        item, compact = self.snap(cfg); listed, greens = frames(cfg, NOW); detail, _ = frames(cfg, NOW, True)
        self.assertEqual((item['observation_state'], compact['status']), ('clock_invalid', None))
        self.assertIn('clock_invalid', detail); self.assertEqual(greens, []); self.assertNotRegex(listed + detail, r'\bfresh\b')
        self.assertEqual(self.snap(cfg, NOW - timedelta(seconds=400))[0]['observation_state'], 'clock_invalid')
        later = cfg_for(self.root / 'later.sqlite3', [check])
        with Journal(later) as journal:
            journal.record(check, ProbeResult('ok', 'ready', 'live', observed_at=stamp(NOW - timedelta(seconds=4))), NOW, 4)
        aged, compact_aged = self.snap(later, NOW + timedelta(seconds=40))
        self.assertEqual((aged['observation_state'], compact_aged['status']), ('stale', None))

    def test_secrets_stay_out_of_compact_and_visual_panel(self):
        secret = 'synth-roleage-secret'
        os.environ['WD_ROLEAGE_SECRET'] = secret
        self.addCleanup(lambda: os.environ.pop('WD_ROLEAGE_SECRET', None))
        cfg = adapter_toml(self.root, 'secret', probe(stamp(datetime.now(TZ) - timedelta(seconds=3)), 'leak ' + secret),
                           'env=["WD_ROLEAGE_SECRET"]\n')
        run_once(cfg); now = datetime.now(TZ)
        compact, listed, detail = json.dumps(compact_snapshot(cfg)), frames(cfg, now)[0], frames(cfg, now, True)[0]
        self.assertEqual(read_snapshot(cfg, now)['checks'][0]['last_result']['status'], 'ok')
        self.assertNotIn(secret, compact + listed + detail); self.assertIn('[REDACTED]', detail)

    def test_v5_aba_upgrade_keeps_source_clock_truth(self):
        check_a, check_b = spec('cmd-a', 30), spec('cmd-b', 45)
        conn = sqlite3.connect(self.db)
        try:
            conn.executescript(V5)
            conn.execute("INSERT INTO metadata VALUES ('schema_version','5'),('project_id','roleage')")
            for ident, definition, status, reason, detail, at in (
                (1, 'cmd-a', 'ok', 'ready', 'first-a', NOW), (2, 'cmd-b', 'fail', 'down', 'mid-b', NOW - timedelta(hours=2)),
            ):
                moment = stamp(at)
                conn.execute('INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,1,4)',
                             (ident, 'adapter', definition, status, reason, detail, moment, moment))
            conn.commit()
        finally:
            conn.close()
        before, cfg_a = self.db.read_bytes(), cfg_for(self.db, [check_a])
        item, compact = self.snap(cfg_a)
        self.assertEqual((self.db.read_bytes(), item['observation_state'], compact['status']), (before, 'stale', None))
        with Journal(cfg_a) as journal:
            self.assertIn('observed_at', {row[1] for row in journal.conn.execute('PRAGMA table_info(wd_latest_v1)')})
            journal.record(check_a, ProbeResult('ok', 'ready', 'live-a', observed_at=stamp(NOW - timedelta(seconds=3))), NOW, 4)
        fresh, compact_fresh = self.snap(cfg_a)
        self.assertEqual((fresh['observation_state'], compact_fresh['status']), ('fresh', 'ok'))
        with Journal(cfg_for(self.db, [check_b])) as journal:
            journal.record(check_b, ProbeResult('fail', 'down', 'now-b'), NOW + timedelta(seconds=6), 4)
        back, compact_back = self.snap(cfg_a, NOW + timedelta(seconds=8))
        listed, greens = frames(cfg_a, NOW + timedelta(seconds=8)); detail, _ = frames(cfg_a, NOW + timedelta(seconds=8), True)
        self.assertIn(back['observation_state'], ('stale', 'missing')); self.assertIsNone(compact_back['status'])
        self.assertNotRegex(listed + detail, r'\bfresh\b'); self.assertEqual(greens, [])
        with Journal(cfg_a) as journal:
            journal.record(check_a, ProbeResult('ok', 'ready', 'return-a', observed_at=stamp(NOW + timedelta(seconds=9))), NOW + timedelta(seconds=10), 4)
        restored, compact_ok = self.snap(cfg_a, NOW + timedelta(seconds=10))
        self.assertEqual((restored['observation_state'], compact_ok['status']), ('fresh', 'ok'))
