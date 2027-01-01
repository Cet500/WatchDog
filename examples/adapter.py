"""Replace data collection in the owning project; no Django dependency here.

Example configuration (absolute executable paths belong to the project):
[[checks]]
id = "search_function"
kind = "command"
argv = ["/path/to/site/.venv/bin/python", "/path/to/adapter.py"]
cwd = "/path/to/site"
timeout_seconds = 10
"""
import json
from watch_dog.policies import evaluate_search

# Demonstration inputs, NOT actual site observations.
result = evaluate_search(indexed=10, expected=20, min_ratio=.75)
print(json.dumps({'kind':'watch_dog.probe','version':1,'status':result.status,
                  'reason_code':result.reason_code,'detail':result.detail}))
