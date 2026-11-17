from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[2]


class SQLiteCrashTests(unittest.TestCase):
    def test_corrupt_database_is_not_hidden_or_repaired(self):
        from watch_dog.storage import connect_database
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'corrupt.db'; path.write_bytes(b'not-a-database'*100)
            before=path.read_bytes(); start=time.monotonic()
            with self.assertRaises(sqlite3.DatabaseError): connect_database(path,readonly=True)
            self.assertLess(time.monotonic()-start,.5)
            self.assertEqual(before,path.read_bytes())

    def test_windows_wal_retry_budget_is_finite(self):
        from watch_dog import storage
        error=sqlite3.OperationalError('simulated persistent WAL mapping error')
        error.sqlite_errorcode=sqlite3.SQLITE_IOERR_TRUNCATE
        start=time.monotonic()
        with (patch.object(storage,'os',SimpleNamespace(name='nt')),
            patch.object(storage.sqlite3,'connect',side_effect=error)):
            with self.assertRaises(sqlite3.OperationalError): storage.connect_database('unused.db',readonly=True)
        self.assertGreaterEqual(time.monotonic()-start,2)
        self.assertLess(time.monotonic()-start,3)

    def test_read_and_reopen_after_forced_writer_exit(self):
        from watch_dog.config import load_config
        from watch_dog.journal import Journal
        from watch_dog.reader import read_history
        with tempfile.TemporaryDirectory() as tmp:
            for n in range(4):
                root=Path(tmp)/str(n); root.mkdir()
                p=root/'config.toml'
                p.write_text('project_id="crash-test"\njournal_path="journal.db"\ninterval_seconds=0.1\n[[checks]]\nid="disk"\nkind="disk"\n',encoding='utf-8')
                cfg=load_config(p)
                proc=subprocess.Popen([sys.executable,'-m','watch_dog','run','--config',str(p)],cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:
                    deadline=time.monotonic()+5; seen=0
                    while time.monotonic()<deadline and proc.poll() is None:
                        try:
                            with closing(sqlite3.connect(cfg.journal_path)) as c:
                                seen=c.execute('SELECT COALESCE(SUM(samples_count),0) FROM intervals').fetchone()[0]
                            if seen>=2: break
                        except sqlite3.Error: pass
                        time.sleep(.01)
                    self.assertGreaterEqual(seen,2)
                finally:
                    if proc.poll() is None: proc.kill()
                    proc.communicate(timeout=5)
                # No arbitrary test sleep: actual reader/writer must handle startup.
                history=read_history(cfg.journal_path)
                self.assertGreaterEqual(history['intervals'][0]['samples_count'],2)
                with Journal(cfg) as j:
                    self.assertEqual(j.conn.execute('PRAGMA integrity_check').fetchone()[0],'ok')


if __name__=='__main__': unittest.main()
