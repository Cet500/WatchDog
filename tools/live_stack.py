"""Only manages its own random-name Compose project, never the site's stack."""
import json
import base64
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import time
import uuid
from urllib import request,error

ROOT=Path(__file__).resolve().parents[1]
MATRIX={
    'baseline':{'mysql':'mysql:8.4','redis':'redis:7.4-alpine',
        'elasticsearch':'docker.elastic.co/elasticsearch/elasticsearch:8.17.0',
        'clickhouse':'clickhouse/clickhouse-server:24.8-alpine'},
    'current':{'mysql':'mysql:9.7','redis':'redis:8.10-alpine',
        'elasticsearch':'docker.elastic.co/elasticsearch/elasticsearch:9.5.3',
        'clickhouse':'clickhouse/clickhouse-server:26.8-alpine'},
}
TARGET_PORTS={'mysql':3306,'redis':6379,'elasticsearch':9200,'clickhouse':8123}


class EnvironmentBlocked(RuntimeError):
    pass


class DockerStack:
    def __init__(self,profile,output,docker='docker'):
        self.profile=profile
        self.images=MATRIX[profile]
        self.output=Path(output)
        self.docker=docker
        self.name='wdtest-'+uuid.uuid4().hex[:12]
        self.password=secrets.token_urlsafe(24)
        self.env=dict(os.environ)
        self.env.update(WD_TEST_PASSWORD=self.password,
            WD_MYSQL_IMAGE=self.images['mysql'],WD_REDIS_IMAGE=self.images['redis'],
            WD_ES_IMAGE=self.images['elasticsearch'],WD_CH_IMAGE=self.images['clickhouse'])
        self.started=False
        self.ports={}
        self.evidence={'profile':profile,'project':self.name,'images':{},'cleanup':'not_started'}

    def redact(self,value):
        return str(value).replace(self.password,'[TEST-PASSWORD-REDACTED]')

    def raw(self,args,timeout=60):
        try:
            proc=subprocess.run([self.docker,*args],env=self.env,cwd=ROOT,capture_output=True,
                text=True,encoding='utf-8',errors='replace',timeout=timeout)
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise EnvironmentBlocked(f'Docker unavailable/timeout: {type(exc).__name__}') from None
        if proc.returncode:
            raise EnvironmentBlocked(self.redact(proc.stderr or proc.stdout)[-4000:])
        return proc.stdout.strip()

    def compose(self,*args,timeout=60):
        # name is generated internally, never accepted from a caller/config file.
        if not re.fullmatch(r'wdtest-[0-9a-f]{12}',self.name):
            raise RuntimeError('unsafe acceptance project name')
        return self.raw(['compose','--project-name',self.name,'--file',str(ROOT/'tests/services/compose.yml'),*args],timeout)

    def preflight(self):
        self.evidence['docker_server']=json.loads(self.raw(['version','--format','{{json .Server}}'],15))
        self.raw(['compose','version'],15)
        for module in ('pymysql','redis'):
            __import__(module)

    def start(self):
        self.preflight()
        # Pick unused loopback ports once, then publish these exact ports. Docker's
        # published=0 may allocate a new host port after a container stop/start.
        sockets=[]
        try:
            for service,key in [('mysql','WD_MYSQL_PORT'),('redis','WD_REDIS_PORT'),('elasticsearch','WD_ES_PORT'),('clickhouse','WD_CH_PORT')]:
                sock=socket.socket(); sockets.append(sock)
                sock.bind(('127.0.0.1',0))
                self.env[key]=str(sock.getsockname()[1])
        finally:
            for sock in sockets: sock.close()
        # Set before up: a partially failed up still needs project-scoped cleanup.
        self.started=True
        self.compose('up','-d','--quiet-pull',timeout=240)
        for service,port in TARGET_PORTS.items():
            address=self.compose('port',service,str(port)).splitlines()[0]
            if not address.startswith('127.0.0.1:'):
                raise EnvironmentBlocked('acceptance port is not bound to loopback')
            self.ports[service]=int(address.rsplit(':',1)[1])
            image=self.images[service]
            info=json.loads(self.raw(['image','inspect',image,'--format','{{json .}}']))
            self.evidence['images'][service]={'tag':image,'id':info['Id'],'repo_digests':info.get('RepoDigests',[])}
        self.wait_ready()

    def options(self,service,password_env='WD_ACCEPTANCE_PASSWORD'):
        if service=='mysql':
            return {'host':'127.0.0.1','port':self.ports[service],'user':'watchdog_test',
                'database':'watchdog_test','password_env':password_env}
        if service=='redis':
            return {'host':'127.0.0.1','port':self.ports[service],'db':0,'password_env':password_env,'roundtrip':True}
        return {'url':f'http://127.0.0.1:{self.ports[service]}','username':'elastic' if service=='elasticsearch' else 'watchdog_test',
            'password_env':password_env}

    def wait_ready(self,service=None,timeout=120):
        services=[service] if service else list(TARGET_PORTS)
        deadline=time.monotonic()+timeout
        remaining=set(services)
        while remaining and time.monotonic()<deadline:
            for name in tuple(remaining):
                if self.native_ready(name): remaining.remove(name)
            if remaining: time.sleep(.5)
        if remaining:
            logs=self.compose('logs','--no-color','--tail','20',timeout=20)
            (self.output/'service-startup.log').write_text(self.redact(logs),encoding='utf-8')
            raise EnvironmentBlocked('test services not ready: '+','.join(sorted(remaining)))

    def native_ready(self,name):
        """Fixture readiness must not depend on the WatchDog probe under test."""
        try:
            if name=='mysql':
                import pymysql
                conn=pymysql.connect(host='127.0.0.1',port=self.ports[name],user='watchdog_test',
                    password=self.password,database='watchdog_test',connect_timeout=2,read_timeout=2,write_timeout=2)
                try:
                    with conn.cursor() as cursor:
                        cursor.execute('SELECT 1'); return cursor.fetchone()==(1,)
                finally: conn.close()
            if name=='redis':
                import redis
                from redis.retry import Retry
                from redis.backoff import NoBackoff
                client=redis.Redis(host='127.0.0.1',port=self.ports[name],password=self.password,
                    socket_connect_timeout=2,socket_timeout=2,retry=Retry(NoBackoff(),0))
                try: return bool(client.ping())
                finally: client.close()
            user='elastic' if name=='elasticsearch' else 'watchdog_test'
            token=base64.b64encode((user+':'+self.password).encode()).decode()
            path='/_cluster/health' if name=='elasticsearch' else '/'
            payload=None if name=='elasticsearch' else b'SELECT 1 FORMAT TabSeparated'
            req=request.Request(f'http://127.0.0.1:{self.ports[name]}'+path,data=payload,headers={'Authorization':'Basic '+token})
            opener=request.build_opener(request.ProxyHandler({}))
            with opener.open(req,timeout=2) as response:
                raw=response.read(65536)
            if name=='clickhouse': return raw.strip()==b'1'
            return isinstance(json.loads(raw).get('status'),str)
        except Exception as exc:
            if isinstance(exc,error.HTTPError): exc.close()
            return False

    def stop(self,service):
        if service not in TARGET_PORTS: raise ValueError('unknown acceptance service')
        self.compose('stop','--timeout','3',service,timeout=30)

    def restart(self,service):
        if service not in TARGET_PORTS: raise ValueError('unknown acceptance service')
        self.compose('start',service,timeout=30)
        actual=int(self.compose('port',service,str(TARGET_PORTS[service])).splitlines()[0].rsplit(':',1)[1])
        if actual!=self.ports[service]:
            raise RuntimeError('acceptance service host port changed after restart')
        self.wait_ready(service)

    def close(self):
        if self.started:
            # ONLY this random Compose project and its anonymous test volumes.
            self.compose('down','--volumes','--remove-orphans','--timeout','3',timeout=90)
            self.evidence['cleanup']='removed'
            self.started=False
        return self.evidence
