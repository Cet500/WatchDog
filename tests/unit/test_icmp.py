import socket
import struct
import time
import unittest
from pathlib import Path

from watch_dog.icmp import (
    echo_request, interpret_exchange, linux_exchange, ping, reply_matches, resolve_host, select_address,
)
from watch_dog.model import ProbeResult


def _reply(seq, payload, ident=7):
    return struct.pack('!BBHHH', 0, 0, 0, ident, seq) + payload


class AddressTests(unittest.TestCase):
    def test_ipv4_wins_and_the_lowest_address_is_stable(self):
        infos = [
            (socket.AF_INET6, socket.SOCK_DGRAM, 0, '', ('2001:db8::2', 0, 0, 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('10.1.0.2', 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('10.0.0.1', 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('10.0.0.1', 0)),
            (socket.AF_INET6, socket.SOCK_DGRAM, 0, '', ('2001:db8::1', 0, 0, 4)),
            (socket.AF_INET6, socket.SOCK_DGRAM, 0, '', ('2001:db8::1', 0, 0, 1)),
        ]
        family, ip, scope, _sockaddr = select_address(infos)
        self.assertEqual((family, ip, scope), (socket.AF_INET, '10.0.0.1', 0))
        v6 = [item for item in infos if item[0] == socket.AF_INET6]
        family, ip, scope, _sockaddr = select_address(v6)
        self.assertEqual((family, ip, scope), (socket.AF_INET6, '2001:db8::1', 1))

    def test_foreign_reply_is_not_this_request(self):
        payload = b'a' * 32
        self.assertTrue(reply_matches(_reply(1, payload), 4, 1, payload))
        self.assertFalse(reply_matches(_reply(1, b'b' * 32), 4, 1, payload))
        self.assertFalse(reply_matches(_reply(2, payload), 4, 1, payload))
        self.assertFalse(reply_matches(echo_request(4, 1, payload), 4, 1, payload))


class ExchangeTests(unittest.TestCase):
    def test_permission_does_not_send_and_timeout_ignores_a_foreign_reply(self):
        sent = []

        def denied(*_args, **_kwargs):
            raise PermissionError(1, 'denied')

        result = linux_exchange('127.0.0.1', socket.AF_INET, 0, b'a' * 32, time.monotonic() + 1, denied)
        self.assertEqual((result.status, result.reason_code), ('unknown', 'icmp_unavailable'))
        self.assertIn('not permitted', result.detail)
        self.assertEqual(sent, [])

        payload = b'c' * 32

        class Sock:
            def connect(self, _addr):
                pass

            def send(self, data):
                sent.append(data)

            def settimeout(self, _value):
                pass

            def recv(self, _size):
                if not sent:
                    raise AssertionError('recv before send')
                if len(sent) == 1 and not hasattr(self, 'gave_foreign'):
                    self.gave_foreign = True
                    return _reply(1, b'd' * 32)
                raise TimeoutError

            def close(self):
                sent.append(b'closed')

        result = linux_exchange(
            '127.0.0.1', socket.AF_INET, 0, payload, time.monotonic() + 1, lambda *_a, **_k: Sock(),
        )
        self.assertEqual(result.reason_code, 'timeout')
        self.assertIn('No ICMP echo reply', result.detail)
        self.assertTrue(any(item == b'closed' for item in sent))

    def test_matching_reply_records_rtt(self):
        payload = b'e' * 32

        class Sock:
            def connect(self, _addr):
                pass

            def send(self, _data):
                pass

            def settimeout(self, _value):
                pass

            def recv(self, _size):
                return _reply(1, payload, ident=99)

            def close(self):
                pass

        from watch_dog import checks
        result = linux_exchange(
            '127.0.0.1', socket.AF_INET, 0, payload, time.monotonic() + 1, lambda *_a, **_k: Sock(),
        )
        self.assertEqual(result.status, 'ok')
        self.assertEqual(checks.measured_ms, int(result.detail.split('rtt_ms=')[1].split(';')[0]))

    def test_status_mapping_keeps_permission_timeout_and_other_reply_apart(self):
        payload = b'f' * 32
        self.assertEqual(interpret_exchange('permission', b'', payload, 0, '127.0.0.1').reason_code, 'icmp_unavailable')
        self.assertEqual(interpret_exchange('unsupported', b'', payload, 0, '127.0.0.1').reason_code, 'icmp_unavailable')
        self.assertIn('not supported', interpret_exchange('unsupported', b'', payload, 0, '127.0.0.1').detail)
        missed = interpret_exchange('timeout', b'', payload, 0, '127.0.0.1')
        foreign = interpret_exchange('ok', b'other-request-payload', payload, 4, '127.0.0.1')
        self.assertEqual(missed.reason_code, foreign.reason_code)
        self.assertNotEqual(missed.reason_code, 'name_not_resolved')
        self.assertEqual(interpret_exchange('ok', payload, payload, 3, '127.0.0.1').status, 'ok')
        self.assertEqual(interpret_exchange('unreachable', b'', payload, 0, '10.0.0.1').reason_code, 'unreachable')

    def test_name_resolution_has_its_own_deadline(self):
        def slow(_host):
            time.sleep(0.4)
            raise socket.gaierror('slow')

        started = time.monotonic()
        result = ping('slow.test', 0.1, lookup=slow)
        self.assertLess(time.monotonic() - started, 0.3)
        self.assertEqual(result.reason_code, 'name_not_resolved')
        self.assertIn('deadline', result.detail)
        self.assertEqual(resolve_host('missing.invalid', time.monotonic() + 1, lambda _host: (_ for _ in ()).throw(socket.gaierror(1, 'no'))), 'error')


class LiveIcmpTests(unittest.TestCase):
    def test_ipv4_loopback_and_unresolvable_name(self):
        result = ping('127.0.0.1', 2)
        self.assertEqual(result.status, 'ok', result.detail)
        self.assertIn('address=127.0.0.1', result.detail)
        missing = ping('watchdog.invalid', 2)
        self.assertEqual(missing.reason_code, 'name_not_resolved')
        self.assertNotEqual(missing.reason_code, result.reason_code)

    def test_ipv6_loopback_when_it_is_up(self):
        try:
            probe = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            probe.bind(('::1', 0))
            probe.close()
        except OSError:
            self.skipTest('IPv6 loopback is not enabled')
        result = ping('::1', 2)
        self.assertEqual(result.status, 'ok', result.detail)
        self.assertIn('address=::1', result.detail)

    def test_disabled_ping_does_not_run_and_a_failure_leaves_the_neighbour(self):
        from watch_dog.config import load_config
        from watch_dog.runner import run_check, run_once
        import watch_dog.runner as runner
        root = Path(self.id().replace('.', '_'))
        # Temporary directory keeps the journal away from the repo.
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'watch.toml'
        path.write_text(
            'project_id="icmp"\njournal_path="journal.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="quiet"\nkind="ping"\nhost="127.0.0.1"\nenabled=false\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\n',
            encoding='utf-8',
        )
        calls = []
        original = run_check

        def spy(spec, stop=None):
            calls.append(spec.id)
            return original(spec, stop)

        runner.run_check = spy
        self.addCleanup(setattr, runner, 'run_check', original)
        disabled = run_once(load_config(path))
        self.assertEqual(calls, ['disk'])
        self.assertEqual(disabled[0]['reason_code'], 'config_disabled')
        self.assertEqual(disabled[1]['status'], 'ok')

        path.write_text(
            'project_id="icmp"\njournal_path="journal.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="missing"\nkind="ping"\nhost="watchdog.invalid"\n'
            '[[checks]]\nid="disk"\nkind="disk"\npath="."\n',
            encoding='utf-8',
        )
        results = run_once(load_config(path))
        self.assertEqual(results[0]['reason_code'], 'name_not_resolved')
        self.assertEqual(results[1]['status'], 'ok')

    def test_worker_duration_is_the_rtt(self):
        import tempfile
        from watch_dog.config import load_config
        from watch_dog.runner import run_once
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'watch.toml'
        path.write_text(
            'project_id="icmp"\njournal_path="journal.sqlite3"\ninterval_seconds=60\ngap_seconds=120\n'
            '[[checks]]\nid="loop"\nkind="ping"\nhost="127.0.0.1"\n',
            encoding='utf-8',
        )
        result = run_once(load_config(path))[0]
        self.assertEqual(result['status'], 'ok', result)
        rtt = int(result['detail'].split('rtt_ms=')[1].split(';')[0])
        self.assertEqual(result['duration_ms'], rtt)

    def test_parallel_pings_share_one_exchange_and_all_succeed(self):
        import concurrent.futures
        from watch_dog.config import load_config
        from watch_dog.runner import run_check

        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'watch.toml'
        path.write_text(
            'project_id="icmp"\njournal_path="journal.sqlite3"\ninterval_seconds=5\ngap_seconds=10\n'
            '[[checks]]\nid="a"\nkind="ping"\nhost="127.0.0.1"\n'
            '[[checks]]\nid="b"\nkind="ping"\nhost="127.0.0.1"\n'
            '[[checks]]\nid="c"\nkind="ping"\nhost="127.0.0.1"\n'
            '[[checks]]\nid="d"\nkind="ping"\nhost="127.0.0.1"\n',
            encoding='utf-8',
        )
        specs = load_config(path).checks

        def one(spec):
            result, duration = run_check(spec)
            return result.status, result.reason_code, duration

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(one, specs))
        self.assertEqual([status for status, _reason, _duration in rows], ['ok', 'ok', 'ok', 'ok'], rows)
        self.assertTrue(all(duration is not None for _status, _reason, duration in rows), rows)

    def test_parallel_ping_rtt_survives_neighbor_reset(self):
        """A second in-process ping must not clear the first attempt's RTT."""
        import threading
        from watch_dog import checks
        from watch_dog import runner
        from watch_dog.config import CheckSpec
        from watch_dog.model import ProbeResult

        first_done = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        real_safe = runner.safe_probe
        lock = threading.Lock()
        order = []

        def gated_safe(kind, options, timeout, stop=None):
            with lock:
                order.append(threading.current_thread().name)
                first = len(order) == 1
            if first:
                checks.note_measured(0)
                first_done.set()
                self.assertTrue(second_started.wait(2))
                # Neighbor already entered safe_probe and cleared its own slot.
                self.assertTrue(release_first.wait(2))
                return ProbeResult('ok', 'reachable', 'rtt_ms=0; address=127.0.0.1')
            second_started.set()
            self.assertTrue(first_done.wait(2))
            checks.note_measured(None)
            release_first.set()
            return ProbeResult('fail', 'timeout', 'No ICMP echo reply; address=127.0.0.1')

        spec_a = CheckSpec(
            'a', 'ping', True, 1.0, None, 'def-a', {'host': '127.0.0.1'}, 5.0, True,
        )
        spec_b = CheckSpec(
            'b', 'ping', True, 1.0, 50.0, 'def-b', {'host': '127.0.0.1'}, 5.0, True,
        )
        results = {}

        def run(label, spec):
            result, duration = runner.run_check(spec)
            results[label] = (result.status, result.reason_code, duration, result.detail)

        runner.safe_probe = gated_safe
        try:
            threads = [
                threading.Thread(target=run, args=('a', spec_a), name='ping-a'),
                threading.Thread(target=run, args=('b', spec_b), name='ping-b'),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
        finally:
            runner.safe_probe = real_safe
        self.assertEqual(results['a'][0], 'ok', results)
        self.assertEqual(results['a'][2], 0, results)
        self.assertIn('rtt_ms=0', results['a'][3])
        self.assertEqual(results['b'][0], 'fail', results)
        self.assertIsNone(results['b'][2], results)


if __name__ == '__main__':
    unittest.main()
