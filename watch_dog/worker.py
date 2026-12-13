from dataclasses import asdict
import json
import sys
from . import checks


def main():
    data=json.loads(sys.stdin.buffer.read(65537))
    result=checks.safe_probe(data['kind'],data['options'],data['timeout_seconds'])
    body={'kind':'watch_dog.probe','version':1,**asdict(result)}
    if data.get('kind')=='ping':
        body['duration_ms']=checks.take_measured()
    print(json.dumps(body,allow_nan=False))


if __name__=='__main__': main()
