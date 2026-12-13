"""One ICMP echo per check. Linux uses datagram sockets; Windows uses the system API."""

import errno
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
import threading
import time

from .model import ProbeResult


PAYLOAD_BYTES = 32
_IP_SUCCESS = 0
_IP_REQ_TIMED_OUT = 11010
_ERROR_ACCESS_DENIED = 5
# Serialize echo exchanges per destination address so different IPs may proceed
# in parallel while same-address probes still wait for one shared host-wide slot.
_GATE_META = threading.Lock()
_GATES = {}
_FILES = {}
# Tests may point locks at an isolated directory instead of the process temp root.
_gate_dir_override = None


def note_measured(value):
    from .checks import note_measured as remember
    remember(value)


def _gate_dir():
    if _gate_dir_override is not None:
        return Path(_gate_dir_override)
    return Path(tempfile.gettempdir())


def _gate_key(address):
    text = address if address is not None else '_'
    return ''.join(ch if ch.isalnum() or ch in '._-' else '_' for ch in text)[:120] or '_'


def _gate_path(address=None):
    return _gate_dir() / f'watch-dog-icmp-{_gate_key(address)}.lock'


def _thread_gate(address):
    key = _gate_key(address)
    with _GATE_META:
        lock = _GATES.get(key)
        if lock is None:
            lock = threading.Lock()
            _GATES[key] = lock
        return key, lock


def _open_flags(create=False):
    flags = os.O_RDWR
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    # Refuse to follow a symlink planted in a shared temp directory.
    flags |= getattr(os, 'O_NOFOLLOW', 0)
    flags |= getattr(os, 'O_CLOEXEC', 0)
    return flags


def _require_regular_file(fd, path):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, f'ICMP lock is not a regular file: {path}')


def _reject_unsafe_path(path):
    """Refuse symlinks and non-files before open (also covers platforms without O_NOFOLLOW)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, f'ICMP lock path is a symlink: {path}')
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, f'ICMP lock is not a regular file: {path}')


def _open_gate_file(path):
    """Open the per-address lock file safely for shared UIDs.

    Existing inodes are opened without O_CREAT and without changing mode.
    Only a newly created file receives mode 0666 so another local UID can attach.
    Linux sticky dirs with fs.protected_regular refuse O_CREAT on another user's
    file; RDWR on an existing world-writable regular file remains allowed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _reject_unsafe_path(path)
    created = False

    def open_lock(name, _flags):
        nonlocal created
        try:
            return os.open(name, _open_flags())
        except FileNotFoundError:
            pass
        try:
            fd = os.open(name, _open_flags(create=True), 0o666)
            created = True
            return fd
        except FileExistsError:
            _reject_unsafe_path(path)
            return os.open(name, _open_flags())

    handle = open(path, 'r+b', buffering=0, opener=open_lock)
    try:
        fd = handle.fileno()
        _require_regular_file(fd, path)
        if created and hasattr(os, 'fchmod'):
            os.fchmod(fd, 0o666)
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b'0')
        handle.seek(0)
    except BaseException:
        handle.close()
        raise
    return handle


def acquire_icmp_gate(deadline, stop=None, address=None):
    """Wait for the per-address ICMP slot.

    Returns True when held, False on deadline, 'stopped' when `stop` is set.
    """
    key, lock = _thread_gate(address)
    while True:
        if stop is not None and stop.is_set():
            return 'stopped'
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        if lock.acquire(timeout=min(0.05, left)):
            break
    handle = None
    transferred = False
    try:
        handle = _open_gate_file(_gate_path(address))
        while True:
            if stop is not None and stop.is_set():
                return 'stopped'
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                time.sleep(min(0.02, left))
            else:
                _FILES[key] = (handle, lock)
                transferred = True
                return True
    finally:
        if not transferred:
            try:
                if handle is not None:
                    handle.close()
            finally:
                lock.release()


def release_icmp_gate(address=None):
    key = _gate_key(address)
    held = _FILES.pop(key, None)
    if held is None:
        return
    handle, lock = held
    try:
        with handle:
            try:
                if os.name == 'nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        lock.release()


def checksum(data):
    if len(data) % 2:
        data += b'\x00'
    total = 0
    for index in range(0, len(data), 2):
        total += int.from_bytes(data[index:index + 2], 'big')
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def echo_payload():
    # Ident and random bytes make a reply from another request fail the match.
    body = b'watchdog-ping' + os.urandom(8)
    return body + b'\x00' * (PAYLOAD_BYTES - len(body))


def echo_request(ident, seq, payload, *, ipv6=False):
    kind = 128 if ipv6 else 8
    header = struct.pack('!BBHHH', kind, 0, 0, ident & 0xFFFF, seq & 0xFFFF)
    if ipv6:
        # SOCK_DGRAM ICMPV6 checksum is filled by the kernel when this field is zero.
        return header + payload
    return struct.pack('!BBHHH', kind, 0, checksum(header + payload), ident & 0xFFFF, seq & 0xFFFF) + payload


def reply_matches(packet, ident, seq, payload, *, ipv6=False):
    """True for this echo. The identifier may be rewritten by a Linux ping socket."""
    if not isinstance(packet, (bytes, bytearray)) or len(packet) < 8:
        return False
    kind, code, _chk, _rid, rseq = struct.unpack('!BBHHH', packet[:8])
    expected = 129 if ipv6 else 0
    if kind != expected or code != 0 or rseq != (seq & 0xFFFF):
        return False
    body = packet[8:8 + len(payload)]
    return body == payload


def select_address(infos):
    """IPv4 before IPv6, then the lowest binary address, then the lower IPv6 scope.

    getaddrinfo order is not stable, so the choice is sorted instead of first-listed.
    Duplicate addresses collapse to one. Returns (family, ip, scope, sockaddr) or None.
    """
    chosen = {}
    for family, _socktype, _proto, _canon, sockaddr in infos:
        if family == socket.AF_INET:
            ip = sockaddr[0]
            key = (0, socket.inet_pton(socket.AF_INET, ip), 0)
        elif family == socket.AF_INET6:
            ip = sockaddr[0]
            scope = sockaddr[3] if len(sockaddr) > 3 else 0
            bare = ip.split('%', 1)[0]
            key = (1, socket.inet_pton(socket.AF_INET6, bare), int(scope or 0))
        else:
            continue
        chosen.setdefault(key, (family, ip, int(key[2]), sockaddr))
    if not chosen:
        return None
    return chosen[min(chosen)]


def _permission(exc):
    number = getattr(exc, 'errno', None)
    if isinstance(exc, PermissionError) or number in (errno.EACCES, errno.EPERM, _ERROR_ACCESS_DENIED):
        return ProbeResult('unknown', 'icmp_unavailable', 'ICMP is not permitted for this process')
    return None


def _unsupported(exc=None):
    if exc is not None:
        number = getattr(exc, 'errno', None)
        if number not in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, getattr(errno, 'EOPNOTSUPP', None)):
            return None
    return ProbeResult('unknown', 'icmp_unavailable', 'ICMP is not supported on this operating system')


def resolve_host(host, deadline, lookup=None, stop=None):
    lookup = lookup or (lambda name: socket.getaddrinfo(name, None, socket.AF_UNSPEC, socket.SOCK_DGRAM))
    if isinstance(host, str) and host.startswith('[') and host.endswith(']') and len(host) > 2:
        host = host[1:-1]
    if stop is not None and stop.is_set():
        return 'stopped'
    box = {}

    def work():
        try:
            infos = lookup(host)
        except OSError:
            infos = None
        box['answer'] = 'stopped' if stop is not None and stop.is_set() else infos

    thread = threading.Thread(target=work, name='watch-dog-resolve', daemon=True)
    thread.start()
    while thread.is_alive() and 'answer' not in box:
        if stop is not None and stop.is_set():
            return 'stopped'
        left = deadline - time.monotonic()
        if left <= 0:
            return 'deadline'
        thread.join(min(0.05, left))
    answer = box.get('answer')
    if answer == 'stopped':
        return 'stopped'
    return select_address(answer or ()) or 'error'


def collect_reply(sock, ident, seq, payload, deadline, *, ipv6=False, stop=None):
    while True:
        if stop is not None and stop.is_set():
            return 'stopped'
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        sock.settimeout(min(0.05, left))
        try:
            packet = sock.recv(2048)
        except TimeoutError:
            continue
        if stop is not None and stop.is_set():
            return 'stopped'
        if reply_matches(packet, ident, seq, payload, ipv6=ipv6):
            return packet


def linux_exchange(ip, family, scope, payload, deadline, socket_factory=None, stop=None):
    socket_factory = socket_factory or socket.socket
    proto = socket.IPPROTO_ICMPV6 if family == socket.AF_INET6 else socket.IPPROTO_ICMP
    sock = None
    try:
        if stop is not None and stop.is_set():
            return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
        sock = socket_factory(family, socket.SOCK_DGRAM, proto)
        if family == socket.AF_INET6:
            sock.connect((ip.split('%', 1)[0], 0, 0, int(scope or 0)))
        else:
            sock.connect((ip, 0))
        ident = int.from_bytes(os.urandom(2), 'big')
        packet = echo_request(ident, 1, payload, ipv6=family == socket.AF_INET6)
        if stop is not None and stop.is_set():
            return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
        if deadline - time.monotonic() <= 0:
            return ProbeResult('fail', 'timeout', 'Check deadline expired before the echo was sent')
        started = time.monotonic()
        sock.send(packet)
        reply = collect_reply(
            sock, ident, 1, payload, deadline, ipv6=family == socket.AF_INET6, stop=stop,
        )
        if reply == 'stopped':
            return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
        if reply is None:
            return ProbeResult('fail', 'timeout', f'No ICMP echo reply; address={ip}')
        rtt = int((time.monotonic() - started) * 1000)
        note_measured(rtt)
        return ProbeResult('ok', 'reachable', f'rtt_ms={rtt}; address={ip}')
    except OSError as exc:
        if stop is not None and stop.is_set():
            return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
        mapped = _permission(exc) or _unsupported(exc)
        if mapped is not None:
            return mapped
        raise
    finally:
        if sock is not None:
            sock.close()


def _success(rtt, address):
    note_measured(int(rtt))
    return ProbeResult('ok', 'reachable', f'rtt_ms={int(rtt)}; address={address}')


def interpret_exchange(kind, echoed, payload, rtt, address):
    if kind == 'permission':
        return ProbeResult('unknown', 'icmp_unavailable', 'ICMP is not permitted for this process')
    if kind == 'unsupported':
        return ProbeResult('unknown', 'icmp_unavailable', 'ICMP is not supported on this operating system')
    if kind == 'timeout' or (kind == 'ok' and echoed not in (b'', payload)):
        return ProbeResult('fail', 'timeout', f'No ICMP echo reply; address={address}')
    if kind == 'ok':
        return _success(rtt, address)
    return ProbeResult('fail', 'unreachable', f'ICMP destination unreachable; address={address}')


class NativeIcmp:
    def exchange(self, ip, family, scope, payload, timeout_ms):
        if family == socket.AF_INET6:
            return _windows_v6(ip, scope, payload, timeout_ms)
        return _windows_v4(ip, payload, timeout_ms)


def windows_exchange(ip, family, scope, payload, deadline, api=None, stop=None):
    if stop is not None and stop.is_set():
        return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
    left_ms = int((deadline - time.monotonic()) * 1000)
    if left_ms < 1:
        return ProbeResult('fail', 'timeout', 'Check deadline expired before the echo was sent')
    api = api or NativeIcmp()
    # The probe owns the address gate throughout this bounded native call.
    # Observe cancellation at completion, before interpreting either outcome.
    try:
        kind, echoed, rtt = api.exchange(ip, family, scope, payload, left_ms)
    except OSError as exc:
        if stop is not None and stop.is_set():
            return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
        mapped = _permission(exc) or _unsupported(exc)
        if mapped is not None:
            return mapped
        raise
    if stop is not None and stop.is_set():
        return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
    return interpret_exchange(kind, echoed, payload, rtt, ip)


def _library():
    return ctypes_windll()


def ctypes_windll():
    import ctypes
    from ctypes import wintypes
    library = ctypes.WinDLL('iphlpapi', use_last_error=True)
    library.IcmpCreateFile.restype = wintypes.HANDLE
    library.Icmp6CreateFile.restype = wintypes.HANDLE
    library.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
    library.IcmpCloseHandle.restype = wintypes.BOOL
    library.IcmpSendEcho.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.WORD,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
    ]
    library.IcmpSendEcho.restype = wintypes.DWORD
    return library


def _invalid_handle(handle):
    return handle is None or handle == ctypes_handle_invalid()


def ctypes_handle_invalid():
    import ctypes
    return ctypes.c_void_p(-1).value


def _windows_v4(ip, payload, timeout_ms):
    import ctypes
    from ctypes import wintypes
    library = _library()
    handle = library.IcmpCreateFile()
    if _invalid_handle(handle):
        _raise_last('IcmpCreateFile')
    request = ctypes.create_string_buffer(payload, len(payload))

    class Options(ctypes.Structure):
        _fields_ = [
            ('Ttl', ctypes.c_ubyte), ('Tos', ctypes.c_ubyte), ('Flags', ctypes.c_ubyte),
            ('OptionsSize', ctypes.c_ubyte), ('OptionsData', ctypes.c_void_p),
        ]

    class Reply(ctypes.Structure):
        _fields_ = [
            ('Address', wintypes.DWORD), ('Status', wintypes.DWORD), ('RoundTripTime', wintypes.DWORD),
            ('DataSize', wintypes.WORD), ('Reserved', wintypes.WORD), ('Data', ctypes.c_void_p),
            ('Options', Options),
        ]

    size = ctypes.sizeof(Reply) + len(payload) + 16
    buffer = ctypes.create_string_buffer(size)
    address = struct.unpack('<I', socket.inet_aton(ip))[0]
    try:
        count = library.IcmpSendEcho(
            handle, address, request, len(payload), None, buffer, size, timeout_ms,
        )
        if count == 0:
            return _windows_failure()
        reply = Reply.from_buffer(buffer)
        echoed = b''
        if reply.DataSize and reply.Data:
            echoed = ctypes.string_at(reply.Data, reply.DataSize)
        return _windows_status(reply.Status, echoed, reply.RoundTripTime)
    finally:
        library.IcmpCloseHandle(handle)


def _windows_v6(ip, scope, payload, timeout_ms):
    import ctypes
    from ctypes import wintypes
    library = _library()
    handle = library.Icmp6CreateFile()
    if _invalid_handle(handle):
        _raise_last('Icmp6CreateFile')

    class SockAddr(ctypes.Structure):
        _fields_ = [
            ('sin6_family', wintypes.USHORT), ('sin6_port', wintypes.USHORT),
            ('sin6_flowinfo', wintypes.ULONG), ('sin6_addr', ctypes.c_ubyte * 16),
            ('sin6_scope_id', wintypes.ULONG),
        ]

    class Address(ctypes.Structure):
        _fields_ = [
            ('sin6_port', wintypes.USHORT), ('sin6_flowinfo', wintypes.ULONG),
            ('sin6_addr', ctypes.c_ubyte * 16), ('sin6_scope_id', wintypes.ULONG),
        ]

    class Reply(ctypes.Structure):
        _fields_ = [
            ('Address', Address), ('Status', wintypes.ULONG), ('RoundTripTime', ctypes.c_uint),
        ]

    dest = SockAddr()
    dest.sin6_family = socket.AF_INET6
    raw = socket.inet_pton(socket.AF_INET6, ip.split('%', 1)[0])
    dest.sin6_addr[:] = raw
    dest.sin6_scope_id = int(scope or 0)
    source = SockAddr()
    source.sin6_family = socket.AF_INET6
    request = ctypes.create_string_buffer(payload, len(payload))
    size = ctypes.sizeof(Reply) + len(payload) + 16
    buffer = ctypes.create_string_buffer(size)
    library.Icmp6SendEcho2.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(SockAddr), ctypes.POINTER(SockAddr), ctypes.c_void_p, wintypes.WORD,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
    ]
    library.Icmp6SendEcho2.restype = wintypes.DWORD
    try:
        count = library.Icmp6SendEcho2(
            handle, None, None, None, ctypes.byref(source), ctypes.byref(dest),
            request, len(payload), None, buffer, size, timeout_ms,
        )
        if count == 0:
            return _windows_failure()
        reply = Reply.from_buffer(buffer)
        echoed = bytes(buffer.raw[ctypes.sizeof(Reply):ctypes.sizeof(Reply) + len(payload)])
        return _windows_status(reply.Status, echoed, reply.RoundTripTime)
    finally:
        library.IcmpCloseHandle(handle)


def _raise_last(where):
    import ctypes
    err = ctypes.get_last_error()
    if err == _ERROR_ACCESS_DENIED:
        raise PermissionError(err, where)
    raise OSError(err, where)


def _windows_failure():
    import ctypes
    err = ctypes.get_last_error()
    if err == _ERROR_ACCESS_DENIED:
        raise PermissionError(err, 'IcmpSendEcho')
    if err == _IP_REQ_TIMED_OUT:
        return ('timeout', b'', 0)
    if err in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT):
        raise OSError(err, 'ICMP')
    return ('unreachable', b'', 0)


def _windows_status(status, echoed, rtt):
    if status == _IP_SUCCESS:
        return ('ok', bytes(echoed), int(rtt))
    if status == _IP_REQ_TIMED_OUT:
        return ('timeout', b'', int(rtt))
    return ('unreachable', b'', int(rtt))


def ping(host, timeout, *, lookup=None, socket_factory=None, api=None, stop=None):
    note_measured(None)
    deadline = time.monotonic() + float(timeout)
    if stop is not None and stop.is_set():
        return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
    found = resolve_host(host, deadline, lookup, stop=stop)
    if found == 'stopped':
        return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
    if found == 'deadline':
        return ProbeResult('fail', 'name_not_resolved', 'Host name did not resolve before the deadline')
    if found == 'error':
        return ProbeResult('fail', 'name_not_resolved', 'Host name did not resolve')
    family, ip, scope, _sockaddr = found
    payload = echo_payload()
    # Different destination addresses may echo in parallel. Same-address probes
    # still share one host-wide lock so overlapping waits do not steal replies.
    gate = acquire_icmp_gate(deadline, stop, address=ip)
    if gate == 'stopped':
        return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
    if not gate:
        return ProbeResult('fail', 'timeout', 'Check deadline expired before ICMP could start')
    try:
        if stop is not None and stop.is_set():
            return ProbeResult('unknown', 'interrupted', 'Probe interrupted before a result')
        if sys.platform == 'win32':
            return windows_exchange(ip, family, scope, payload, deadline, api, stop=stop)
        if sys.platform.startswith('linux'):
            return linux_exchange(ip, family, scope, payload, deadline, socket_factory, stop=stop)
        return ProbeResult('unknown', 'icmp_unavailable', 'ICMP is not supported on this operating system')
    finally:
        release_icmp_gate(address=ip)
