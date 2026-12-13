from contextlib import contextmanager, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT=Path(__file__).resolve().parents[2]


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        if self.path=='/hang':
            time.sleep(2)
        if self.path=='/redirect':
            self.send_response(302); self.send_header('Location','http://127.0.0.1:1/'); self.end_headers(); return
        if self.path=='/hop1':
            self.send_response(302)
            self.send_header('Location', '/final')
            self.end_headers()
            return
        if self.path=='/final':
            try:
                self.send_response(200); self.end_headers(); self.wfile.write(b'healthy')
            except OSError:
                pass
            return
        if self.path=='/chain1':
            self.send_response(302); self.send_header('Location', '/chain2'); self.end_headers(); return
        if self.path=='/chain2':
            self.send_response(302); self.send_header('Location', '/final'); self.end_headers(); return
        try:
            self.send_response(200); self.end_headers()
            self.wfile.write(b'healthy')
        except OSError:
            pass


@contextmanager
def server():
    s=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    t=threading.Thread(target=s.serve_forever,daemon=True); t.start()
    try:
        yield f'http://127.0.0.1:{s.server_port}'
    finally:
        s.shutdown(); s.server_close(); t.join()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('watch_dog.runner'),'runner not implemented')
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def config(self,checks,period=0.2):
        from watch_dog.config import load_config
        p=self.root/'watch.toml'
        p.write_text(f'project_id="test"\njournal_path="journal.db"\ninterval_seconds={period}\ngap_seconds=600\n'+checks,encoding='utf8')
        return load_config(p),p

    def command(self,body,cid='cmd',timeout=2):
        script=self.root/f'{cid}.py'; script.write_text(body,encoding='utf8')
        return f'\n[[checks]]\nid={json.dumps(cid)}\nkind="command"\ntimeout_seconds={timeout}\nargv={json.dumps([sys.executable,str(script)])}\n'

    def test_http_live_success_timeout_and_next_probe(self):
        from watch_dog.runner import run_once
        from watch_dog.reader import read_snapshot
        with server() as url:
            checks=f'\n[[checks]]\nid="web"\nkind="http"\nurl="{url}"\nexpected="healthy"\n[[checks]]\nid="hang"\nkind="http"\nurl="{url}/hang"\ntimeout_seconds=0.4\n[[checks]]\nid="disk"\nkind="disk"\n'
            cfg,_=self.config(checks)
            start=time.monotonic(); results=run_once(cfg)
            self.assertLess(time.monotonic()-start,4)
            self.assertEqual([r['status'] for r in results],['ok','fail','ok'])
            self.assertEqual(results[1]['reason_code'],'timeout')
            self.assertEqual(read_snapshot(cfg)['checks'][2]['last_result']['status'],'ok')

    def test_redirect_default_is_unexpected(self):
        from watch_dog.runner import run_once
        with server() as url:
            cfg,_=self.config(f'\n[[checks]]\nid="x"\nkind="http"\nurl="{url}/redirect"\n')
            r=run_once(cfg)[0]
            self.assertEqual(r['status'],'fail')
            self.assertEqual(r['reason_code'],'unexpected_redirect')

    def test_allowed_redirects_follows_then_caps(self):
        from watch_dog.runner import run_once
        with server() as url:
            ok_cfg,_=self.config(
                f'\n[[checks]]\nid="ok"\nkind="http"\nurl="{url}/hop1"\nallowed_redirects=1\nexpected="healthy"\n',
            )
            ok=run_once(ok_cfg)[0]
            self.assertEqual((ok['status'], ok['reason_code']), ('ok', 'reachable'))
            over_cfg,_=self.config(
                f'\n[[checks]]\nid="over"\nkind="http"\nurl="{url}/chain1"\nallowed_redirects=1\n',
            )
            over=run_once(over_cfg)[0]
            self.assertEqual((over['status'], over['reason_code']), ('fail', 'too_many_redirects'))

    def test_command_timeout_invalid_json_and_output_limit(self):
        from watch_dog.runner import run_once
        checks=self.command('import time; time.sleep(10)','sleep',0.3)
        checks+=self.command('print("not JSON")','bad')
        checks+=self.command('import sys; sys.stdout.write("x"*1000000); sys.stdout.flush()','large')
        checks+='\n[[checks]]\nid="disk"\nkind="disk"\n'
        cfg,_=self.config(checks)
        start=time.monotonic(); out=run_once(cfg)
        self.assertLess(time.monotonic()-start,5)
        self.assertEqual([r['status'] for r in out[:3]],['unknown','unknown','unknown'])
        self.assertEqual([r['reason_code'] for r in out[:3]],['adapter_timeout','invalid_result','output_limit'])
        self.assertEqual(out[3]['status'],'ok')

    def test_reported_service_timeout_stays_fail(self):
        from watch_dog.runner import run_once
        payload=json.dumps({'kind':'watch_dog.probe','version':1,'status':'fail','reason_code':'timeout','detail':'service timed out'})
        checks=self.command('print('+repr(payload)+')','reported')
        checks+=self.command('raise SystemExit(3)','crashed')
        cfg,_=self.config(checks)
        out=run_once(cfg)
        self.assertEqual([(item['status'], item['reason_code']) for item in out],[('fail','timeout'),('unknown','execution_error')])

    def test_valid_fail_adapter_is_not_execution_error(self):
        from watch_dog.runner import run_once
        response={'kind':'watch_dog.probe','version':1,'status':'warn','reason_code':'queue_backlog','detail':'pending=20'}
        cfg,_=self.config(self.command('print('+repr(json.dumps(response))+')'))
        self.assertEqual(run_once(cfg)[0]['reason_code'],'queue_backlog')

    def test_secrets_are_redacted_in_adapter_output_and_journal(self):
        from watch_dog.runner import run_once
        os.environ['WD_SECRET_TEST']='CANARY_PRIVATE_TOKEN_7492'
        self.addCleanup(os.environ.pop,'WD_SECRET_TEST',None)
        body='import json, os; print(json.dumps(dict(kind="watch_dog.probe",version=1,status="fail",reason_code="auth",detail=os.environ["WD_SECRET_TEST"])))'
        cfg,_=self.config(self.command(body)+'env=["WD_SECRET_TEST"]\n')
        out=run_once(cfg)
        self.assertNotIn('CANARY_PRIVATE_TOKEN_7492',json.dumps(out))
        conn=sqlite3.connect(cfg.journal_path)
        self.addCleanup(conn.close)
        self.assertNotIn('CANARY_PRIVATE_TOKEN_7492',str(conn.execute('SELECT detail FROM intervals').fetchall()))

    def test_success_is_committed_before_following_probe_finishes(self):
        from watch_dog.reader import read_snapshot
        cfg,p=self.config('\n[[checks]]\nid="disk"\nkind="disk"\n'+self.command('import time; time.sleep(10)','sleep',2))
        proc=subprocess.Popen([sys.executable,'-m','watch_dog','once','--config',str(p)],cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline=time.monotonic()+3
        seen=False
        while time.monotonic()<deadline and proc.poll() is None:
            if cfg.journal_path.exists():
                snapshot=read_snapshot(cfg)
                if snapshot['checks'][0]['last_result']:
                    seen=True; break
            time.sleep(.03)
        self.assertTrue(seen)
        self.assertIsNone(proc.poll())
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode,0)

    def test_cli_and_daemon_lock_release(self):
        cfg,p=self.config('\n[[checks]]\nid="disk"\nkind="disk"\n')
        argv=[sys.executable,'-m','watch_dog']
        proc=subprocess.Popen(argv+['run','--config',str(p)],cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            deadline=time.monotonic()+4
            while time.monotonic()<deadline:
                if cfg.journal_path.exists():
                    try:
                        with closing(sqlite3.connect(cfg.journal_path)) as c:
                            if (c.execute('SELECT SUM(samples_count) FROM intervals').fetchone()[0] or 0)>=2: break
                    except sqlite3.Error: pass
                time.sleep(.04)
            self.assertIsNone(proc.poll())
            busy=subprocess.run(argv+['once','--config',str(p)],cwd=ROOT,capture_output=True,timeout=4)
            self.assertEqual(busy.returncode,3,busy.stderr.decode())
            status=subprocess.run(argv+['status','--config',str(p),'--json'],cwd=ROOT,capture_output=True,timeout=4)
            self.assertEqual(json.loads(status.stdout)['checks'][0]['observation_state'],'fresh')
        finally:
            proc.terminate(); proc.communicate(timeout=4)
        retry=subprocess.run(argv+['once','--config',str(p)],cwd=ROOT,capture_output=True,timeout=4)
        self.assertEqual(retry.returncode,0,retry.stderr.decode())


if __name__=='__main__': unittest.main()
