from contextlib import closing
from datetime import datetime,timedelta,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from watch_dog.config import Config,CheckSpec,load_config
from watch_dog.journal import Journal
from watch_dog.model import ProbeResult

ROOT=Path(__file__).resolve().parents[2]


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def test_definition_a_b_a_does_not_merge_across_b(self):
        from dataclasses import replace
        a=CheckSpec('db','disk',True,5,None,'a',{})
        b=replace(a,definition_id='b')
        cfg=Config('test',self.root/'j.db',300,600,(a,))
        now=datetime(2026,11,12,10,tzinfo=timezone.utc)
        with Journal(cfg) as j:
            j.record(a,ProbeResult('ok','up',''),now,1)
            j.record(b,ProbeResult('fail','down',''),now+timedelta(seconds=10),1)
            j.record(a,ProbeResult('ok','up',''),now+timedelta(seconds=20),1)
            self.assertEqual(j.conn.execute('SELECT COUNT(*) FROM intervals').fetchone()[0],3)

    def test_invalid_unicode_from_adapter_does_not_stop_pass(self):
        from watch_dog.runner import run_once
        script=self.root/'adapter.py'
        script.write_text('import json; print(json.dumps(dict(kind="watch_dog.probe",version=1,status="ok",reason_code="up",detail=chr(0xD800))))')
        p=self.root/'config.toml'
        p.write_text('project_id="test"\njournal_path="j.db"\n[[checks]]\nid="cmd"\nkind="command"\nargv='+json.dumps([sys.executable,str(script)])+'\n[[checks]]\nid="disk"\nkind="disk"\n')
        out=run_once(load_config(p))
        self.assertEqual([r['status'] for r in out],['unknown','ok'])
        self.assertEqual(out[0]['reason_code'],'invalid_result')

    def test_cli_reader_does_not_require_probe_secrets(self):
        p=self.root/'config.toml'
        p.write_text('project_id="test"\njournal_path="j.db"\n[[checks]]\nid="cmd"\nkind="command"\nargv=["python","adapter.py"]\nenv=["MISSING_TEST_READER_SECRET_123"]')
        with Journal(Config('test',self.root/'j.db',300,600,())): pass
        for command in ('status','history'):
            proc=subprocess.run([sys.executable,'-m','watch_dog',command,'--config',str(p),'--json'],cwd=ROOT,capture_output=True,timeout=4)
            self.assertEqual(proc.returncode,0,proc.stderr.decode())
            self.assertEqual(json.loads(proc.stdout)['journal_state'],'ready')

    def test_literal_http_url_keeps_trailing_slash(self):
        from watch_dog.checks import safe_probe
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                self.send_response(200 if self.path=='/health/' else 404); self.end_headers()
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            r=safe_probe('http',{'url':f'http://127.0.0.1:{server.server_port}/health/'},2)
            self.assertEqual(r.status,'ok')
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_orphaned_child_pipes_are_bounded(self):
        from watch_dog.bounded import run_bounded
        # Self-expiring descendant prevents a failing pre-fix test leaking forever.
        child='import time; time.sleep(3)'
        code='import subprocess,sys; subprocess.Popen([sys.executable,"-c",'+repr(child)+'])'
        start=time.monotonic()
        out=run_bounded([sys.executable,'-c',code],timeout_seconds=.3)
        elapsed=time.monotonic()-start
        self.assertTrue(out.timed_out)
        self.assertLess(elapsed,1.8)

    def test_elasticsearch_checks_missing_index_before_waiting_for_health(self):
        from watch_dog.checks import safe_probe
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_HEAD(self):
                self.send_response(404); self.end_headers()
            def do_GET(self):
                time.sleep(.6)
                try:
                    self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"yellow"}')
                except OSError: pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            out=safe_probe('elasticsearch',{'url':f'http://127.0.0.1:{server.server_port}','index':'absent'},.1)
            self.assertEqual(out.reason_code,'index_missing')
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_elasticsearch_health_404_is_not_misreported_as_missing_index(self):
        from watch_dog.checks import safe_probe
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_HEAD(self):
                self.send_response(200); self.end_headers()
            def do_GET(self):
                self.send_response(404); self.end_headers()
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            out=safe_probe('elasticsearch',{'url':f'http://127.0.0.1:{server.server_port}','index':'present'},1)
            self.assertEqual(out.reason_code,'http_status')
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__=='__main__': unittest.main()
