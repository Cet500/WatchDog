from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import patch

from tools.live_stack import DockerStack
from watch_dog.model import ProbeResult


class LiveReadinessTests(unittest.TestCase):
    def test_fixture_http_error_response_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            stack=DockerStack('baseline',Path(tmp)); stack.ports['clickhouse']=8123
            body=BytesIO(b'starting up')
            error=HTTPError('http://127.0.0.1:8123/',503,'starting',{},body)
            self.addCleanup(error.close)
            with patch('tools.live_stack.request.OpenerDirector.open',side_effect=error):
                self.assertFalse(stack.native_ready('clickhouse'))
            self.assertTrue(body.closed)
            error.close()

    def test_product_failure_is_not_used_to_decide_fixture_readiness(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length','0')))
                self.send_response(200); self.end_headers(); self.wfile.write(b'1\n')
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                stack=DockerStack('baseline',Path(tmp))
                stack.ports['clickhouse']=server.server_port
                with (patch('watch_dog.checks.safe_probe',return_value=ProbeResult('fail','regression','')),
                    patch.object(stack,'compose',return_value='')):
                    stack.wait_ready('clickhouse',timeout=.1)
        finally:
            server.shutdown(); server.server_close(); thread.join()


if __name__=='__main__': unittest.main()
