"""ICMP host lock permissions, concurrency, and stop-during-wait behaviour."""

import errno
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from watch_dog import icmp
from watch_dog.config import load_config
from watch_dog.icmp import acquire_icmp_gate, ping, release_icmp_gate
from watch_dog.runner import run_daemon


class IcmpGateIsolation(unittest.TestCase):
    def setUp(self):
        self._gate_tmp = tempfile.TemporaryDirectory(prefix='wd-icmp-gate-')
        self.addCleanup(self._gate_tmp.cleanup)
        self._prev_override = icmp._gate_dir_override
        icmp._gate_dir_override = self._gate_tmp.name
        self.addCleanup(self._restore_gate_dir)

    def _restore_gate_dir(self):
        icmp._gate_dir_override = self._prev_override


class IcmpGateFileTests(IcmpGateIsolation):
    def test_close_error_does_not_strand_the_address_gate(self):
        address = '127.0.0.9'
        handle = icmp._open_gate_file(icmp._gate_path(address))
        close = handle.close

        def faulty_close():
            close()
            raise OSError(errno.EIO, 'close failed')

        with mock.patch.object(icmp, '_open_gate_file', return_value=handle):
            self.assertIs(acquire_icmp_gate(time.monotonic() + 1, address=address), True)
        with mock.patch.object(handle, 'close', side_effect=faulty_close):
            with self.assertRaises(OSError):
                release_icmp_gate(address=address)
        self.assertIs(acquire_icmp_gate(time.monotonic() + 0.1, address=address), True)
        release_icmp_gate(address=address)

    def test_rejected_descriptor_is_closed_and_preserves_type_error(self):
        path = icmp._gate_path('127.0.0.1')
        path.touch()
        with mock.patch.object(os, 'fstat', return_value=path.parent.stat()) as check:
            with self.assertRaises(OSError) as rejected:
                icmp._open_gate_file(path)
        self.assertEqual(rejected.exception.errno, errno.EINVAL)
        fd, = check.call_args.args
        with self.assertRaises(OSError) as closed:
            os.fstat(fd)
        self.assertEqual(closed.exception.errno, errno.EBADF)

    def test_lock_file_is_world_writable(self):
        path = icmp._gate_path('127.0.0.1')
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        deadline = time.monotonic() + 2
        self.assertTrue(acquire_icmp_gate(deadline, address='127.0.0.1') is True)
        try:
            mode = path.stat().st_mode & 0o777
            # Group/other write bits let a second local UID reopen the same slot file.
            self.assertEqual(mode & 0o022, 0o022, oct(mode))
        finally:
            release_icmp_gate(address='127.0.0.1')

    def test_open_existing_lock_without_creat(self):
        path = icmp._gate_path('10.0.0.1')
        path.write_bytes(b'0')
        path.chmod(0o666)
        opened = []
        real_open = os.open

        def tracking_open(name, flags, *args):
            if Path(name) == path:
                opened.append(flags)
            return real_open(name, flags, *args)

        with mock.patch('watch_dog.icmp.os.open', side_effect=tracking_open):
            handle = icmp._open_gate_file(path)
            handle.close()
        self.assertTrue(opened)
        self.assertFalse(opened[0] & getattr(os, 'O_CREAT', 0x40))

    def test_reopen_does_not_widen_existing_mode(self):
        path = icmp._gate_path('10.0.0.2')
        path.write_bytes(b'0')
        path.chmod(0o600)
        chmod_calls = []
        real_fchmod = getattr(os, 'fchmod', None)

        def tracking_fchmod(fd, mode):
            chmod_calls.append(mode)
            if real_fchmod is not None:
                return real_fchmod(fd, mode)
            return None

        with mock.patch('watch_dog.icmp.os.fchmod', side_effect=tracking_fchmod, create=True):
            handle = icmp._open_gate_file(path)
            handle.close()
        self.assertEqual(chmod_calls, [])
        if sys.platform.startswith('linux'):
            mode = path.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, oct(mode))

    def test_symlink_lock_path_is_rejected(self):
        if not hasattr(os, 'symlink'):
            return
        path = icmp._gate_path('10.0.0.3')
        target = path.parent / 'icmp-target'
        target.write_bytes(b'0')
        if path.exists():
            path.unlink()
        try:
            os.symlink(str(target), str(path))
        except OSError:
            # Windows often blocks symlink creation without elevation.
            return
        with self.assertRaises(OSError):
            icmp._open_gate_file(path)

    def test_second_uid_can_ping_after_first_releases_lock(self):
        require = os.environ.get('WATCHDOG_REQUIRE_MULTI_UID') == '1'
        setpriv = Path('/usr/bin/setpriv')
        ready = (
            sys.platform.startswith('linux')
            and hasattr(os, 'geteuid')
            and os.geteuid() == 0
            and setpriv.is_file()
        )
        if not ready:
            if require:
                self.skipTest('multi-UID ICMP environment is required but missing')
            return
        root = Path(tempfile.mkdtemp(prefix='wd-icmp-uid-'))
        self.addCleanup(lambda: subprocess.run(['rm', '-rf', str(root)], check=False))
        lock_dir = root / 'locks'
        lock_dir.mkdir()
        lock_dir.chmod(0o1777)
        # Numeric UIDs only — no useradd / passwd changes on the host image.
        uids = (47101, 47102)
        script = root / 'once.py'
        script.write_text(
            'import sys\n'
            'from pathlib import Path\n'
            'from watch_dog import icmp\n'
            'from watch_dog.config import load_config\n'
            'from watch_dog.runner import run_once\n'
            'icmp._gate_dir_override = sys.argv[2]\n'
            'cfg = load_config(Path(sys.argv[1]), require_runtime=False)\n'
            'row = run_once(cfg)[0]\n'
            'print(row["status"], row["reason_code"])\n'
            'raise SystemExit(0 if row["status"] == "ok" else 1)\n',
            encoding='utf-8',
        )
        results = []
        for uid in uids:
            journal = root / f'u{uid}.sqlite3'
            cfg = root / f'u{uid}.toml'
            cfg.write_text(
                f'project_id="u{uid}"\njournal_path="{journal.as_posix()}"\n'
                'interval_seconds=60\ngap_seconds=120\n'
                '[[checks]]\nid="loop"\nkind="ping"\nhost="127.0.0.1"\n',
                encoding='utf-8',
            )
            env = dict(os.environ)
            env['PYTHONPATH'] = str(Path(__file__).resolve().parents[2])
            root.chmod(0o1777)
            proc = subprocess.run(
                [
                    str(setpriv),
                    f'--reuid={uid}',
                    f'--regid={uid}',
                    '--clear-groups',
                    '--',
                    sys.executable, str(script), str(cfg), str(lock_dir),
                ],
                capture_output=True, text=True, env=env, timeout=15,
            )
            results.append((uid, proc.returncode, proc.stdout.strip(), proc.stderr[-500:]))
            self.assertEqual(proc.returncode, 0, results)
            self.assertTrue(proc.stdout.strip().startswith('ok '), results)


class IcmpStopDuringGateTests(IcmpGateIsolation):
    def test_dns_error_after_stop_is_interrupted(self):
        stop = threading.Event()

        def lookup(host):
            stop.set()
            raise OSError('lookup failed')

        self.assertEqual(ping('example.test', 1, lookup=lookup, stop=stop).reason_code, 'interrupted')

    def _journal_for_native_error(self, stop_during_exchange):
        root = Path(self._gate_tmp.name)
        journal = root / 'journal.sqlite3'
        config_path = root / 'watch.toml'
        config_path.write_text(
            'project_id="echo"\njournal_path="journal.sqlite3"\n'
            'interval_seconds=5\ngap_seconds=10\n'
            '[[checks]]\nid="echo"\nkind="ping"\nhost="127.0.0.1"\ninterval_seconds=5\n',
            encoding='utf-8',
        )
        config = load_config(config_path, require_runtime=False)
        stop = threading.Event()

        def stop_and_fail(*args):
            if stop_during_exchange:
                stop.set()
            raise PermissionError(errno.EACCES, 'ICMP denied')

        def release_after_completion(address):
            release_icmp_gate(address)
            stop.set()

        if sys.platform == 'win32':
            native = mock.patch.object(icmp.NativeIcmp, 'exchange', side_effect=stop_and_fail)
        else:
            sock = mock.Mock()
            sock.recv.side_effect = stop_and_fail
            native = mock.patch.object(icmp.socket, 'socket', return_value=sock)
        with native, mock.patch.object(icmp, 'release_icmp_gate', release_after_completion):
            daemon = threading.Thread(target=run_daemon, args=(config, stop), daemon=True)
            daemon.start()
            try:
                self.assertTrue(stop.wait(5), 'the probe did not finish its native exchange')
            finally:
                stop.set()
                daemon.join(5)
        self.assertFalse(daemon.is_alive())
        with closing(sqlite3.connect(journal)) as con:
            return con.execute('SELECT status, reason_code FROM intervals').fetchall()

    def test_native_error_after_stop_does_not_reach_journal(self):
        self.assertEqual(self._journal_for_native_error(stop_during_exchange=True), [])

    def test_native_error_before_stop_reaches_journal(self):
        self.assertEqual(self._journal_for_native_error(stop_during_exchange=False),
                         [('unknown', 'icmp_unavailable')])

    def test_linux_reply_received_after_stop_is_interrupted(self):
        stop = threading.Event()
        payload = b'late reply'
        sock = mock.Mock()

        def late_reply(size):
            stop.set()
            return b'\x00\x00\x00\x00\x00\x00\x00\x01' + payload

        sock.recv.side_effect = late_reply
        result = icmp.linux_exchange('127.0.0.1', icmp.socket.AF_INET, 0, payload,
                                     time.monotonic() + 1, socket_factory=lambda *args: sock, stop=stop)
        self.assertEqual(result.reason_code, 'interrupted')

    def test_windows_permission_error_without_stop_remains_unavailable(self):
        api = mock.Mock()
        api.exchange.side_effect = PermissionError(errno.EACCES, 'ICMP denied')
        result = icmp.windows_exchange('127.0.0.1', icmp.socket.AF_INET, 0, b'x', time.monotonic() + 1,
                                       api=api, stop=threading.Event())
        self.assertEqual((result.status, result.reason_code), ('unknown', 'icmp_unavailable'))

    def test_stop_while_waiting_for_gate_does_not_record_timeout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        journal = root / 'journal.sqlite3'
        path = root / 'watch.toml'
        path.write_text(
            'project_id="icmp-stop"\n'
            f'journal_path="{journal.as_posix()}"\n'
            'interval_seconds=5\n'
            'gap_seconds=10\n'
            '[[checks]]\n'
            'id="loop"\n'
            'kind="ping"\n'
            'host="127.0.0.1"\n'
            'interval_seconds=5\n'
            'timeout_seconds=1\n',
            encoding='utf-8',
        )
        config = load_config(path, require_runtime=False)
        self.assertTrue(config.aligned_schedule)
        stop = threading.Event()
        started = threading.Event()
        held = threading.Event()

        def hold_gate():
            self.assertTrue(acquire_icmp_gate(time.monotonic() + 5, address='127.0.0.1') is True)
            held.set()
            started.wait(2)
            time.sleep(0.5)
            release_icmp_gate(address='127.0.0.1')

        holder = threading.Thread(target=hold_gate, daemon=True)
        holder.start()
        self.assertTrue(held.wait(2))

        def on_start(spec, at):
            started.set()
            time.sleep(0.12)
            stop.set()

        daemon = threading.Thread(
            target=run_daemon,
            args=(config, stop),
            kwargs={'on_start': on_start},
            daemon=True,
        )
        begin = time.monotonic()
        daemon.start()
        daemon.join(timeout=5)
        elapsed = time.monotonic() - begin
        holder.join(timeout=5)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(stop.is_set())
        if journal.exists():
            con = sqlite3.connect(journal)
            rows = list(con.execute(
                "SELECT status, reason_code, detail FROM intervals WHERE check_id='loop'",
            ))
            con.close()
            for status, reason, detail in rows:
                self.assertNotEqual(
                    (status, reason),
                    ('fail', 'timeout'),
                    (status, reason, detail),
                )
                self.assertNotIn('before ICMP could start', detail or '')

    def test_real_gate_timeout_without_stop_still_fails(self):
        stop = threading.Event()
        held = acquire_icmp_gate(time.monotonic() + 2, address='127.0.0.1')
        self.assertIs(held, True)
        try:
            result = ping('127.0.0.1', 0.15, stop=stop)
            self.assertEqual((result.status, result.reason_code), ('fail', 'timeout'), result)
            self.assertIn('before ICMP could start', result.detail)
        finally:
            release_icmp_gate(address='127.0.0.1')

    def test_stop_during_dns_does_not_record_name_failure(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        journal = root / 'journal.sqlite3'
        path = root / 'watch.toml'
        path.write_text(
            'project_id="icmp-dns-stop"\n'
            f'journal_path="{journal.as_posix()}"\n'
            'interval_seconds=5\n'
            'gap_seconds=10\n'
            '[[checks]]\n'
            'id="dns"\n'
            'kind="ping"\n'
            'host="slow.fixture"\n'
            'interval_seconds=5\n'
            'timeout_seconds=1\n',
            encoding='utf-8',
        )
        config = load_config(path, require_runtime=False)
        stop = threading.Event()
        entered = threading.Event()

        def slow_lookup(name):
            entered.set()
            time.sleep(4)
            raise OSError('unreachable')

        original = icmp.resolve_host

        def wrapped(host, deadline, lookup=None, stop=None):
            return original(host, deadline, lookup=slow_lookup, stop=stop)

        icmp.resolve_host = wrapped
        self.addCleanup(lambda: setattr(icmp, 'resolve_host', original))

        def on_start(spec, at):
            def arm():
                self.assertTrue(entered.wait(2))
                time.sleep(0.12)
                stop.set()

            threading.Thread(target=arm, daemon=True).start()

        daemon = threading.Thread(
            target=run_daemon,
            args=(config, stop),
            kwargs={'on_start': on_start},
            daemon=True,
        )
        daemon.start()
        daemon.join(timeout=5)
        self.assertTrue(stop.is_set())
        if journal.exists():
            con = sqlite3.connect(journal)
            rows = list(con.execute(
                "SELECT status, reason_code FROM intervals WHERE check_id='dns'",
            ))
            con.close()
            for status, reason in rows:
                self.assertNotEqual((status, reason), ('fail', 'name_not_resolved'))


class IcmpConcurrencyTests(IcmpGateIsolation):
    def test_different_addresses_proceed_in_parallel(self):
        started = threading.Event()
        release_slow = threading.Event()
        healthy = {}

        class SlowApi:
            def exchange(self, ip, family, scope, payload, timeout_ms):
                started.set()
                release_slow.wait(2)
                return ('timeout', b'', 0)

        def slow_lookup(name):
            import socket
            return [
                (socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('127.0.0.2', 0)),
            ]

        def live_lookup(name):
            import socket
            return [
                (socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('127.0.0.1', 0)),
            ]

        def run_slow():
            if sys.platform == 'win32':
                healthy['slow'] = ping('127.0.0.2', 1.5, lookup=slow_lookup, api=SlowApi())
            else:
                class SlowSock:
                    def __init__(self, *a, **k):
                        started.set()

                    def connect(self, *a, **k):
                        return None

                    def send(self, *a, **k):
                        return None

                    def settimeout(self, *a, **k):
                        return None

                    def recv(self, *a, **k):
                        release_slow.wait(2)
                        raise TimeoutError

                    def close(self):
                        return None

                healthy['slow'] = ping(
                    '127.0.0.2', 1.5, lookup=slow_lookup, socket_factory=lambda *a, **k: SlowSock(),
                )

        def run_live():
            self.assertTrue(started.wait(2))
            begin = time.monotonic()
            if sys.platform == 'win32':
                result = ping('127.0.0.1', 0.8, lookup=live_lookup)
            else:
                result = ping('127.0.0.1', 0.8, lookup=live_lookup)
            healthy['live'] = result
            healthy['live_elapsed'] = time.monotonic() - begin

        slow_thread = threading.Thread(target=run_slow, daemon=True)
        live_thread = threading.Thread(target=run_live, daemon=True)
        slow_thread.start()
        live_thread.start()
        live_thread.join(timeout=3)
        release_slow.set()
        slow_thread.join(timeout=3)
        self.assertIn('live', healthy)
        self.assertEqual((healthy['live'].status, healthy['live'].reason_code), ('ok', 'reachable'), healthy)
        self.assertLess(healthy['live_elapsed'], 0.75)
        # Slow attempt was waiting while the other address finished.
        self.assertTrue(started.is_set())

    def test_stop_during_echo_wait_does_not_record_timeout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        journal = root / 'journal.sqlite3'
        path = root / 'watch.toml'
        path.write_text(
            'project_id="icmp-echo-stop"\n'
            f'journal_path="{journal.as_posix()}"\n'
            'interval_seconds=5\n'
            'gap_seconds=10\n'
            '[[checks]]\n'
            'id="echo"\n'
            'kind="ping"\n'
            'host="127.0.0.1"\n'
            'interval_seconds=5\n'
            'timeout_seconds=2\n',
            encoding='utf-8',
        )
        config = load_config(path, require_runtime=False)
        stop = threading.Event()
        entered = threading.Event()

        if sys.platform == 'win32':
            class BlockingApi:
                def exchange(self, ip, family, scope, payload, timeout_ms):
                    entered.set()
                    time.sleep(min(timeout_ms / 1000.0, 2.0))
                    return ('timeout', b'', 0)

            original_win = icmp.windows_exchange

            def wrapped_win(ip, family, scope, payload, deadline, api=None, stop=None):
                return original_win(ip, family, scope, payload, deadline, api=BlockingApi(), stop=stop)

            icmp.windows_exchange = wrapped_win
            self.addCleanup(lambda: setattr(icmp, 'windows_exchange', original_win))
        else:
            original_linux = icmp.linux_exchange

            class BlockingSock:
                def connect(self, *a, **k):
                    return None

                def send(self, *a, **k):
                    entered.set()
                    return None

                def settimeout(self, *a, **k):
                    return None

                def recv(self, *a, **k):
                    time.sleep(0.05)
                    raise TimeoutError

                def close(self):
                    return None

            def wrapped_linux(ip, family, scope, payload, deadline, socket_factory=None, stop=None):
                return original_linux(
                    ip, family, scope, payload, deadline,
                    socket_factory=lambda *a, **k: BlockingSock(), stop=stop,
                )

            icmp.linux_exchange = wrapped_linux
            self.addCleanup(lambda: setattr(icmp, 'linux_exchange', original_linux))

        def on_start(spec, at):
            def arm():
                self.assertTrue(entered.wait(2))
                time.sleep(0.12)
                stop.set()

            threading.Thread(target=arm, daemon=True).start()

        daemon = threading.Thread(
            target=run_daemon,
            args=(config, stop),
            kwargs={'on_start': on_start},
            daemon=True,
        )
        daemon.start()
        daemon.join(timeout=5)
        self.assertTrue(stop.is_set())
        if journal.exists():
            con = sqlite3.connect(journal)
            rows = list(con.execute(
                "SELECT status, reason_code, detail FROM intervals WHERE check_id='echo'",
            ))
            con.close()
            for status, reason, detail in rows:
                self.assertNotEqual((status, reason), ('fail', 'timeout'), (status, reason, detail))

    def test_stop_keeps_same_address_gate_until_native_exchange_ends(self):
        if sys.platform != 'win32':
            return
        entered = threading.Event()
        release_native = threading.Event()
        stop = threading.Event()
        first_done = threading.Event()
        overlap = {'acquired_while_native': False}

        class BlockingApi:
            def exchange(self, ip, family, scope, payload, timeout_ms):
                entered.set()
                release_native.wait(2)
                return ('timeout', b'', 0)

        def lookup(name):
            import socket
            return [(socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('127.0.0.1', 0))]

        def run_first():
            result = ping('127.0.0.1', 2.0, lookup=lookup, api=BlockingApi(), stop=stop)
            first_done.set()
            overlap['first'] = result

        first = threading.Thread(target=run_first, daemon=True)
        first.start()
        self.assertTrue(entered.wait(2))
        stop.set()
        # While native exchange is still running, the same address must stay locked.
        begin = time.monotonic()
        second_gate = acquire_icmp_gate(time.monotonic() + 0.25, address='127.0.0.1')
        waited = time.monotonic() - begin
        if second_gate is True:
            overlap['acquired_while_native'] = True
            release_icmp_gate(address='127.0.0.1')
        release_native.set()
        first.join(timeout=3)
        self.assertTrue(first_done.wait(1))
        self.assertEqual(
            (overlap['first'].status, overlap['first'].reason_code),
            ('unknown', 'interrupted'),
            overlap,
        )
        self.assertFalse(overlap['acquired_while_native'])
        self.assertGreaterEqual(waited, 0.2)
        # After the first attempt finishes, the address slot is free again.
        self.assertIs(acquire_icmp_gate(time.monotonic() + 1, address='127.0.0.1'), True)
        release_icmp_gate(address='127.0.0.1')

