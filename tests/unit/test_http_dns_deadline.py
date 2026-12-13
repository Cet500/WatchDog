"""HTTP name resolution and per-address connect must respect the shared probe deadline."""

import socket
import threading
import time
import unittest
from unittest import mock

from watch_dog import checks


class HttpDnsDeadlineTests(unittest.TestCase):
    def setUp(self):
        self._real = checks._http_getaddrinfo

    def tearDown(self):
        checks._http_getaddrinfo = self._real

    def test_slow_resolver_returns_fail_timeout_within_budget(self):
        def sleepy(host, port, family=0, type=0, proto=0, flags=0):
            if host == 'fixture.test':
                time.sleep(4)
            return self._real(host, port, family, type, proto, flags)

        checks._http_getaddrinfo = sleepy
        begin = time.monotonic()
        result = checks.http_probe(
            {'url': 'http://fixture.test/', 'max_body_bytes': 32},
            1,
        )
        elapsed = time.monotonic() - begin
        self.assertEqual((result.status, result.reason_code), ('fail', 'timeout'), result)
        self.assertLess(elapsed, 1.5)

    def test_slow_resolver_on_redirect_target_also_times_out(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', 'http://fixture.test/next')
                self.end_headers()

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def _close_server():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.addCleanup(_close_server)

        def sleepy(host, port, family=0, type=0, proto=0, flags=0):
            if host == 'fixture.test':
                time.sleep(4)
            return self._real(host, port, family, type, proto, flags)

        checks._http_getaddrinfo = sleepy
        url = f'http://127.0.0.1:{server.server_address[1]}/'
        begin = time.monotonic()
        result = checks.http_probe({'url': url, 'allowed_redirects': 1, 'max_body_bytes': 32}, 1)
        elapsed = time.monotonic() - begin
        self.assertEqual((result.status, result.reason_code), ('fail', 'timeout'), result)
        self.assertLess(elapsed, 1.5)


class HttpConnectBudgetTests(unittest.TestCase):
    def test_connect_recalculates_leftover_per_address(self):
        timeouts = []

        class FakeSock:
            def __init__(self, delay):
                self._delay = delay
                self.timeout = None

            def settimeout(self, value):
                self.timeout = value
                timeouts.append(value)

            def bind(self, _source):
                return None

            def connect(self, _sockaddr):
                time.sleep(self._delay)
                raise TimeoutError

            def close(self):
                return None

        delays = [0.35, 0.35, 0.35]
        state = {'i': 0}

        def fake_socket(*_args, **_kwargs):
            idx = state['i']
            state['i'] += 1
            return FakeSock(delays[min(idx, len(delays) - 1)])

        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('203.0.113.1', 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('203.0.113.2', 80)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('203.0.113.3', 80)),
        ]
        deadline = time.monotonic() + 1.0
        begin = time.monotonic()
        with mock.patch('watch_dog.checks.socket.socket', side_effect=fake_socket):
            with self.assertRaises(TimeoutError):
                checks._connect_resolved(infos, deadline)
        elapsed = time.monotonic() - begin
        self.assertGreaterEqual(len(timeouts), 2)
        self.assertLess(elapsed, 1.35)
        self.assertLess(timeouts[1], timeouts[0])
        self.assertLess(timeouts[0], 1.05)

    def test_fast_fail_then_reachable_second_address(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        good_port = listener.getsockname()[1]
        self.addCleanup(listener.close)
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('203.0.113.9', 9)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', good_port)),
        ]
        real_socket = socket.socket
        state = {'n': 0}

        def fake_socket(*args, **kwargs):
            state['n'] += 1
            if state['n'] == 1:
                bad = mock.Mock()
                bad.connect.side_effect = ConnectionRefusedError(111, 'refused')
                return bad
            return real_socket(*args, **kwargs)

        begin = time.monotonic()
        with mock.patch('watch_dog.checks.socket.socket', side_effect=fake_socket):
            sock = checks._connect_resolved(infos, time.monotonic() + 2)
        elapsed = time.monotonic() - begin
        try:
            self.assertEqual(sock.getpeername()[1], good_port)
            self.assertLess(elapsed, 1.0)
            self.assertEqual(state['n'], 2)
        finally:
            sock.close()

    def test_expired_budget_skips_further_addresses(self):
        sock = mock.Mock()
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 443))]
        deadline = time.monotonic() - 0.01
        with mock.patch('watch_dog.checks.socket.socket', return_value=sock):
            with self.assertRaises(TimeoutError):
                checks._connect_resolved(infos, deadline)
        sock.connect.assert_not_called()
        sock.settimeout.assert_not_called()
