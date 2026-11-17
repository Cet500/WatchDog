from contextlib import closing
from datetime import datetime,timedelta,timezone
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT=Path(__file__).resolve().parents[2]


class ImportResumeTests(unittest.TestCase):
    def test_killed_import_resumes_atomically_without_double_counting(self):
        from watch_dog.legacy import import_legacy
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'source.db'; target=Path(tmp)/'target.db'
            base=datetime(2026,11,12,0,tzinfo=timezone.utc)
            with closing(sqlite3.connect(source)) as c:
                c.execute('CREATE TABLE service_checks(id INTEGER PRIMARY KEY,service_id TEXT,ok INTEGER,detail TEXT,checked_at TEXT)')
                c.executemany('INSERT INTO service_checks VALUES(?,?,?,?,?)',
                    ((i,'mysql',1,'up',(base+timedelta(seconds=i)).isoformat()) for i in range(1,3001)))
                c.commit()
            original=hashlib.sha256(source.read_bytes()).hexdigest()
            proc=subprocess.Popen([sys.executable,'-m','watch_dog','import-legacy',
                '--source',str(source),'--target',str(target),'--project','resume',
                '--source-id','original','--json'],cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                seen=0; deadline=time.monotonic()+8
                while time.monotonic()<deadline and proc.poll() is None:
                    if target.exists():
                        try:
                            with closing(sqlite3.connect(target,timeout=.1)) as c:
                                seen=c.execute('SELECT COUNT(*) FROM imports').fetchone()[0]
                            if seen>=10: break
                        except sqlite3.Error: pass
                    time.sleep(.01)
                self.assertGreaterEqual(seen,10,'import did not commit any rows in time')
            finally:
                if proc.poll() is None: proc.kill()
                proc.communicate(timeout=5)
            report=import_legacy(source,target,project_id='resume',source_id='original')
            self.assertGreater(report['skipped'],0,'first importer must commit some rows')
            self.assertGreater(report['imported'],0,'first importer must be interrupted, not finish normally')
            self.assertEqual(report['imported']+report['skipped'],3000)
            self.assertEqual(report['conflicts']+report['rejected'],0)
            with closing(sqlite3.connect(target)) as c:
                self.assertEqual(c.execute('SELECT COUNT(*) FROM imports').fetchone()[0],3000)
                self.assertEqual(c.execute('SELECT SUM(samples_count) FROM intervals').fetchone()[0],3000)
                self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(original,hashlib.sha256(source.read_bytes()).hexdigest())


if __name__=='__main__': unittest.main()
