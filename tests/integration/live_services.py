"""Explicit live suite. Not silently skipped by the local gate."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import time
import unittest
from urllib import request
import base64

from watch_dog.config import Config,CheckSpec
from watch_dog.policies import evaluate_search
from watch_dog.runner import run_once
from watch_dog.reader import read_history
from watch_dog.checks import safe_probe


def live_suite(stack):
    class LiveServices(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            cls.old=os.environ.get('WD_ACCEPTANCE_PASSWORD')
            cls.bad_old=os.environ.get('WD_ACCEPTANCE_BAD_PASSWORD')
            os.environ['WD_ACCEPTANCE_PASSWORD']=stack.password
            os.environ['WD_ACCEPTANCE_BAD_PASSWORD']='incorrect-test-password'

        @classmethod
        def tearDownClass(cls):
            for name,old in [('WD_ACCEPTANCE_PASSWORD',cls.old),('WD_ACCEPTANCE_BAD_PASSWORD',cls.bad_old)]:
                if old is None: os.environ.pop(name,None)
                else: os.environ[name]=old

        def test_real_queries_and_wrong_credentials(self):
            for name in stack.images:
                with self.subTest(service=name):
                    self.assertEqual(safe_probe(name,stack.options(name),5).status,'ok')
                    bad=safe_probe(name,stack.options(name,'WD_ACCEPTANCE_BAD_PASSWORD'),5)
                    self.assertEqual(bad.status,'fail')
                    self.assertEqual(bad.reason_code,'auth_failed')

        def test_redis_concurrent_roundtrips_and_expiring_unique_keys(self):
            import redis
            client=redis.Redis(host='127.0.0.1',port=stack.ports['redis'],password=stack.password)
            try:
                before=set(client.scan_iter(match='watch_dog:probe:*'))
                with ThreadPoolExecutor(2) as pool:
                    outcomes=list(pool.map(lambda _:safe_probe('redis',stack.options('redis'),3),range(2)))
                self.assertEqual([r.status for r in outcomes],['ok','ok'])
                after=set(client.scan_iter(match='watch_dog:probe:*'))-before
                self.assertEqual(len(after),2)
                self.assertTrue(all(0<client.ttl(key)<=30 for key in after))
            finally: client.close()

        def test_elasticsearch_absent_empty_populated_and_yellow(self):
            options=stack.options('elasticsearch')
            index='watchdog-acceptance'
            absent=safe_probe('elasticsearch',{**options,'index':index},3)
            self.assertEqual(absent.status,'fail')
            self.assertEqual(absent.reason_code,'index_missing')
            token=base64.b64encode(('elastic:'+stack.password).encode()).decode()
            def send(path,method,body=None):
                headers={'Authorization':'Basic '+token,'Content-Type':'application/json'}
                req=request.Request(options['url']+path,data=json.dumps(body).encode() if body is not None else None,headers=headers,method=method)
                with request.urlopen(req,timeout=10) as res: return json.load(res)
            send('/'+index,'PUT',{'settings':{'number_of_shards':1,'number_of_replicas':1}})
            try:
                r=safe_probe('elasticsearch',{**options,'index':index},5)
                self.assertEqual(r.status,'ok')
                self.assertIn('indexed=0',r.detail)
                self.assertEqual(evaluate_search(0,1,.5).status,'fail')
                send('/'+index+'/_doc/1?refresh=true','PUT',{'title':'test'})
                r=safe_probe('elasticsearch',{**options,'index':index},5)
                self.assertEqual(r.status,'ok')
                self.assertIn('cluster=yellow',r.detail)
                self.assertIn('indexed=1',r.detail)
                self.assertEqual(evaluate_search(1,1,.5).status,'ok')
            finally: send('/'+index,'DELETE')

        def test_service_stop_start_produces_real_history(self):
            from watch_dog.config import load_config
            from watch_dog.reader import read_snapshot
            with tempfile.TemporaryDirectory() as tmp:
                p=Path(tmp)/'watch.toml'
                content='project_id="acceptance-live"\njournal_path="journal.db"\ninterval_seconds=1\ngap_seconds=600\n'
                for name in stack.images:
                    content+='\n[[checks]]\nid='+json.dumps(name)+'\nkind='+json.dumps(name)+'\ntimeout_seconds=3\n'
                    for key,value in stack.options(name).items():
                        content+=key+'='+json.dumps(value)+'\n'
                p.write_text(content,encoding='utf-8')
                cfg=load_config(p)
                proc=subprocess.Popen([sys.executable,'-m','watch_dog','run','--config',str(p)],cwd=Path(__file__).resolve().parents[2],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                def wait_for(predicate):
                    deadline=time.monotonic()+40
                    while time.monotonic()<deadline:
                        self.assertIsNone(proc.poll(),'observer exited during live service lifecycle')
                        view={c['check_id']:c['last_result'] for c in read_snapshot(cfg)['checks']}
                        if all(view.values()) and predicate(view): return view
                        time.sleep(.1)
                    self.fail('observer did not record the expected service state in time')
                try:
                    wait_for(lambda v:all(r['status']=='ok' for r in v.values()))
                    for name in stack.images:
                        with self.subTest(stopped=name):
                            before=wait_for(lambda v:all(r['status']=='ok' for r in v.values()))
                            stack.stop(name)
                            try:
                                wait_for(lambda v:v[name]['status']=='fail' and all(r['status']=='ok' and r['samples_count']>before[k]['samples_count'] for k,r in v.items() if k!=name))
                            finally: stack.restart(name)
                            wait_for(lambda v:all(r['status']=='ok' for r in v.values()))
                    self.assertIsNone(proc.poll())
                finally:
                    proc.terminate()
                    proc.communicate(timeout=10)
                history=read_history(cfg.journal_path)['intervals']
                for name in stack.images:
                    states=[row['status'] for row in reversed(history) if row['check_id']==name]
                    compressed=[s for i,s in enumerate(states) if i==0 or s!=states[i-1]]
                    self.assertEqual(compressed,['ok','fail','ok'])
    return unittest.defaultTestLoader.loadTestsFromTestCase(LiveServices)
