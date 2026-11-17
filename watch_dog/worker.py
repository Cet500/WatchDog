from dataclasses import asdict
import json
import sys
from .checks import safe_probe


def main():
    data=json.loads(sys.stdin.buffer.read(65537))
    result=safe_probe(data['kind'],data['options'],data['timeout_seconds'])
    print(json.dumps({'kind':'watch_dog.probe','version':1,**asdict(result)},allow_nan=False))


if __name__=='__main__': main()
