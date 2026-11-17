"""Verify an installed core-only wheel with a separate Python interpreter."""
import argparse
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--python',type=Path,required=True)
    parser.add_argument('--output',type=Path,default=Path('artifacts/verification/install.json'))
    args=parser.parse_args()
    python=args.python.resolve()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b'installed-wheel-ok')
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            config=Path(tmp)/'watch.toml'
            config.write_text('project_id="install-smoke"\njournal_path="history.db"\n[[checks]]\nid="disk"\nkind="disk"\npath="."\n[[checks]]\nid="http"\nkind="http"\nurl="http://127.0.0.1:'+str(server.server_port)+'/"\nexpected="installed-wheel-ok"\n',encoding='utf-8')
            def run(*argv):
                out=subprocess.run([str(python),'-I',*argv],cwd=tmp,capture_output=True,text=True,timeout=10)
                assert out.returncode==0,(argv,out.returncode,out.stderr)
                return out.stdout
            source=run('-c',"import importlib.util,watch_dog; assert all(importlib.util.find_spec(x) is None for x in ('django','redis','pymysql')); print(watch_dog.__file__)").strip()
            assert 'site-packages' in source,source
            run('-m','watch_dog','config-check','--config',str(config),'--json')
            for _ in range(2):
                out=json.loads(run('-m','watch_dog','once','--config',str(config),'--json'))
                assert [r['status'] for r in out['results']]==['ok','ok'],out
            snapshot=json.loads(run('-m','watch_dog','status','--config',str(config),'--json'))
            assert all(c['last_result']['samples_count']==2 for c in snapshot['checks']),snapshot
            report={'status':'PASS','installed_package':source,'proof':['core imports without Django/MySQL/Redis drivers','isolated installed CLI','installed network worker','two passes merge to samples_count=2','snapshot fresh'], 'scope':'core wheel; not production service integration'}
            args.output.parent.mkdir(parents=True,exist_ok=True)
            args.output.write_text(json.dumps(report,indent=2),encoding='utf-8')
            print(json.dumps(report))
    finally:
        server.shutdown(); server.server_close(); thread.join()


if __name__=='__main__': main()
