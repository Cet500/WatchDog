"""Docker Engine list and one-shot stats.

A successful full list is what confirms that a container is gone.
An API failure, including access denied, is a skipped poll and does not
invent absences. A missing stats field is unavailable, not zero.
"""
from dataclasses import dataclass
import json
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed


class DockerError(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class ContainerObservation:
    container_id: str
    name: str
    started_at: str | None
    running: bool
    cpu_seconds: float | None = None
    memory_bytes: int | None = None
    read_bytes: int | None = None
    write_bytes: int | None = None
    rx_bytes: int | None = None
    tx_bytes: int | None = None


@dataclass(frozen=True)
class DockerPoll:
    state: str
    containers: tuple
    detail: str | None = None
    list_complete: bool = False


def parse_container_list(payload):
    if not isinstance(payload, list):
        raise DockerError('invalid')
    rows = []
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get('Id'), str) or not item['Id']:
            raise DockerError('invalid')
        names = item.get('Names') or []
        name = names[0].lstrip('/') if names and isinstance(names[0], str) else item['Id'][:12]
        state = item.get('State')
        rows.append((item['Id'], name, state == 'running'))
    return tuple(rows)


def parse_started_at(payload):
    if not isinstance(payload, dict):
        return None
    started = (payload.get('State') or {}).get('StartedAt') if isinstance(payload.get('State'), dict) else None
    if not isinstance(started, str) or not started.strip() or started.startswith('0001-'):
        return None
    return started.strip()


def parse_stats(payload):
    """Return cumulative counters. A missing object stays None so it cannot become a zero."""
    if not isinstance(payload, dict):
        return None, None, None, None, None, None
    cpu_total = ((payload.get('cpu_stats') or {}).get('cpu_usage') or {}).get('total_usage')
    cpu = cpu_total / 1_000_000_000 if isinstance(cpu_total, (int, float)) and not isinstance(cpu_total, bool) else None
    memory = (payload.get('memory_stats') or {}).get('usage') if isinstance(payload.get('memory_stats'), dict) else None
    memory = memory if isinstance(memory, int) and not isinstance(memory, bool) else None
    read_bytes, write_bytes = _direction_totals(
        (payload.get('blkio_stats') or {}).get('io_service_bytes_recursive') if isinstance(payload.get('blkio_stats'), dict) else None,
        'Read', 'Write', 'op', 'value')
    rx_bytes, tx_bytes = _network_totals(payload.get('networks'))
    return cpu, memory, read_bytes, write_bytes, rx_bytes, tx_bytes


def _direction_totals(rows, left_name, right_name, name_key, value_key):
    """Sum a counter family. An empty list is a measured zero; a missing direction is not."""
    if rows is None:
        return None, None
    if not isinstance(rows, list):
        return None, None
    if not rows:
        return 0, 0
    left = right = 0
    left_seen = right_seen = False
    left_bad = right_bad = False
    left_key = left_name.casefold()
    right_key = right_name.casefold()
    for item in rows:
        if not isinstance(item, dict):
            continue
        raw_name = item.get(name_key)
        if not isinstance(raw_name, str):
            continue
        name = raw_name.casefold()
        if name not in (left_key, right_key):
            continue
        value = item.get(value_key)
        bad = value is None or isinstance(value, bool) or not isinstance(value, int)
        if name == left_key:
            left_bad = left_bad or bad
            if not bad:
                left += value
                left_seen = True
        else:
            right_bad = right_bad or bad
            if not bad:
                right += value
                right_seen = True
    return (
        None if left_bad or not left_seen else left,
        None if right_bad or not right_seen else right)


def _network_totals(networks):
    """Sum interface counters. One missing direction leaves that direction unavailable."""
    if networks is None:
        return None, None
    if not isinstance(networks, dict):
        return None, None
    if not networks:
        return 0, 0
    rx = tx = 0
    rx_complete = tx_complete = True
    for item in networks.values():
        if not isinstance(item, dict):
            rx_complete = tx_complete = False
            continue
        received = item.get('rx_bytes')
        sent = item.get('tx_bytes')
        if isinstance(received, bool) or not isinstance(received, int):
            rx_complete = False
        else:
            rx += received
        if isinstance(sent, bool) or not isinstance(sent, int):
            tx_complete = False
        else:
            tx += sent
    return rx if rx_complete else None, tx if tx_complete else None


def collect_docker(client, timeout, max_inflight):
    deadline = time.monotonic() + timeout
    try:
        listed = client.list_containers()
    except DockerError as exc:
        return DockerPoll('unavailable', (), exc.kind, False)
    rows = []
    partial = False
    pending = []
    for container_id, name, running in listed:
        if time.monotonic() >= deadline:
            partial = True
            rows.append(ContainerObservation(container_id, name, None, running))
            continue
        pending.append((container_id, name, running))
    if pending:
        workers = max(1, min(max_inflight, len(pending)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_one_container, client, container_id, name, running, deadline): (container_id, name, running)
                for container_id, name, running in pending
            }
            for future in as_completed(futures):
                container_id, name, running = futures[future]
                try:
                    observation, incomplete = future.result()
                except Exception:
                    partial = True
                    rows.append(ContainerObservation(container_id, name, None, running))
                    continue
                if incomplete:
                    partial = True
                rows.append(observation)
    state = 'partial' if partial else 'ok'
    rows.sort(key=lambda item: item.container_id)
    return DockerPoll(state, tuple(rows), None, True)


def _one_container(client, container_id, name, running, deadline):
    if time.monotonic() >= deadline:
        return ContainerObservation(container_id, name, None, running), True
    started = None
    incomplete = False
    try:
        started = client.started_at(container_id)
    except DockerError:
        incomplete = True
    cpu = memory = read_bytes = write_bytes = rx_bytes = tx_bytes = None
    if running and time.monotonic() < deadline:
        try:
            stats = client.stats(container_id)
        except DockerError:
            incomplete = True
        else:
            cpu, memory, read_bytes, write_bytes, rx_bytes, tx_bytes = stats
    elif running:
        incomplete = True
    return ContainerObservation(
        container_id, name, started, running, cpu, memory, read_bytes, write_bytes, rx_bytes, tx_bytes), incomplete


class EngineClient:
    """HTTP client for a local Docker Engine. Unix socket or the Windows named pipe."""

    def __init__(self, address=None, timeout=10):
        self.timeout = timeout
        if address is not None:
            self.address = address
        elif os.name == 'nt':
            self.address = r'\\.\pipe\docker_engine'
        else:
            self.address = '/var/run/docker.sock'

    def list_containers(self):
        status, body = self._json('GET', '/containers/json?all=1')
        _raise_for_status(status)
        return parse_container_list(body)

    def started_at(self, container_id):
        status, body = self._json('GET', f'/containers/{container_id}/json')
        _raise_for_status(status)
        return parse_started_at(body)

    def stats(self, container_id):
        status, body = self._json('GET', f'/containers/{container_id}/stats?stream=false')
        _raise_for_status(status)
        return parse_stats(body)

    def _json(self, method, path):
        status, raw = _exchange(self._open(), method, path)
        if status == 204 or not raw:
            return status, None
        try:
            return status, json.loads(raw.decode('utf-8'))
        except (UnicodeError, json.JSONDecodeError):
            raise DockerError('invalid') from None

    def _open(self):
        if os.name != 'nt' and not self.address.startswith('\\\\'):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect(self.address)
            except OSError:
                sock.close()
                raise DockerError('unreachable') from None
            return sock.makefile('rwb', buffering=0)
        try:
            return open(self.address, 'r+b', buffering=0)
        except OSError:
            raise DockerError('unreachable') from None


def _raise_for_status(status):
    if status in (401, 403):
        raise DockerError('access_denied')
    if status < 200 or status >= 300:
        raise DockerError('unreachable')


def _exchange(stream, method, path):
    try:
        stream.write(f'{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n'.encode())
        status, body = _read_response(stream)
        return status, body
    except DockerError:
        raise
    except OSError:
        raise DockerError('unreachable') from None
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _read_response(stream):
    buffer = b''
    while b'\r\n\r\n' not in buffer:
        chunk = stream.read(4096)
        if not chunk:
            raise DockerError('unreachable')
        buffer += chunk
        if len(buffer) > 1_000_000 and b'\r\n\r\n' not in buffer:
            raise DockerError('overflow')
    head, rest = buffer.split(b'\r\n\r\n', 1)
    lines = head.decode('iso-8859-1', 'replace').split('\r\n')
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        raise DockerError('invalid') from None
    headers = {}
    for line in lines[1:]:
        if ':' in line:
            key, value = line.split(':', 1)
            headers[key.lower().strip()] = value.strip()
    if 'chunked' in headers.get('transfer-encoding', '').lower():
        body = _read_chunked(stream, rest)
    elif 'content-length' in headers:
        try:
            need = int(headers['content-length'])
        except ValueError:
            raise DockerError('invalid') from None
        body = rest
        while len(body) < need:
            chunk = stream.read(need - len(body))
            if not chunk:
                raise DockerError('unreachable')
            body += chunk
        body = body[:need]
    else:
        body = rest
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            body += chunk
            if len(body) > 32_000_000:
                raise DockerError('overflow')
    return status, body


def _read_chunked(stream, rest):
    body = b''
    buffer = rest
    while True:
        while b'\r\n' not in buffer:
            chunk = stream.read(4096)
            if not chunk:
                raise DockerError('unreachable')
            buffer += chunk
        size_text, buffer = buffer.split(b'\r\n', 1)
        try:
            size = int(size_text.split(b';', 1)[0], 16)
        except ValueError:
            raise DockerError('invalid') from None
        if size == 0:
            return body
        while len(buffer) < size + 2:
            chunk = stream.read(size + 2 - len(buffer))
            if not chunk:
                raise DockerError('unreachable')
            buffer += chunk
        body += buffer[:size]
        buffer = buffer[size + 2:]
        if len(body) > 32_000_000:
            raise DockerError('overflow')
