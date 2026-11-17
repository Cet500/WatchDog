from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib.util
from pathlib import Path
import sqlite3
import tempfile
import unittest


class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('watch_dog.legacy'),'legacy import is not implemented')
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.source=self.root/'old.db'; self.target=self.root/'new.db'

    def fixture(self,extended=False):
        with closing(sqlite3.connect(self.source)) as c:
            c.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY,service_id TEXT,ok INTEGER,detail TEXT,checked_at TEXT'+(',status TEXT,latency_ms INTEGER' if extended else '')+')')
            rows=[(1,'mysql',1,'up','2026-11-11 10:00:00'),(2,'mysql',1,'up','2026-11-11T10:05:00+00:00'),(3,'mysql',0,'refused','2026-11-11T10:10:00Z')]
            if extended: rows=[r+('warn' if r[0]==2 else ('ok' if r[2] else 'fail'),9) for r in rows]
            c.executemany('INSERT INTO service_checks VALUES ('+','.join('?' for _ in rows[0])+')',rows); c.commit()

    def run_import(self,**kwargs):
        from watch_dog.legacy import import_legacy
        return import_legacy(self.source,self.target,project_id='demo',source_id='old-a',**kwargs)

    def test_import_repeat_source_unchanged_and_old_utc(self):
        from watch_dog.reader import read_history
        self.fixture(); before=hashlib.sha256(self.source.read_bytes()).hexdigest()
        a=self.run_import(); b=self.run_import()
        self.assertEqual((a['imported'],b['imported'],b['skipped']),(3,0,3))
        rows=read_history(self.target)['intervals']
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[-1]['samples_count'],2)
        self.assertTrue(rows[-1]['first_checked_at'].startswith('2026-11-11T10:00:00'))
        self.assertIsNone(rows[-1]['duration_ms'])
        self.assertEqual(before,hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_extended_warning_is_preserved(self):
        self.fixture(True); self.run_import()
        with closing(sqlite3.connect(self.target)) as c:
            self.assertEqual([x[0] for x in c.execute('SELECT status FROM intervals ORDER BY id')],['ok','warn','fail'])

    def test_dry_run_and_same_source_target(self):
        from watch_dog.legacy import import_legacy
        self.fixture(); report=self.run_import(dry_run=True)
        self.assertEqual(report['imported'],0); self.assertEqual(report['valid'],3)
        self.assertFalse(self.target.exists())
        with self.assertRaises(ValueError):
            import_legacy(self.source,self.source,project_id='demo',source_id='a')

    def test_changed_row_conflict_and_invalid_date_are_reported(self):
        self.fixture(); self.run_import()
        with closing(sqlite3.connect(self.source)) as c:
            c.execute("UPDATE service_checks SET detail='changed' WHERE id=1")
            c.execute("INSERT INTO service_checks VALUES(4,'mysql',1,'up','invalid')"); c.commit()
        out=self.run_import()
        self.assertEqual((out['conflicts'],out['rejected'],out['imported']),(1,1,0))

    def test_late_import_cannot_replace_live(self):
        from watch_dog.config import Config,CheckSpec
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult
        from watch_dog.reader import read_snapshot
        self.fixture()
        spec=CheckSpec('mysql','disk',True,5,None,'live',{})
        cfg=Config('demo',self.target,300,600,(spec,))
        with Journal(cfg) as j:
            j.record(spec,ProbeResult('fail','timeout',''),datetime(2026,11,12,10,tzinfo=timezone.utc),1)
        self.run_import()
        snap=read_snapshot(cfg,datetime(2026,11,12,10,tzinfo=timezone.utc))
        self.assertEqual(snap['checks'][0]['last_result']['status'],'fail')

    def test_long_details_have_lossless_archive(self):
        self.fixture()
        with closing(sqlite3.connect(self.source)) as c:
            c.execute('UPDATE service_checks SET detail=? WHERE id=1',('d'*4000,)); c.commit()
        self.run_import()
        with closing(sqlite3.connect(self.target)) as c:
            self.assertIn('d'*4000,c.execute('SELECT raw_json FROM imports WHERE row_id=1').fetchone()[0])


if __name__=='__main__': unittest.main()
