"""Regressions for allowed_redirects blockers from the 2026-12-12 audit."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
import time
import unittest

from watch_dog.checks import http_probe, safe_probe


@contextmanager
def local_http(handler_cls):
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f'http://127.0.0.1:{server.server_address[1]}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class RedirectAuthTests(unittest.TestCase):
    def test_authorization_stays_on_same_origin_and_drops_cross_origin(self):
        seen = {'same': None, 'cross': None, 'paths': []}

        class First(BaseHTTPRequestHandler):
            def do_GET(self):
                seen['paths'].append(('first', self.path, self.headers.get('Authorization')))
                if self.path == '/rel':
                    self.send_response(302)
                    self.send_header('Location', '/same')
                    self.end_headers()
                    return
                if self.path == '/abs-same':
                    self.send_response(302)
                    self.send_header('Location', f'http://127.0.0.1:{self.server.server_address[1]}/same')
                    self.end_headers()
                    return
                if self.path == '/cross':
                    self.send_response(302)
                    self.send_header('Location', seen['cross_url'] + '/land')
                    self.end_headers()
                    return
                if self.path == '/same':
                    seen['same'] = self.headers.get('Authorization')
                    self.send_response(200)
                    self.send_header('Content-Length', '2')
                    self.end_headers()
                    self.wfile.write(b'ok')
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                return

        class Second(BaseHTTPRequestHandler):
            def do_GET(self):
                seen['cross'] = self.headers.get('Authorization')
                seen['paths'].append(('second', self.path, self.headers.get('Authorization')))
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                return

        os.environ['WATCHDOG_REDIRECT_AUTH'] = 'secret-token'
        try:
            with local_http(Second) as (_second, cross_base):
                seen['cross_url'] = cross_base
                with local_http(First) as (_first, base):
                    auth = {
                        'username': 'probe',
                        'password_env': 'WATCHDOG_REDIRECT_AUTH',
                        'allowed_redirects': 1,
                        'expected': 'ok',
                        'max_body_bytes': 32,
                    }
                    rel = http_probe({**auth, 'url': base + '/rel'}, 2)
                    self.assertEqual((rel.status, rel.reason_code), ('ok', 'reachable'), rel)
                    self.assertEqual(seen['same'], 'Basic cHJvYmU6c2VjcmV0LXRva2Vu')
                    seen['same'] = None
                    absolute = http_probe({**auth, 'url': base + '/abs-same'}, 2)
                    self.assertEqual((absolute.status, absolute.reason_code), ('ok', 'reachable'), absolute)
                    self.assertEqual(seen['same'], 'Basic cHJvYmU6c2VjcmV0LXRva2Vu')
                    cross = http_probe({**auth, 'url': base + '/cross'}, 2)
                    self.assertEqual((cross.status, cross.reason_code), ('ok', 'reachable'), cross)
                    self.assertIsNone(seen['cross'])
                    same_hits = sum(1 for kind, path, _ in seen['paths'] if kind == 'first' and path == '/same')
                    blocked = http_probe(
                        {
                            'url': base + '/rel',
                            'username': 'probe',
                            'password_env': 'WATCHDOG_REDIRECT_AUTH',
                            'allowed_redirects': 0,
                            'max_body_bytes': 32,
                        },
                        2,
                    )
                    self.assertEqual(blocked.reason_code, 'unexpected_redirect')
                    self.assertEqual(
                        sum(1 for kind, path, _ in seen['paths'] if kind == 'first' and path == '/same'),
                        same_hits,
                    )
        finally:
            os.environ.pop('WATCHDOG_REDIRECT_AUTH', None)


class RedirectBudgetTests(unittest.TestCase):
    def test_same_url_repeats_use_allowed_budget_not_urllib_max_repeats(self):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if len(hits) <= 6:
                    self.send_response(302)
                    self.send_header('Location', self.path)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                return

        with local_http(Handler) as (_server, base):
            hits.clear()
            ok = http_probe(
                {'url': base + '/loop', 'allowed_redirects': 20, 'expected': 'ok', 'max_body_bytes': 32},
                5,
            )
            self.assertEqual((ok.status, ok.reason_code), ('ok', 'reachable'), ok)
            self.assertEqual(len(hits), 7)
            hits.clear()
            ok6 = http_probe(
                {'url': base + '/loop', 'allowed_redirects': 6, 'expected': 'ok', 'max_body_bytes': 32},
                5,
            )
            self.assertEqual((ok6.status, ok6.reason_code), ('ok', 'reachable'), ok6)
            self.assertEqual(len(hits), 7)
            hits.clear()
            over = http_probe({'url': base + '/loop', 'allowed_redirects': 5, 'max_body_bytes': 32}, 5)
            self.assertEqual((over.status, over.reason_code), ('fail', 'too_many_redirects'), over)
            self.assertEqual(len(hits), 6)

    def test_invalid_locations_are_unexpected_redirect(self):
        cases = (
            ('',),
            ('http://127.0.0.1:abc/',),
            ('http://[::1/',),
        )
        for location, in cases:
            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(302)
                    self.send_header('Location', location)
                    self.end_headers()

                def log_message(self, *args):
                    return

            with local_http(Handler) as (_server, base):
                result = safe_probe(
                    'http',
                    {'url': base + '/', 'allowed_redirects': 3, 'max_body_bytes': 32},
                    2,
                )
                self.assertEqual(
                    (result.status, result.reason_code),
                    ('fail', 'unexpected_redirect'),
                    (location, result),
                )

        class Good(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/start-rel':
                    self.send_response(302)
                    self.send_header('Location', '/done')
                    self.end_headers()
                    return
                if self.path == '/start-abs':
                    self.send_response(302)
                    self.send_header(
                        'Location',
                        f'http://127.0.0.1:{self.server.server_address[1]}/done',
                    )
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                return

        with local_http(Good) as (_server, base):
            for path in ('/start-rel', '/start-abs'):
                result = http_probe(
                    {'url': base + path, 'allowed_redirects': 1, 'expected': 'ok', 'max_body_bytes': 32},
                    2,
                )
                self.assertEqual((result.status, result.reason_code), ('ok', 'reachable'), (path, result))

    def test_long_chain_respects_configured_budget(self):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if self.path.startswith('/n'):
                    index = int(self.path[2:] or '0')
                    if index < 12:
                        self.send_response(302)
                        self.send_header('Location', f'/n{index + 1}')
                        self.end_headers()
                        return
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                return

        with local_http(Handler) as (_server, base):
            hits.clear()
            ok = http_probe(
                {'url': base + '/n0', 'allowed_redirects': 12, 'expected': 'ok', 'max_body_bytes': 32},
                5,
            )
            self.assertEqual((ok.status, ok.reason_code), ('ok', 'reachable'), ok)
            self.assertEqual(hits[-1], '/n12')
            hits.clear()
            ok20 = http_probe(
                {'url': base + '/n0', 'allowed_redirects': 20, 'expected': 'ok', 'max_body_bytes': 32},
                5,
            )
            self.assertEqual((ok20.status, ok20.reason_code), ('ok', 'reachable'), ok20)
            hits.clear()
            over = http_probe({'url': base + '/n0', 'allowed_redirects': 11, 'max_body_bytes': 32}, 5)
            self.assertEqual((over.status, over.reason_code), ('fail', 'too_many_redirects'), over)
            self.assertEqual(hits, [f'/n{i}' for i in range(12)])
            self.assertNotIn('/n12', hits)

    def test_twenty_hops_ok_and_twenty_first_rejected(self):
        class Endless(BaseHTTPRequestHandler):
            def do_GET(self):
                index = int(self.path[2:] or '0')
                self.send_response(302)
                self.send_header('Location', f'/n{index + 1}')
                self.end_headers()

            def log_message(self, *args):
                return

        class EndAt20(BaseHTTPRequestHandler):
            def do_GET(self):
                index = int(self.path[2:] or '0')
                if index < 20:
                    self.send_response(302)
                    self.send_header('Location', f'/n{index + 1}')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, *args):
                return

        with local_http(Endless) as (_server, base):
            over = http_probe({'url': base + '/n0', 'allowed_redirects': 20, 'max_body_bytes': 32}, 5)
            self.assertEqual((over.status, over.reason_code), ('fail', 'too_many_redirects'), over)
        with local_http(EndAt20) as (_server, base):
            done = http_probe(
                {'url': base + '/n0', 'allowed_redirects': 20, 'expected': 'ok', 'max_body_bytes': 32},
                5,
            )
            self.assertEqual((done.status, done.reason_code), ('ok', 'reachable'), done)

    def test_missing_location_is_unexpected_redirect(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.end_headers()

            def log_message(self, *args):
                return

        with local_http(Handler) as (_server, base):
            result = http_probe({'url': base + '/', 'allowed_redirects': 3, 'max_body_bytes': 32}, 2)
            self.assertEqual((result.status, result.reason_code), ('fail', 'unexpected_redirect'), result)

    def test_redirect_status_codes_with_zero_budget(self):
        for code in (301, 302, 303, 307, 308):
            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(code)
                    self.send_header('Location', '/done')
                    self.end_headers()

                def log_message(self, *args):
                    return

            with local_http(Handler) as (_server, base):
                result = http_probe({'url': base + '/', 'allowed_redirects': 0, 'max_body_bytes': 32}, 2)
                self.assertEqual(result.reason_code, 'unexpected_redirect', (code, result))

    def test_clickhouse_path_still_refuses_redirects(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header('Location', '/elsewhere')
                self.end_headers()

            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', '/elsewhere')
                self.end_headers()

            def log_message(self, *args):
                return

        # Loopback ThreadingHTTPServer can abort a refused redirect under load; retry
        # briefly so the assertion still targets the NoRedirect http_status path.
        last = None
        for _ in range(5):
            with local_http(Handler) as (_server, base):
                last = safe_probe('clickhouse', {'url': base + '/'}, 2)
            if last.reason_code == 'http_status':
                break
        self.assertEqual(last.reason_code, 'http_status', last)


class RedirectBodyTests(unittest.TestCase):
    def test_slow_intermediate_body_does_not_block_final(self):
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                if self.path == '/slow':
                    self.send_response(302)
                    self.send_header('Location', '/done')
                    self.send_header('Content-Length', '40')
                    self.end_headers()
                    try:
                        for _ in range(40):
                            self.wfile.write(b'x')
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        return
                    return
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                try:
                    self.wfile.write(b'ok')
                except OSError:
                    return

            def log_message(self, *args):
                return

        with local_http(Handler) as (_server, base):
            start = time.monotonic()
            result = http_probe(
                {
                    'url': base + '/slow',
                    'allowed_redirects': 1,
                    'max_body_bytes': 2,
                    'expected': 'ok',
                },
                1,
            )
            elapsed = time.monotonic() - start
            self.assertEqual((result.status, result.reason_code), ('ok', 'reachable'), result)
            self.assertIn('/done', hits)
            self.assertLess(elapsed, 0.9)

    def test_header_delays_across_hops_hit_shared_deadline(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(0.45)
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
                try:
                    self.wfile.write(b'ok')
                except OSError:
                    return

            def log_message(self, *args):
                return

        with local_http(Handler) as (_server, base):
            result = http_probe(
                {'url': base + '/a', 'allowed_redirects': 2, 'expected': 'ok', 'max_body_bytes': 32},
                1,
            )
            self.assertEqual((result.status, result.reason_code), ('fail', 'timeout'), result)


class StrictIncompleteTests(unittest.TestCase):
    def test_strict_prefix_with_short_close_is_incomplete(self):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                if self.path == '/short':
                    self.send_response(200)
                    self.send_header('Content-Length', '5')
                    self.end_headers()
                    self.wfile.write(b'ok!!')
                    return
                if self.path == '/exact':
                    self.send_response(200)
                    self.send_header('Content-Length', '4')
                    self.end_headers()
                    self.wfile.write(b'ok!!')
                    return
                if self.path == '/over':
                    self.send_response(200)
                    self.send_header('Content-Length', '5')
                    self.end_headers()
                    self.wfile.write(b'ok!!!')
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args):
                return

        with local_http(Handler) as (_server, base):
            short = http_probe(
                {
                    'url': base + '/short',
                    'max_body_bytes': 4,
                    'strict_body_limit': True,
                    'expected': 'ok',
                },
                2,
            )
            self.assertEqual((short.status, short.reason_code), ('fail', 'incomplete_response'), short)
            exact = http_probe(
                {
                    'url': base + '/exact',
                    'max_body_bytes': 4,
                    'strict_body_limit': True,
                    'expected': 'ok',
                },
                2,
            )
            self.assertEqual((exact.status, exact.reason_code), ('ok', 'reachable'), exact)
            over = http_probe(
                {
                    'url': base + '/over',
                    'max_body_bytes': 4,
                    'strict_body_limit': True,
                    'expected': 'ok',
                },
                2,
            )
            self.assertEqual((over.status, over.reason_code), ('fail', 'response_too_large'), over)
            soft = http_probe(
                {'url': base + '/short', 'max_body_bytes': 4, 'expected': 'ok'},
                2,
            )
            self.assertEqual((soft.status, soft.reason_code), ('ok', 'reachable'), soft)


if __name__ == '__main__':
    unittest.main()
