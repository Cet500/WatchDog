from contextlib import contextmanager, closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from watch_dog.config import ConfigError,load_config
from watch_dog.model import ProbeResult


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def test_wrong_type_kind_is_config_error(self):
        p=self.root/'bad.toml'
        p.write_text('project_id="test"\n[[checks]]\nid="x"\nkind=[]')
        with self.assertRaises(ConfigError): load_config(p)

    def test_bad_status_result_cannot_enter_journal(self):
        with self.assertRaises(ValueError): ProbeResult('green','reason','')
        with self.assertRaises(ValueError): ProbeResult('ok','reason','x'*2001)

    def test_unknown_reason_and_service_identity_are_separate_intervals(self):
        from watch_dog.config import Config,CheckSpec
        from watch_dog.journal import Journal
        spec=CheckSpec('db','disk',True,5,None,'one',{})
        cfg=Config('test',self.root/'j.db',300,600,(spec,))
        at=datetime(2026,11,12,10,tzinfo=timezone.utc)
        with Journal(cfg) as j:
            j.record(spec,ProbeResult('ok','up',''),at,1)
            j.record(replace(spec,definition_id='two'),ProbeResult('ok','up',''),at+timedelta(minutes=1),1)
            self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0],2)
        from watch_dog.reader import read_snapshot
        self.assertEqual(read_snapshot(cfg,at)['checks'][0]['last_result']['definition_id'],'one')

    def test_public_connection_rejects_write(self):
        from watch_dog.config import Config
        from watch_dog.journal import Journal
        from watch_dog.reader import connect_readonly
        cfg=Config('test',self.root/'j.db',300,600,())
        with Journal(cfg): pass
        with closing(connect_readonly(cfg.journal_path)) as c:
            with self.assertRaises(sqlite3.OperationalError):
                c.execute("UPDATE metadata SET value='other'")

    def test_direct_sqlite_read_is_separate_from_the_writer(self):
        from watch_dog.config import Config, CheckSpec
        from watch_dog.journal import Journal
        spec = CheckSpec('db', 'disk', True, 5, None, 'one', {})
        path = self.root / 'j.db'
        journal = Journal(Config('test', path, 300, 600, (spec,)))
        self.addCleanup(journal.close)
        at = datetime(2026, 11, 12, 10, tzinfo=timezone.utc)
        journal.record(spec, ProbeResult('ok', 'up', ''), at, 10)
        journal.record(spec, ProbeResult('ok', 'up', ''), at + timedelta(seconds=10), 30)
        direct = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
        self.addCleanup(direct.close)
        direct.row_factory = sqlite3.Row
        direct.execute('PRAGMA query_only=ON')
        self.assertIsNot(direct, journal.conn)
        columns = {row[1] for row in direct.execute('PRAGMA table_info(wd_intervals_v1)')}
        self.assertNotIn('duration_avg_ms', columns)
        self.assertNotIn('success_ratio', columns)
        row = direct.execute('SELECT samples_count,duration_sum_ms,duration_min_ms,duration_max_ms,max_gap_ms FROM wd_intervals_v1').fetchone()
        self.assertEqual((row['samples_count'], row['duration_sum_ms'], row['duration_min_ms'], row['duration_max_ms'], row['max_gap_ms']), (2, 40, 10, 30, 10_000))
        self.assertEqual(row['duration_sum_ms'] / row['samples_count'], 20)
        with self.assertRaises(sqlite3.OperationalError):
            direct.execute("UPDATE intervals SET detail='changed'")
        journal.record(spec, ProbeResult('ok', 'up', ''), at + timedelta(seconds=20), 50)
        again = direct.execute('SELECT samples_count,duration_sum_ms FROM wd_intervals_v1').fetchone()
        self.assertEqual((again['samples_count'], again['duration_sum_ms']), (3, 90))

    def test_heartbeat_malformed_future_and_stale(self):
        from watch_dog.checks import safe_probe
        p=self.root/'heartbeat.json'
        for text,reason in [('invalid','probe_error'),(json.dumps({'updated_at':'2099-01-01T00:00:00Z'}),'clock_invalid'),(json.dumps({'updated_at':'2000-01-01T00:00:00Z'}),'heartbeat_stale')]:
            p.write_text(text)
            self.assertEqual(safe_probe('heartbeat',{'path':str(p)},5).reason_code,reason)


class ProtocolHandler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_HEAD(self):
        self.send_response(200); self.end_headers()
    def do_POST(self):
        data=self.rfile.read(int(self.headers.get('Content-Length','0')))
        self.server.query=data
        self.send_response(200); self.end_headers()
        self.wfile.write(b'Code: 42. DB::Exception' if self.path=='/bad' else b'1\n')
    def do_GET(self):
        if self.path.endswith('/_count'): data={'count':0}
        else: data={'status':'yellow'}
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(data).encode())


class ProtocolTests(unittest.TestCase):
    def test_real_http_protocol_for_clickhouse_and_elasticsearch(self):
        from watch_dog.checks import safe_probe
        server=ThreadingHTTPServer(('127.0.0.1',0),ProtocolHandler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            url=f'http://127.0.0.1:{server.server_port}'
            self.assertEqual(safe_probe('clickhouse',{'url':url},2).status,'ok')
            self.assertEqual(server.query,b'SELECT 1 FORMAT TabSeparated')
            self.assertEqual(safe_probe('clickhouse',{'url':url+'/bad'},2).status,'fail')
            r=safe_probe('elasticsearch',{'url':url,'index':'site'},2)
            self.assertEqual(r.status,'ok'); self.assertIn('indexed=0',r.detail)
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__=='__main__': unittest.main()
