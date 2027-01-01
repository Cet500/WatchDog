"""Publish/legacy freshness on synthetic schema 1..5 journals."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from watch_dog.config import CheckSpec, Config
from watch_dog.journal import Journal
from watch_dog.legacy import import_legacy
from watch_dog.model import ProbeResult, stamp
from watch_dog.reader import compact_snapshot, connect_readonly, read_snapshot

UTC = timezone.utc
BASE = datetime(2026, 11, 12, 10, tzinfo=UTC)
NOW = BASE + timedelta(seconds=10)
OK = ProbeResult('ok', 'space_ok', 'live-ok')
FAIL = ProbeResult('fail', 'disk_full', 'foreign-b')
STRIP_ACTIVE = '''
DROP TRIGGER IF EXISTS wd_active_foreign_row;
DROP VIEW IF EXISTS wd_active_latest_v1;
DROP TABLE IF EXISTS active_checks;
DELETE FROM metadata WHERE key='active_registry';
'''
OLD_CORE = '''
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE intervals(
 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
 status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL,
 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
 samples_count INTEGER NOT NULL, duration_ms INTEGER);
CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL,
 raw_json TEXT NOT NULL, PRIMARY KEY(source_id,row_id));
CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
 SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
'''
OLD_SCHEMA5 = '''
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE intervals(
 id INTEGER PRIMARY KEY, check_id TEXT NOT NULL, definition_id TEXT NOT NULL,
 status TEXT NOT NULL, reason_code TEXT NOT NULL, detail TEXT NOT NULL,
 first_checked_at TEXT NOT NULL, last_checked_at TEXT NOT NULL,
 samples_count INTEGER NOT NULL, duration_ms INTEGER,
 duration_min_ms INTEGER, duration_max_ms INTEGER, duration_sum_ms INTEGER,
 duration_min_at TEXT, duration_max_at TEXT,
 max_gap_ms INTEGER, clock_reversed INTEGER, schedule_interval_seconds REAL,
 observed_at TEXT);
CREATE TABLE imports(source_id TEXT NOT NULL, row_id INTEGER NOT NULL, digest TEXT NOT NULL,
 raw_json TEXT NOT NULL, PRIMARY KEY(source_id,row_id));
CREATE VIEW wd_intervals_v1 AS SELECT * FROM intervals;
CREATE VIEW wd_latest_v1 AS SELECT i.* FROM intervals i WHERE id=(
 SELECT MAX(j.id) FROM intervals j WHERE j.check_id=i.check_id AND j.definition_id=i.definition_id);
'''


def spec(name='web', definition='def-a'):
    return CheckSpec(name, 'disk', True, 5, None, definition, {'path': '.'})


def cfg(path, checks):
    return Config('demo', path, 300, 600, tuple(checks))


class RegistryCompatibilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'history.db'
        self.web = spec()
        self.checks = (self.web,)

    def sql(self, script, path=None):
        conn = sqlite3.connect(path or self.path)
        try:
            conn.executescript(script)
            conn.commit()
        finally:
            conn.close()

    def rows(self, query, params=(), path=None):
        conn = connect_readonly(path or self.path)
        try:
            return [dict(row) for row in conn.execute(query, params)]
        finally:
            conn.close()

    def objects(self, path=None):
        names = {row['name'] for row in self.rows('SELECT name FROM sqlite_master', path=path)}
        meta = {row['key'] for row in self.rows('SELECT key FROM metadata', path=path)}
        active = []
        if 'active_checks' in names:
            active = self.rows('SELECT check_id, definition_id, after_id FROM active_checks', path=path)
        return {
            'active_checks': 'active_checks' in names,
            'view': 'wd_active_latest_v1' in names,
            'trigger': 'wd_active_foreign_row' in names,
            'marker': 'active_registry' in meta,
            'rows': active,
        }

    def observe(self, checks=None, now=NOW, path=None):
        config = cfg(path or self.path, checks or self.checks)
        snap = read_snapshot(config, now)
        compact = compact_snapshot(config, now)
        item = snap['checks'][0]
        short = compact['checks'][0]
        return {
            'journal_state': snap['journal_state'],
            'state': item['observation_state'],
            'status': None if item['last_result'] is None else item['last_result']['status'],
            'compact_state': short['observation_state'],
            'compact_status': short['status'],
        }

    def assert_fresh_ok(self, observed, label, path=None):
        self.assertEqual(observed['journal_state'], 'ready', (label, observed, self.objects(path)))
        self.assertEqual(
            (observed['state'], observed['status'], observed['compact_state'], observed['compact_status']),
            ('fresh', 'ok', 'fresh', 'ok'),
            (label, observed, self.objects(path)),
        )

    def assert_stale_ok(self, observed, label, path=None):
        self.assertEqual(observed['journal_state'], 'ready', (label, observed, self.objects(path)))
        self.assertEqual(
            (observed['state'], observed['status'], observed['compact_state'], observed['compact_status']),
            ('stale', 'ok', 'stale', None),
            (label, observed, self.objects(path)),
        )

    def write_ok(self, path=None):
        journal = Journal(cfg(path or self.path, self.checks))
        journal.record(self.web, OK, BASE, 1)
        journal.close()

    def write_legacy(self, service_id='web', name='legacy.db'):
        source = self.root / name
        conn = sqlite3.connect(source)
        try:
            conn.execute(
                'CREATE TABLE service_checks(id INTEGER PRIMARY KEY, service_id TEXT, ok INTEGER, detail TEXT, checked_at TEXT)'
            )
            conn.execute(
                'INSERT INTO service_checks VALUES (1,?,?,?,?)',
                (service_id, 1, 'up', '2026-11-12T10:00:04+00:00'),
            )
            conn.commit()
        finally:
            conn.close()
        return source

    def seed_old(self, version, path, definition='def-a', ident=1, result=OK, at=BASE):
        moment = stamp(at)
        conn = sqlite3.connect(path)
        try:
            conn.executescript(OLD_SCHEMA5 if str(version) == '5' else OLD_CORE)
            conn.execute("INSERT INTO metadata VALUES ('schema_version',?),('project_id','demo')", (str(version),))
            conn.execute(
                'INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (ident, 'web', definition, result.status, result.reason_code, result.detail, moment, moment, 1, 1),
            )
            conn.commit()
        finally:
            conn.close()

    def test_schema5_stripped_ddl_legacy_import_keeps_fresh_ok(self):
        self.write_ok()
        self.sql(STRIP_ACTIVE)
        before_objects = self.objects()
        self.assertEqual(
            (before_objects['active_checks'], before_objects['view'], before_objects['trigger'], before_objects['marker']),
            (False, False, False, False),
        )
        self.assert_fresh_ok(self.observe(), 'before import')
        report = import_legacy(self.write_legacy(), self.path, project_id='demo', source_id='legacy-src')
        self.assertEqual(report['imported'], 1)
        tails = self.rows("SELECT definition_id FROM intervals WHERE definition_id GLOB 'legacy:*'")
        self.assertEqual(len(tails), 1)
        published = self.objects()
        self.assertFalse(published['rows'], published)
        self.assert_fresh_ok(self.observe(), 'after legacy import')

    def test_intact_schema5_legacy_import_keeps_published_ok_fresh(self):
        self.write_ok()
        before = self.objects()
        self.assertTrue(before['rows'])
        self.assert_fresh_ok(self.observe(), 'intact published ok')
        report = import_legacy(self.write_legacy(), self.path, project_id='demo', source_id='legacy-src')
        self.assertEqual(report['imported'], 1)
        self.assertEqual(self.objects()['rows'], before['rows'])
        self.assert_fresh_ok(self.observe(), 'intact schema5 after legacy import')

    def test_explicit_empty_publish_makes_current_ok_stale(self):
        self.write_ok()
        self.assert_fresh_ok(self.observe(), 'published ok')
        Journal(cfg(self.path, ())).close()
        empty = self.objects()
        self.assertTrue(empty['active_checks'])
        self.assertEqual(empty['rows'], [])
        self.assert_stale_ok(self.observe(), 'explicit empty publish')

    def test_manual_legacy_tail_without_writer_keeps_fresh_ok(self):
        self.write_ok()
        self.sql(STRIP_ACTIVE)
        moment = stamp(BASE + timedelta(seconds=4))
        conn = sqlite3.connect(self.path)
        try:
            conn.execute(
                'INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?)',
                ('web', 'legacy:tail', 'ok', 'legacy_ok', 'tail', moment, moment, 1, None),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(self.objects()['active_checks'])
        self.assert_fresh_ok(self.observe(), 'manual legacy tail')

    def test_schemas_1_to_5_without_active_table_keep_fresh_ok(self):
        for version in ('1', '2', '3', '4', '5'):
            with self.subTest(version=version):
                path = self.root / f'schema{version}.db'
                self.seed_old(version, path)
                self.assert_fresh_ok(self.observe(path=path), f'schema {version} current ok', path)

    def test_schemas_1_to_5_legacy_import_keeps_fresh_ok(self):
        source = self.write_legacy()
        for version in ('1', '2', '3', '4', '5'):
            with self.subTest(version=version):
                path = self.root / f'import{version}.db'
                self.seed_old(version, path)
                self.assert_fresh_ok(self.observe(path=path), f'schema {version} before import', path)
                report = import_legacy(source, path, project_id='demo', source_id=f'legacy-{version}')
                self.assertEqual(report['imported'], 1, version)
                self.assert_fresh_ok(self.observe(path=path), f'schema {version} after import', path)

    def test_schemas_1_to_5_later_foreign_row_makes_previous_ok_stale(self):
        for version in ('1', '2', '3', '4', '5'):
            with self.subTest(version=version):
                path = self.root / f'foreign{version}.db'
                self.seed_old(version, path)
                moment = stamp(BASE + timedelta(seconds=3))
                conn = sqlite3.connect(path)
                try:
                    conn.execute(
                        'INSERT INTO intervals(id,check_id,definition_id,status,reason_code,detail,'
                        'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?,?)',
                        (2, 'web', 'def-b', FAIL.status, FAIL.reason_code, FAIL.detail, moment, moment, 1, 1),
                    )
                    conn.commit()
                finally:
                    conn.close()
                self.assert_stale_ok(self.observe(path=path), f'schema {version} later foreign B', path)

    def test_schema5_missing_trigger_foreign_insert_hides_published_ok(self):
        self.write_ok()
        self.sql('DROP TRIGGER IF EXISTS wd_active_foreign_row;')
        self.assertTrue(self.objects()['active_checks'])
        self.assertFalse(self.objects()['trigger'])
        moment = stamp(BASE + timedelta(seconds=3))
        conn = sqlite3.connect(self.path)
        try:
            conn.execute(
                'INSERT INTO intervals(check_id,definition_id,status,reason_code,detail,'
                'first_checked_at,last_checked_at,samples_count,duration_ms) VALUES (?,?,?,?,?,?,?,?,?)',
                ('web', 'def-b', FAIL.status, FAIL.reason_code, FAIL.detail, moment, moment, 1, 1),
            )
            conn.commit()
        finally:
            conn.close()
        self.assert_stale_ok(self.observe(), 'published A after foreign B without trigger')
        with Journal(cfg(self.path, self.checks)) as journal:
            self.assertTrue(self.objects()['trigger'])
            self.assert_stale_ok(self.observe(), 'repaired trigger, no new observation')
            self.assertFalse(journal.conn.execute('SELECT 1 FROM wd_active_latest_v1').fetchone())
            journal.record(self.web, OK, BASE + timedelta(seconds=5), 1)
        self.assert_fresh_ok(self.observe(), 'new result after repair')

    def test_marker_only_removal_keeps_published_ok_fresh(self):
        self.write_ok()
        self.sql("DELETE FROM metadata WHERE key='active_registry';")
        kept = self.objects()
        self.assertTrue(kept['active_checks'])
        self.assertFalse(kept['marker'])
        self.assert_fresh_ok(self.observe(), 'marker removed, table kept')

    def test_empty_active_table_without_marker_is_not_an_explicit_removal(self):
        self.write_ok()
        self.sql(STRIP_ACTIVE)
        self.sql(
            'CREATE TABLE active_checks('
            'check_id TEXT PRIMARY KEY, definition_id TEXT NOT NULL, after_id INTEGER NOT NULL DEFAULT 0);'
        )
        observed = self.observe()
        objects = self.objects()
        self.assertEqual((objects['active_checks'], objects['marker'], objects['rows']), (True, False, []))
        # A table alone is indistinguishable from the DDL-before-publication window.
        self.assert_fresh_ok(observed, 'no collector has yet published a set')


if __name__ == '__main__':
    unittest.main()
