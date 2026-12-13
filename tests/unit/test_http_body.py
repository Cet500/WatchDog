from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import socketserver
import threading
import time
import tracemalloc
import unittest

from watch_dog.checks import HTTP_READ_CHUNK, _http_request_url, _read_http, http_probe
from watch_dog.model import ProbeResult


class FakeBody:
    def __init__(self, data):
        self.data = data
        self.offset = 0
        self.closed = False

    def read(self, size):
        if self.offset >= len(self.data):
            return b''
        block = self.data[self.offset:self.offset + size]
        self.offset += len(block)
        return block

    def close(self):
        self.closed = True


class DeadlineEmptyBody:
    """Returns one block, then b'' only after the deadline has passed."""

    def __init__(self, first, empty_after):
        self.first = first
        self.empty_after = empty_after
        self.reads = 0

    def read(self, size):
        self.reads += 1
        if self.reads == 1:
            return self.first
        while time.monotonic() < self.empty_after:
            time.sleep(0.01)
        return b''

    def close(self):
        pass


class StreamBody:
    def __init__(self, total):
        self.total = total
        self.sent = 0
        self.reads = 0

    def read(self, size):
        if self.sent >= self.total:
            return b''
        size = min(size, self.total - self.sent)
        start = self.sent
        self.sent += size
        self.reads += 1
        if start == 0:
            return b'FIND' + b'a' * (size - 4)
        return b'b' * size

    def close(self):
        pass


class ReadTests(unittest.TestCase):
    def test_exact_limit_is_accepted_and_one_extra_byte_is_not_truncated(self):
        exact = _read_http(FakeBody(b'a' * 8), 8, '', time.monotonic() + 2)
        over = FakeBody(b'a' * 9)
        too_big = _read_http(over, 8, '', time.monotonic() + 2, strict=True)
        self.assertEqual(exact.status, 'ok')
        self.assertEqual(too_big.reason_code, 'response_too_large')
        self.assertNotIn('aaaa', too_big.detail)
        self.assertEqual(over.offset, 9)
        soft = FakeBody(b'ok' + b'x' * 31)
        soft_ok = _read_http(soft, 32, 'ok', time.monotonic() + 2, strict=False)
        self.assertEqual(soft_ok.status, 'ok', soft_ok)
        self.assertEqual(soft.offset, 32)
        soft_strict = _read_http(FakeBody(b'ok' + b'x' * 31), 32, 'ok', time.monotonic() + 2, strict=True)
        self.assertEqual(soft_strict.reason_code, 'response_too_large')

    def test_soft_depth_stops_on_the_prefix_and_ignores_a_cut_utf8_tail(self):
        euro = '€'.encode()
        body = b'ok' + euro[:2]
        result = _read_http(FakeBody(body), 4, 'ok', time.monotonic() + 2, strict=False)
        self.assertEqual(result.status, 'ok', result)
        missing = _read_http(FakeBody(b'ab' + euro), 3, 'ab€', time.monotonic() + 2, strict=False)
        self.assertEqual(missing.reason_code, 'unexpected_response')
        held = DeadlineEmptyBody(b'ok' + b'x' * 30, time.monotonic() + 5)
        started = time.monotonic()
        early = _read_http(held, 32, 'ok', time.monotonic() + 2, strict=False)
        self.assertEqual(early.status, 'ok', early)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(held.reads, 1)

    def test_expected_crosses_a_chunk_and_a_multibyte_character(self):
        euro = '€'.encode()
        body = b'x' * (HTTP_READ_CHUNK - 1) + euro + b'-tail-and-more'
        needle = 'x€-tail'
        result = _read_http(FakeBody(body), 'auto', needle, time.monotonic() + 2)
        self.assertEqual(result.status, 'ok', result.detail)
        missing = _read_http(FakeBody(body), 'auto', 'not-in-body', time.monotonic() + 2)
        self.assertEqual(missing.reason_code, 'unexpected_response')
        self.assertNotIn(body.decode(), missing.detail)

    def test_auto_keeps_reading_after_a_match_and_does_not_keep_the_body(self):
        stream = StreamBody(8 * 1024 * 1024)
        tracemalloc.start()
        tracemalloc.reset_peak()
        try:
            result = _read_http(stream, 'auto', 'FIND', time.monotonic() + 5)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(result.status, 'ok')
        self.assertEqual(stream.sent, stream.total)
        self.assertGreater(stream.reads, 2)
        self.assertLess(peak, 1024 * 1024)
        self.assertNotIn('bbbb', result.detail)

    def test_empty_read_after_the_deadline_is_timeout_not_success(self):
        deadline = time.monotonic() + 0.05
        body = DeadlineEmptyBody(b'ok-and-more', deadline)
        result = _read_http(body, 'auto', 'ok', deadline)
        self.assertEqual(result.reason_code, 'timeout', result)
        self.assertEqual(result.status, 'fail')
        self.assertGreaterEqual(body.reads, 2)
        limited = DeadlineEmptyBody(b'ok-and-more', time.monotonic() + 0.05)
        limited_deadline = time.monotonic() + 0.05
        limited_result = _read_http(limited, 512, 'ok', limited_deadline)
        self.assertEqual(limited_result.reason_code, 'timeout', limited_result)
        self.assertEqual(limited_result.status, 'fail')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def do_GET(self):
        try:
            self._serve()
        except OSError:
            self.server.closed.set()

    def _serve(self):
        if self.path == '/exact':
            body = b'y' * 32
            self._fixed(body)
        elif self.path == '/over':
            self._fixed(b'z' * 33)
            self._notice_close()
        elif self.path == '/chunked':
            body = b'hello-chunk'
            self.send_response(200)
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            self.wfile.write(f'{len(body):x}\r\n'.encode() + body + b'\r\n0\r\n\r\n')
        elif self.path == '/cut':
            self.send_response(200)
            self.send_header('Content-Length', '100')
            self.end_headers()
            self.wfile.write(b'short')
        elif self.path == '/slow':
            self.send_response(200)
            self.end_headers()
            while True:
                time.sleep(0.2)
                self.wfile.write(b'x')
                self.wfile.flush()
        elif self.path == '/match-then-slow':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'NEEDLE')
            self.wfile.flush()
            while True:
                time.sleep(0.2)
                self.wfile.write(b'x')
                self.wfile.flush()
        elif self.path == '/huge':
            self.send_response(200)
            self.send_header('Content-Length', str(3 * 1024 * 1024))
            self.end_headers()
            self.wfile.write(b'OK' + b'UNIQUE_BODY_MARKER' + b'q' * (3 * 1024 * 1024 - 2 - len(b'UNIQUE_BODY_MARKER')))
        else:
            self.send_error(404)

    def _fixed(self, body):
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _notice_close(self):
        self.connection.settimeout(2)
        try:
            extra = self.connection.recv(1)
        except OSError:
            self.server.closed.set()
        else:
            if extra == b'':
                self.server.closed.set()


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.closed = threading.Event()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_limit_chunked_truncated_slow_and_large_bodies(self):
        exact = http_probe({'url': self.url + '/exact', 'max_body_bytes': 32}, 2)
        self.assertEqual(exact.status, 'ok')
        soft = http_probe({'url': self.url + '/over', 'max_body_bytes': 32, 'expected': 'z'}, 2)
        self.assertEqual(soft.status, 'ok', soft)
        over = http_probe(
            {'url': self.url + '/over', 'max_body_bytes': 32, 'strict_body_limit': True}, 2,
        )
        self.assertEqual(over.reason_code, 'response_too_large')
        self.assertTrue(self.server.closed.wait(2))
        chunked = http_probe({'url': self.url + '/chunked', 'expected': 'hello-chunk'}, 2)
        self.assertEqual(chunked.status, 'ok')
        cut = http_probe({'url': self.url + '/cut'}, 2)
        self.assertEqual(cut.reason_code, 'incomplete_response')
        started = time.monotonic()
        slow = http_probe({'url': self.url + '/slow', 'max_body_bytes': 'auto'}, 0.6)
        elapsed = time.monotonic() - started
        self.assertEqual(slow.reason_code, 'timeout')
        self.assertLess(elapsed, 1.5)
        started = time.monotonic()
        early = http_probe({'url': self.url + '/match-then-slow', 'expected': 'NEEDLE', 'max_body_bytes': 'auto'}, 0.6)
        self.assertEqual(early.reason_code, 'timeout')
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertNotEqual(early.status, 'ok')
        huge = http_probe({'url': self.url + '/huge', 'expected': 'OK', 'max_body_bytes': 'auto'}, 5)
        self.assertEqual(huge.status, 'ok')
        self.assertNotIn('UNIQUE_BODY_MARKER', huge.detail)
        self.assertIsInstance(huge, ProbeResult)


class RawHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.server.serve(self.request)
        except OSError:
            return


class RawServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, serve):
        self.serve = serve
        super().__init__(('127.0.0.1', 0), RawHandler)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server_address[1]}'


def _core_once(url, body, timeout=1, expected=None, strict=None, omit_limit=False):
    import sqlite3
    import tempfile
    from pathlib import Path
    from watch_dog.config import load_config
    from watch_dog.runner import run_once
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'watch.toml'
        limit = '' if omit_limit else f'max_body_bytes = {"\"auto\"" if body == "auto" else body}\n'
        extra = f'expected = "{expected}"\n' if expected else ''
        if strict is not None:
            extra += f'strict_body_limit = {"true" if strict else "false"}\n'
        path.write_text(
            'project_id="http"\njournal_path="journal.sqlite3"\ninterval_seconds=60\n'
            f'timeout_seconds={timeout}\n[[checks]]\nid="web"\nkind="http"\n'
            f'url="{url}"\n{limit}{extra}',
            encoding='utf-8',
        )
        started = time.monotonic()
        results = run_once(load_config(path))
        elapsed = time.monotonic() - started
        conn = sqlite3.connect(path.parent / 'journal.sqlite3')
        try:
            rows = conn.execute('SELECT status, reason_code FROM intervals').fetchall()
        finally:
            conn.close()
    return elapsed, results[0], rows


class DeadlineAndChunkTests(unittest.TestCase):
    def _serve(self, serve):
        server = RawServer(serve)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.addCleanup(stop)
        return server

    def test_header_and_chunk_size_trickles_stay_inside_the_deadline(self):
        sent = {'n': 0}

        def serve(sock):
            try:
                data = b''
                while b'\r\n' not in data:
                    block = sock.recv(1024)
                    if not block:
                        return
                    data += block
                path = data.split(b' ', 2)[1]
                prefix = b'HTTP/1.1 200 OK\r\nX-Test: ' if path == b'/headers' else b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;x='
                suffix = b'\r\nContent-Length: 2\r\n\r\nok' if path == b'/headers' else b'\r\nok\r\n0\r\n\r\n'
                sock.sendall(prefix)
                for _ in range(35):
                    time.sleep(0.1)
                    sock.sendall(b'a')
                    sent['n'] += 1
                sock.sendall(suffix)
            except OSError:
                return

        server = self._serve(serve)
        measured = []
        for limit in ('auto', 16):
            for route in ('/headers', '/chunk-size'):
                before = sent['n']
                elapsed, result, rows = _core_once(server.url + route, limit, timeout=1)
                measured.append((route, limit, round(elapsed, 3), result['status'], result['reason_code'], sent['n'] - before))
                self.assertGreater(sent['n'] - before, 3)
                self.assertLess(sent['n'] - before, 30)
                self.assertEqual(result['reason_code'], 'timeout', measured[-1])
                self.assertEqual(result['status'], 'fail')
                self.assertNotEqual(result['reason_code'], 'adapter_timeout')
                self.assertGreater(elapsed, 0.7)
                self.assertLess(elapsed, 1.85)
                self.assertEqual(rows, [('fail', 'timeout')])
        self.measured = measured

    def test_truncated_chunked_endings_are_incomplete_and_real_ones_are_not(self):
        bodies = {
            '/cut-early': b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n',
            '/cut-zero': b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n',
            '/cut-trailer': b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\nX-T: 1\r\n',
            '/ok': b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n',
            '/trailer': b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\nX-T: 1\r\n\r\n',
            '/close': b'HTTP/1.0 200 OK\r\nConnection: close\r\n\r\nok',
        }

        def serve(sock):
            try:
                data = b''
                while b'\r\n' not in data:
                    data += sock.recv(1024)
                path = data.split(b' ', 2)[1].decode()
                if path == '/stall':
                    sock.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n')
                    time.sleep(2)
                    return
                sock.sendall(bodies[path])
            except OSError:
                return
            finally:
                # SHUT_WR delivers the bytes already sent and gives the client EOF.
                # SHUT_RDWR can abort that data on Windows, so the client waits until its own deadline.
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                sock.close()

        server = self._serve(serve)
        for route in ('/cut-early', '/cut-zero', '/cut-trailer'):
            for limit in ('auto', 16):
                result = http_probe({'url': server.url + route, 'max_body_bytes': limit, 'expected': 'ok'}, 2)
                self.assertEqual(result.reason_code, 'incomplete_response', (route, limit, result))
                self.assertEqual(result.status, 'fail')
        for route in ('/ok', '/trailer', '/close'):
            result = http_probe({'url': server.url + route, 'max_body_bytes': 'auto', 'expected': 'ok'}, 2)
            self.assertEqual(result.status, 'ok', (route, result))
        started = time.monotonic()
        stalled = http_probe({'url': server.url + '/stall', 'max_body_bytes': 'auto', 'expected': 'ok'}, 0.4)
        self.assertEqual(stalled.reason_code, 'timeout', stalled)
        self.assertLess(time.monotonic() - started, 1.2)
        exact = http_probe({'url': server.url + '/close', 'max_body_bytes': 2}, 2)
        self.assertEqual(exact.status, 'ok', exact)
        soft = http_probe({'url': server.url + '/close', 'max_body_bytes': 1, 'expected': 'o'}, 2)
        self.assertEqual(soft.status, 'ok', soft)
        over = http_probe(
            {'url': server.url + '/close', 'max_body_bytes': 1, 'strict_body_limit': True}, 2,
        )
        self.assertEqual(over.reason_code, 'response_too_large', over)

    def test_soft_depth_accepts_a_longer_body_and_strict_rejects_it(self):
        bodies = {
            '/len': b'HTTP/1.1 200 OK\r\nContent-Length: 33\r\n\r\nok' + b'x' * 31,
            '/chunk': (
                b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
                b'21\r\nok' + b'x' * 31 + b'\r\n0\r\n\r\n'
            ),
            '/close': b'HTTP/1.0 200 OK\r\nConnection: close\r\n\r\nok' + b'x' * 31,
            '/default': b'HTTP/1.1 200 OK\r\nContent-Length: 65537\r\n\r\nok' + b'y' * 65535,
        }

        def serve(sock):
            try:
                data = b''
                while b'\r\n' not in data:
                    block = sock.recv(1024)
                    if not block:
                        return
                    data += block
                path = data.split(b' ', 2)[1].decode()
                sock.sendall(bodies[path])
            except OSError:
                return
            finally:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                sock.close()

        server = self._serve(serve)
        for route in ('/len', '/chunk', '/close'):
            elapsed, result, rows = _core_once(server.url + route, 32, timeout=2, expected='ok')
            self.assertEqual(result['status'], 'ok', (route, result))
            self.assertEqual(rows, [('ok', 'reachable')])
            self.assertLess(elapsed, 1.5)
            _elapsed, strict, strict_rows = _core_once(
                server.url + route, 32, timeout=2, expected='ok', strict=True,
            )
            self.assertEqual(strict['reason_code'], 'response_too_large', (route, strict))
            self.assertEqual(strict_rows, [('fail', 'response_too_large')])
        _e, soft_default, soft_rows = _core_once(
            server.url + '/default', None, timeout=2, expected='ok', omit_limit=True,
        )
        self.assertEqual(soft_default['status'], 'ok', soft_default)
        self.assertEqual(soft_rows, [('ok', 'reachable')])
        _e, strict_default, strict_default_rows = _core_once(
            server.url + '/default', None, timeout=2, expected='ok', omit_limit=True, strict=True,
        )
        self.assertEqual(strict_default['reason_code'], 'response_too_large', strict_default)
        self.assertEqual(strict_default_rows, [('fail', 'response_too_large')])

    def test_close_delimited_trickle_after_match_is_timeout(self):
        def serve(sock):
            try:
                data = b''
                while b'\r\n' not in data:
                    block = sock.recv(1024)
                    if not block:
                        return
                    data += block
                path = data.split(b' ', 2)[1]
                sock.sendall(b'HTTP/1.0 200 OK\r\nConnection: close\r\n\r\nok')
                if path == b'/done':
                    return
                for _ in range(50):
                    time.sleep(0.1)
                    sock.sendall(b'x')
            except OSError:
                return
            finally:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                sock.close()

        server = self._serve(serve)
        measured = []
        for limit in ('auto', 512):
            elapsed, result, rows = _core_once(server.url + '/slow-close', limit, timeout=1, expected='ok')
            measured.append((limit, round(elapsed, 3), result['status'], result['reason_code']))
            self.assertEqual(result['reason_code'], 'timeout', measured[-1])
            self.assertEqual(result['status'], 'fail')
            self.assertNotEqual(result['reason_code'], 'adapter_timeout')
            self.assertGreater(elapsed, 0.7)
            self.assertLess(elapsed, 1.85)
            self.assertEqual(rows, [('fail', 'timeout')])
            done_elapsed, done, done_rows = _core_once(server.url + '/done', limit, timeout=1, expected='ok')
            self.assertEqual(done['status'], 'ok', (limit, done))
            self.assertEqual(done_rows, [('ok', 'reachable')])
            self.assertLess(done_elapsed, 1.0)
        self.measured = measured


class IdnHttpUrlTests(unittest.TestCase):
    def test_cyrillic_host_becomes_idna(self):
        self.assertEqual(
            _http_request_url('https://ск-изба.рф/'),
            'https://xn----8sbcxek2c.xn--p1ai/',
        )
        self.assertEqual(
            _http_request_url('https://ск-изба.рф:8443/health'),
            'https://xn----8sbcxek2c.xn--p1ai:8443/health',
        )
        self.assertEqual(_http_request_url('https://example.com/a'), 'https://example.com/a')

    def test_http_probe_passes_idna_url_to_request(self):
        from watch_dog import checks

        captured = {}
        real_request = checks.request.Request

        def capture_request(url, *args, **kwargs):
            captured['url'] = url
            raise RuntimeError('stop-after-url')

        checks.request.Request = capture_request
        try:
            with self.assertRaises(RuntimeError):
                http_probe({'url': 'https://ск-изба.рф/', 'max_body_bytes': 32}, 2)
        finally:
            checks.request.Request = real_request
        self.assertEqual(captured['url'], 'https://xn----8sbcxek2c.xn--p1ai/')


class AllowedRedirectsTests(unittest.TestCase):
    def test_zero_reports_unexpected_redirect(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', '/done')
                self.end_headers()

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_address[1]}/'
            result = http_probe({'url': url, 'max_body_bytes': 32}, 2)
            self.assertEqual(result.status, 'fail')
            self.assertEqual(result.reason_code, 'unexpected_redirect')
            self.assertIn('302', result.detail)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_budget_follows_and_then_rejects_excess(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/a':
                    self.send_response(302)
                    self.send_header('Location', '/b')
                    self.end_headers()
                    return
                if self.path == '/b':
                    self.send_response(302)
                    self.send_header('Location', '/c')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_address[1]}'
            ok = http_probe(
                {'url': base + '/a', 'allowed_redirects': 2, 'expected': 'ok', 'max_body_bytes': 32},
                2,
            )
            self.assertEqual((ok.status, ok.reason_code), ('ok', 'reachable'), ok)
            over = http_probe({'url': base + '/a', 'allowed_redirects': 1, 'max_body_bytes': 32}, 2)
            self.assertEqual((over.status, over.reason_code), ('fail', 'too_many_redirects'), over)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
