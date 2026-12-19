import base64
import codecs
from http import client as http_client
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import string
import threading
import time
import uuid
from urllib import request, error, parse
from .config import DEFAULT_MAX_BODY_BYTES
from .model import ProbeResult, utc_now, parse_stamp

HTTP_READ_CHUNK = 4096
_measured = threading.local()


def note_measured(value):
    _measured.ms = value


def take_measured():
    """Return this thread's last probe duration in ms, or None."""
    value = getattr(_measured, 'ms', None)
    _measured.ms = None
    return value if type(value) is int else None


def __getattr__(name):
    # checks.measured_ms stays readable for workers/tests; value is thread-local.
    if name == 'measured_ms':
        value = getattr(_measured, 'ms', None)
        return value if type(value) is int else None
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


_REDIRECT_CODES = (301, 302, 303, 307, 308)
_CONTENT_HEADERS = ('content-length', 'content-type')


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


class MissingIndex(Exception):
    pass


def _http_request_url(url):
    """Return a wire-safe URL: IDNA host, ASCII-only netloc for http.client."""
    parts = parse.urlsplit(url)
    host = parts.hostname
    if host is None:
        return url
    try:
        ascii_host = host.encode('idna').decode('ascii')
    except UnicodeError as exc:
        raise ValueError('url hostname is not a valid internationalized domain name') from exc
    if ascii_host == host:
        return url
    if parts.port is not None:
        netloc = f'{ascii_host}:{parts.port}'
    else:
        netloc = ascii_host
    return parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _http_origin(url):
    parts = parse.urlsplit(url)
    scheme = (parts.scheme or '').lower()
    host = parts.hostname
    if not scheme or not host:
        return None
    try:
        host = host.encode('idna').decode('ascii').lower()
    except UnicodeError:
        host = host.lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == 'https' else 80
    return scheme, host, int(port)


class _HttpRedirectBudget(request.HTTPRedirectHandler):
    """Follow at most `allowed` hops; refuse the rest so the probe can name the cause.

    Intermediate redirect bodies are discarded without reading so a slow 3xx body
    cannot starve the final response. Authorization is kept only for same-origin hops.
    """

    def __init__(self, allowed):
        super().__init__()
        self.allowed = int(allowed)
        self.used = 0
        self.exhausted = False
        self.invalid = False

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code not in _REDIRECT_CODES:
            return None
        method = req.get_method()
        if not (
            code in _REDIRECT_CODES and method in ('GET', 'HEAD')
            or code in (301, 302, 303) and method == 'POST'
        ):
            raise error.HTTPError(req.full_url, code, msg, headers, fp)
        if self.allowed <= 0:
            return None
        if self.used >= self.allowed:
            self.exhausted = True
            return None
        try:
            target = _http_request_url(newurl.replace(' ', '%20'))
            parts = parse.urlsplit(target)
            # Force port parsing so values like ":abc" fail here, not later.
            _port = parts.port
            if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
                self.invalid = True
                return None
            if _http_origin(req.full_url) is None or _http_origin(target) is None:
                self.invalid = True
                return None
        except (ValueError, TypeError, UnicodeError):
            self.invalid = True
            return None
        newheaders = {
            key: value for key, value in req.headers.items()
            if key.lower() not in _CONTENT_HEADERS
        }
        if _http_origin(req.full_url) != _http_origin(target):
            newheaders = {
                key: value for key, value in newheaders.items()
                if key.lower() != 'authorization'
            }
        self.used += 1
        return request.Request(
            target,
            method='HEAD' if method == 'HEAD' else 'GET',
            headers=newheaders,
            origin_req_host=req.origin_req_host,
            unverifiable=True,
        )

    def http_error_302(self, req, fp, code, msg, headers):
        if self.allowed <= 0:
            return None
        try:
            if 'location' in headers:
                newurl = headers['location']
            elif 'uri' in headers:
                newurl = headers['uri']
            else:
                self.invalid = True
                return None
            if not str(newurl).strip():
                self.invalid = True
                return None
            parts = parse.urlsplit(newurl)
            _ = parts.port
            if parts.scheme not in ('http', 'https', ''):
                self.invalid = True
                return None
            if not parts.path and parts.netloc:
                newurl = parse.urlunsplit(parts._replace(path='/'))
            newurl = parse.quote(newurl, encoding='iso-8859-1', safe=string.punctuation)
            newurl = parse.urljoin(req.full_url, newurl)
            new = self.redirect_request(req, fp, code, msg, headers, newurl)
        except (ValueError, TypeError, UnicodeError):
            self.invalid = True
            return None
        if new is None:
            return None
        # Drop the intermediate body without reading it; close frees the socket.
        # Same-URL repeats are limited only by allowed_redirects and the deadline.
        fp.close()
        return self.parent.open(new, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def response(options,timeout,path='',data=None,method=None):
    url=_http_request_url(options['url'].rstrip('/')+path if path else options['url'])
    headers={}
    if options.get('username'):
        secret=os.environ.get(options.get('password_env',''),'')
        token=base64.b64encode(f"{options['username']}:{secret}".encode()).decode()
        headers['Authorization']='Basic '+token
    context=ssl.create_default_context(cafile=options.get('ca_file'))
    opener=request.build_opener(request.ProxyHandler({}),NoRedirect(),request.HTTPSHandler(context=context))
    req=request.Request(url,data=data,headers=headers,method=method)
    with opener.open(req,timeout=timeout) as res:
        body=res.read(65537)
        if len(body)>65536:
            raise ValueError('response too large')
        return body.decode('utf-8')


class ExpectedMatch:
    """Streaming search. Only the needle tail and the UTF-8 decoder are retained."""

    def __init__(self, needle):
        self.needle = needle
        self.decoder = codecs.getincrementaldecoder('utf-8')('strict')
        self.tail = ''
        self.found = False
        self.keep = max(0, len(needle) - 1)

    def feed(self, data):
        if self.found:
            return
        text = self.decoder.decode(data, False)
        if not text:
            return
        window = self.tail + text
        if self.needle in window:
            self.found = True
            self.tail = ''
            return
        self.tail = window[-self.keep:] if self.keep else ''

    def finish(self):
        if self.found:
            return
        window = self.tail + self.decoder.decode(b'', True)
        self.found = self.needle in window
        self.tail = ''


def _socket_of(response):
    stream = getattr(response, 'fp', None)
    raw = getattr(stream, 'raw', None)
    for candidate in (raw, getattr(raw, '_sock', None)):
        if candidate is not None and hasattr(candidate, 'settimeout'):
            return candidate
    return None


def _arm_deadline(response, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    sock = _socket_of(response)
    if sock is not None:
        sock.settimeout(left)


def _next_block(response, size):
    read1 = getattr(response, 'read1', None)
    if read1 is not None:
        return read1(size)
    return response.read(size)


def _finish_expected(matcher):
    """Drop an incomplete final UTF-8 character from the expected search."""
    try:
        matcher.finish()
    except UnicodeError:
        pass


def _read_http(response, limit, expected, deadline, strict=False):
    """Read the HTTP body under `limit`.

    A finite limit is a read depth. Without `strict`, reading stops at that many
    body bytes and `expected` is checked on the prefix. With `strict`, one extra
    byte may be requested so a longer body becomes `response_too_large`.
    """
    matcher = ExpectedMatch(expected) if expected else None
    total = 0
    try:
        while True:
            _arm_deadline(response, deadline)
            # read1 returns after one recv. response.read(n) keeps reading until n
            # bytes arrive, so a slow trickle resets the socket timeout and the
            # check deadline never fires.
            if limit == 'auto':
                want = HTTP_READ_CHUNK
            else:
                room = limit - total
                if room <= 0:
                    break
                # Soft mode never asks past the depth. Strict mode may ask one
                # extra byte only when the depth is already full.
                want = min(HTTP_READ_CHUNK, room)
            block = _next_block(response, want)
            if not block:
                # A deadline shutdown can surface as b'' on Linux. That is still a
                # timeout when the budget has already expired, not a clean EOF.
                if time.monotonic() >= deadline:
                    return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
                # urllib returns b'' when the socket closes before Content-Length is met
                # and leaves the unread count in length. Chunked and close-delimited
                # bodies use length None or 0, so an empty read is still a real end.
                remaining = getattr(response, 'length', None)
                if isinstance(remaining, int) and remaining > 0:
                    return ProbeResult('fail', 'incomplete_response', 'HTTP response ended before the body was complete')
                break
            if limit != 'auto' and total + len(block) > limit:
                keep = limit - total
                if keep > 0:
                    if matcher is not None:
                        matcher.feed(block[:keep])
                    total = limit
                if strict:
                    return ProbeResult('fail', 'response_too_large', 'HTTP body exceeds max_body_bytes')
                break
            total += len(block)
            if matcher is not None:
                matcher.feed(block)
            if limit != 'auto' and total >= limit:
                if strict:
                    _arm_deadline(response, deadline)
                    extra = _next_block(response, 1)
                    if not extra:
                        if time.monotonic() >= deadline:
                            return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
                        remaining = getattr(response, 'length', None)
                        if isinstance(remaining, int) and remaining > 0:
                            return ProbeResult(
                                'fail', 'incomplete_response',
                                'HTTP response ended before the body was complete',
                            )
                    else:
                        return ProbeResult('fail', 'response_too_large', 'HTTP body exceeds max_body_bytes')
                break
    except TimeoutError:
        return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
    except UnicodeError:
        return ProbeResult('unknown', 'probe_error', 'HTTP body is not valid UTF-8')
    except (IncompleteRead, RemoteDisconnected, OSError):
        if time.monotonic() >= deadline:
            return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
        return ProbeResult('fail', 'incomplete_response', 'HTTP response ended before the body was complete')
    if matcher is not None:
        _finish_expected(matcher)
        if not matcher.found:
            return ProbeResult('fail', 'unexpected_response', 'Expected content is missing')
    return ProbeResult('ok', 'reachable', 'HTTP response accepted')


class _StrictResponse(http_client.HTTPResponse):
    """Chunked EOF is incomplete unless the last-chunk trailer ends with CRLF.

    urllib treats a missing trailer terminator as a normal end. RFC 9112 §7.1
    requires the CRLF after the trailer section, including an empty trailer.
    """

    def _read_and_discard_trailer(self):
        while True:
            line = self.fp.readline(http_client._MAXLINE + 1)
            if line in (b'\r\n', b'\n'):
                return
            if not line.endswith(b'\n') or len(line) > http_client._MAXLINE:
                self._close_conn()
                raise IncompleteRead(b'')


def _budget_expired(deadline, exc):
    reason = getattr(exc, 'reason', exc)
    return time.monotonic() >= deadline or isinstance(reason, TimeoutError)


# Tests may replace this to inject a sleeping resolver without touching the network.
_http_getaddrinfo = socket.getaddrinfo


def _resolve_http_address(host, port, deadline):
    """Resolve `host` under the HTTP deadline. getaddrinfo itself ignores socket timeouts."""
    box = {}

    def work():
        try:
            box['infos'] = _http_getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except OSError as exc:
            box['error'] = exc

    thread = threading.Thread(target=work, name='watch-dog-http-resolve', daemon=True)
    thread.start()
    thread.join(max(0.0, deadline - time.monotonic()))
    if thread.is_alive():
        raise TimeoutError
    if 'error' in box:
        raise box['error']
    infos = box.get('infos') or []
    if not infos:
        raise OSError('getaddrinfo returned empty list')
    return infos


def _connect_resolved(infos, deadline, source_address=None):
    """Try each resolved address using the remaining shared deadline for that attempt."""
    error = None
    timed_out = False
    for family, socktype, proto, _canon, sockaddr in infos:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(left)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except (TimeoutError, socket.timeout):
            timed_out = True
            sock.close()
        except OSError as exc:
            error = exc
            sock.close()
    if timed_out or time.monotonic() >= deadline:
        raise TimeoutError
    if error is not None:
        raise error
    raise OSError('getaddrinfo returned empty list')


def _enforce_deadline(sock, deadline, cancels):
    """Shut the connection down at an absolute time. A byte trickle must not extend it.

    os.dup does not accept a Windows socket handle, so this uses the live socket.
    """
    cancelled = threading.Event()

    def watch():
        left = deadline - time.monotonic()
        if cancelled.wait(max(0.0, left)):
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    thread = threading.Thread(target=watch, name='watch-dog-http-deadline', daemon=True)
    thread.start()
    cancels.append((cancelled, thread))


class _DeadlineHTTPConnection(http_client.HTTPConnection):
    response_class = _StrictResponse

    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None,
                 blocksize=8192, *, deadline, cancels):
        self._probe_deadline = deadline
        self._cancels = cancels
        super().__init__(host, port, timeout, source_address, blocksize=blocksize)

    def connect(self):
        left = self._probe_deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.timeout = left
        infos = _resolve_http_address(self.host, self.port, self._probe_deadline)
        self.sock = _connect_resolved(infos, self._probe_deadline, self.source_address)
        try:
            _enforce_deadline(self.sock, self._probe_deadline, self._cancels)
        except Exception:
            self.sock.close()
            raise


class _DeadlineHTTPSConnection(http_client.HTTPSConnection):
    response_class = _StrictResponse

    def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None,
                 context=None, blocksize=8192, *, deadline, cancels):
        self._probe_deadline = deadline
        self._cancels = cancels
        super().__init__(host, port, timeout=timeout, source_address=source_address, context=context, blocksize=blocksize)

    def connect(self):
        left = self._probe_deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.timeout = left
        infos = _resolve_http_address(self.host, self.port, self._probe_deadline)
        self.sock = _connect_resolved(infos, self._probe_deadline, self.source_address)
        # Keep the configured hostname for SNI / cert checks even after connecting by IP.
        server_hostname = self._tunnel_host or self.host
        left = self._probe_deadline - time.monotonic()
        if left <= 0:
            self.sock.close()
            raise TimeoutError
        try:
            self.sock = self._context.wrap_socket(
                self.sock, server_hostname=server_hostname, do_handshake_on_connect=False,
            )
            _enforce_deadline(self.sock, self._probe_deadline, self._cancels)
            left = self._probe_deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self.sock.settimeout(left)
            self.sock.do_handshake()
        except Exception:
            try:
                self.sock.close()
            except OSError:
                pass
            raise


class _DeadlineHTTPHandler(request.HTTPHandler):
    def __init__(self, deadline, cancels):
        super().__init__()
        self._deadline = deadline
        self._cancels = cancels

    def http_open(self, req):
        return self.do_open(_DeadlineHTTPConnection, req, deadline=self._deadline, cancels=self._cancels)


class _DeadlineHTTPSHandler(request.HTTPSHandler):
    def __init__(self, deadline, cancels, context):
        super().__init__(context=context)
        self._deadline = deadline
        self._cancels = cancels

    def https_open(self, req):
        return self.do_open(
            _DeadlineHTTPSConnection, req, context=self._context, deadline=self._deadline, cancels=self._cancels,
        )


def _release_deadlines(cancels):
    for event, thread in cancels:
        event.set()
    for _event, thread in cancels:
        thread.join(timeout=1)


def http_probe(options, timeout):
    deadline = time.monotonic() + float(timeout)
    limit = options.get('max_body_bytes', DEFAULT_MAX_BODY_BYTES)
    strict = bool(options.get('strict_body_limit', False))
    allowed = int(options.get('allowed_redirects', 0) or 0)
    expected = options.get('expected') or ''
    headers = {}
    if options.get('username'):
        secret = os.environ.get(options.get('password_env', ''), '')
        token = base64.b64encode(f"{options['username']}:{secret}".encode()).decode()
        headers['Authorization'] = 'Basic ' + token
    context = ssl.create_default_context(cafile=options.get('ca_file'))
    cancels = []
    redirects = _HttpRedirectBudget(allowed)
    opener = request.build_opener(
        request.ProxyHandler({}), redirects,
        _DeadlineHTTPHandler(deadline, cancels), _DeadlineHTTPSHandler(deadline, cancels, context),
    )
    req = request.Request(_http_request_url(options['url']), headers=headers)
    left = deadline - time.monotonic()
    if left <= 0:
        return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
    try:
        res = opener.open(req, timeout=left)
        try:
            return _read_http(res, limit, expected, deadline, strict=strict)
        finally:
            res.close()
    except error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in _REDIRECT_CODES:
            if allowed <= 0 or redirects.invalid:
                detail = f'HTTP {code}'
                if redirects.invalid and allowed > 0:
                    detail += '; invalid redirect target'
                return ProbeResult('fail', 'unexpected_redirect', detail)
            return ProbeResult(
                'fail', 'too_many_redirects',
                f'HTTP {code}; allowed_redirects={allowed}',
            )
        raise
    except TimeoutError:
        return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
    except (error.URLError, OSError) as exc:
        if _budget_expired(deadline, exc):
            return ProbeResult('fail', 'timeout', 'HTTP response exceeded the check deadline')
        raise
    finally:
        _release_deadlines(cancels)


def probe(kind,options,timeout=5,stop=None):
    if kind=='ping':
        from .icmp import ping
        return ping(options['host'], timeout, stop=stop)
    if kind=='http':
        return http_probe(options, timeout)
    if kind=='clickhouse':
        body=response(options,timeout,data=b'SELECT 1 FORMAT TabSeparated').strip()
        return ProbeResult('ok','query_ok','SELECT 1') if body=='1' else ProbeResult('fail','unexpected_response','Unexpected query result')
    if kind=='elasticsearch':
        index=options.get('index')
        prefix='/'+parse.quote(index,safe='') if index else ''
        if index:
            # Health on an absent index can wait for the server-side health timeout.
            # HEAD distinguishes absence immediately, before requesting health/count.
            try:
                response(options,timeout,prefix,method='HEAD')
            except error.HTTPError as exc:
                if exc.code==404:
                    exc.close()
                    raise MissingIndex from None
                raise
        health=json.loads(response(options,timeout,'/_cluster/health'+prefix))
        state=health.get('status')
        if state=='red':
            return ProbeResult('fail','cluster_red','Elasticsearch cluster is red')
        if state not in ('green','yellow'):
            return ProbeResult('fail','invalid_response','Missing cluster status')
        if index:
            count=json.loads(response(options,timeout,prefix+'/_count')).get('count')
            if isinstance(count,bool) or not isinstance(count,int) or count<0:
                return ProbeResult('fail','invalid_response','Invalid index count')
            return ProbeResult('ok','reachable',f'cluster={state}; indexed={count}')
        return ProbeResult('ok','reachable',f'cluster={state}')
    if kind=='mysql':
        import pymysql
        cfg={'host':options.get('host','127.0.0.1'),'port':options.get('port',3306),
             'user':options.get('user',''),'password':os.environ.get(options.get('password_env',''),''),
             'database':options.get('database'),'connect_timeout':max(1,int(timeout)),
             'read_timeout':timeout,'write_timeout':timeout,'autocommit':True,'local_infile':False}
        if options.get('ca_file'):
            cfg.update(ssl_ca=options['ca_file'],ssl_verify_cert=True,ssl_verify_identity=True)
        conn=pymysql.connect(**cfg)
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT 1')
                if cur.fetchone()!=(1,):
                    return ProbeResult('fail','unexpected_response','Unexpected SELECT 1 result')
        finally:
            conn.close()
        return ProbeResult('ok','query_ok','SELECT 1')
    if kind=='redis':
        import redis
        from redis.retry import Retry
        from redis.backoff import NoBackoff
        cfg={'host':options.get('host','127.0.0.1'),'port':options.get('port',6379),'db':options.get('db',0),
             'username':options.get('user'),'password':os.environ.get(options.get('password_env','')),
             'socket_connect_timeout':timeout,'socket_timeout':timeout,'retry':Retry(NoBackoff(),0)}
        if options.get('tls'):
            cfg.update(ssl=True,ssl_cert_reqs='required',ssl_check_hostname=True)
            if options.get('ca_file'): cfg['ssl_ca_certs']=options['ca_file']
        client=redis.Redis(**cfg)
        try:
            if not client.ping():
                return ProbeResult('fail','unexpected_response','PING failed')
            if options.get('roundtrip'):
                token=uuid.uuid4().hex
                key='watch_dog:probe:'+token
                client.set(key,token,ex=30)
                if client.get(key)!=token.encode():
                    return ProbeResult('fail','roundtrip_failed','Redis SET/GET mismatch')
        finally:
            client.close()
        return ProbeResult('ok','reachable','PING / optional SET-GET accepted')
    if kind=='filesystem':
        from .filesystem import probe_filesystem
        baseline=options.get('_baseline')
        cleaned={key: value for key, value in options.items() if key != '_baseline'}
        return probe_filesystem(cleaned, baseline)
    if kind=='disk':
        usage=shutil.disk_usage(options['path'])
        pct=100*usage.free/usage.total if usage.total else 0
        warn=usage.free < options.get('min_free_bytes',0) or pct < options.get('min_free_pct',10)
        return ProbeResult('warn' if warn else 'ok','low_space' if warn else 'space_ok',f'free_bytes={usage.free}; free_pct={pct:.1f}')
    if kind=='datasaver':
        from .datasaver import assess_health
        return assess_health(options['path'], options)
    if kind in ('file','heartbeat'):
        p=Path(options['path'])
        if not p.is_file():
            return ProbeResult('fail','file_missing','Expected file is missing')
        if kind=='file': return ProbeResult('ok','file_present','File exists')
        with p.open('rb') as f:
            raw=f.read(65537)
        if len(raw)>65536:
            return ProbeResult('fail','probe_error','Heartbeat payload is too large')
        try:
            data=json.loads(raw)
        except ValueError:
            return ProbeResult('fail','probe_error','Heartbeat payload is not valid JSON')
        at=parse_stamp(data['updated_at'])
        age=(utc_now()-at).total_seconds()
        if age < -300: return ProbeResult('fail','clock_invalid','Heartbeat is in the future')
        limit=options.get('max_age_seconds',600)
        return ProbeResult('fail' if age>limit else 'ok','heartbeat_stale' if age>limit else 'heartbeat_fresh',f'age_seconds={int(age)}')
    raise ValueError('unknown probe kind')


def safe_probe(kind,options,timeout,stop=None):
    note_measured(None)
    try:
        return probe(kind,options,timeout,stop=stop)
    except MissingIndex:
        return ProbeResult('fail','index_missing','Configured Elasticsearch index is missing')
    except error.HTTPError as exc:
        code=exc.code
        exc.close()
        reason='auth_failed' if code in (401,403) else 'http_status'
        return ProbeResult('fail',reason,f'HTTP {code}')
    except (TimeoutError,):
        return ProbeResult('fail','timeout','Probe exceeded its network timeout')
    except error.URLError as exc:
        if isinstance(exc.reason,TimeoutError):
            return ProbeResult('fail','timeout','Probe exceeded its network timeout')
        return ProbeResult('fail','connection_error','Unable to connect or validate TLS')
    except RemoteDisconnected:
        return ProbeResult('fail','connection_error','HTTP connection closed before a response')
    except ConnectionError:
        # Winsock aborts and resets during a refused redirect still mean no usable reply.
        return ProbeResult('fail','connection_error','Unable to connect or validate TLS')
    except ModuleNotFoundError:
        return ProbeResult('unknown','dependency_missing','Optional probe dependency is not installed')
    except Exception as exc:
        if kind=='mysql':
            import pymysql.err
            if isinstance(exc,pymysql.err.MySQLError):
                code=exc.args[0] if exc.args else None
                if code in (1044,1045,1698):
                    return ProbeResult('fail','auth_failed','MySQL authentication or permission denied')
                if code in (2002,2003,2006,2013):
                    return ProbeResult('fail','connection_error','MySQL connection unavailable or lost')
        if kind=='redis':
            import redis.exceptions
            if isinstance(exc,(redis.exceptions.AuthenticationError,redis.exceptions.AuthorizationError,redis.exceptions.NoPermissionError)):
                return ProbeResult('fail','auth_failed','Redis authentication or permission denied')
            if isinstance(exc,redis.exceptions.TimeoutError):
                return ProbeResult('fail','timeout','Redis network timeout')
            if isinstance(exc,redis.exceptions.ConnectionError):
                return ProbeResult('fail','connection_error','Redis connection unavailable or lost')
        # An unclassified exception is not a determined service failure.
        # Do not put raw driver exceptions/DSNs or credentials in the journal.
        return ProbeResult('unknown','probe_error','Probe failed; check configuration and service')
