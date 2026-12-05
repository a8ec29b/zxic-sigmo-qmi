#!/usr/bin/env python3
"""Inspect or clear manually verified uncertain direct PDP operations."""
import argparse
import sqlite3
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--database', default=str(Path(__file__).resolve().parent.parent / 'state/direct-profiles.sqlite3'))
commands = parser.add_subparsers(dest='command', required=True)
commands.add_parser('list')
clear = commands.add_parser('clear', help='clear a record after stopping the bridge and checking the modem and interface')
clear.add_argument('imei')
clear.add_argument('cid', type=int)
args = parser.parse_args()

with sqlite3.connect(f'file:{Path(args.database).resolve()}?mode=rw', uri=True) as db:
    if args.command == 'list':
        for imei, cid, operation in db.execute('SELECT imei, cid, operation FROM pending_profiles ORDER BY imei, cid'):
            print(f'{imei} CID={cid} operation={operation}')
    else:
        result = db.execute('DELETE FROM pending_profiles WHERE imei=? AND cid=?', (args.imei, args.cid))
        if result.rowcount != 1:
            raise SystemExit('No matching pending profile')
        print(f'Cleared {args.imei} CID={args.cid}')
