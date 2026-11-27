import base64
from http.client import RemoteDisconnected
import json
import os
from pathlib import Path
import shutil
import ssl
import uuid
from urllib import request, error, parse
from .model import ProbeResult, utc_now, parse_stamp


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


class MissingIndex(Exception):
    pass


def response(options,timeout,path='',data=None,method=None):
    url=options['url'].rstrip('/')+path if path else options['url']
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


def probe(kind,options,timeout=5):
    if kind=='http':
        body=response(options,timeout)
        if options.get('expected') and options['expected'] not in body:
            return ProbeResult('fail','unexpected_response','Expected content is missing')
        return ProbeResult('ok','reachable','HTTP response accepted')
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


def safe_probe(kind,options,timeout):
    try:
        return probe(kind,options,timeout)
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
