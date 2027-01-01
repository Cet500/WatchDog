from dataclasses import asdict
import json
import sys
import time
from . import checks


def main():
    data=json.loads(sys.stdin.buffer.read(65537))
    started=time.monotonic() if data.get("timing") else None
    result=checks.safe_probe(data['kind'],data['options'],data['timeout_seconds'])
    elapsed=time.monotonic()-started if started is not None else None
    payload=asdict(result)
    if payload.get('observed_at') is None:
        payload.pop('observed_at', None)
    body={'kind':'watch_dog.probe','version':1,**payload}
    if elapsed is not None:
        body['probe_ms']=int(elapsed*1000)
    if data.get('kind')=='ping':
        body['duration_ms']=checks.take_measured()
    print(json.dumps(body,allow_nan=False))


if __name__=='__main__': main()
