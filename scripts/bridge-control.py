#!/usr/bin/env python3
"""Query or restart a running bridge supervisor."""
import json
import os
from pathlib import Path
import socket
import sys

if len(sys.argv) != 2 or sys.argv[1] not in ('status', 'restart', 'sigmo-status', 'sigmo-start', 'sigmo-stop', 'sigmo-restart', 'proxy-status', 'proxy-start', 'proxy-stop', 'takeover-status', 'takeover-start', 'takeover-stop'):
    raise SystemExit('用法: scripts/bridge-control.py {status|restart|sigmo-status|sigmo-start|sigmo-stop|sigmo-restart|proxy-status|proxy-start|proxy-stop|takeover-status|takeover-start|takeover-stop}')

endpoint = Path('/run/user') / str(os.getuid()) / 'zxic-sigmo-qmi-bridge.sock'
with socket.socket(socket.AF_UNIX) as client:
    client.connect(str(endpoint))
    client.sendall((sys.argv[1] + '\n').encode())
    chunks = []
    while True:
        data = client.recv(4096)
        if not data:
            break
        chunks.append(data)
result = json.loads(b''.join(chunks))
print(json.dumps(result, ensure_ascii=False))
if 'error' in result:
    raise SystemExit(1)
