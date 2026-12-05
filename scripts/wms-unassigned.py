#!/usr/bin/env python3
"""Inspect and explicitly assign SMS records whose SIM identity was unavailable."""
import argparse
from pathlib import Path
import re
import sqlite3


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', default=str(Path(__file__).resolve().parent.parent / 'state/wms.sqlite3'))
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='list unassigned record IDs, tags and raw PDU bytes')
    assign = commands.add_parser('assign', help='associate one unassigned record with a verified raw EF.ICCID')
    assign.add_argument('id', type=int)
    assign.add_argument('iccid_hex', help='20 hexadecimal characters read from EF.ICCID, in SIM byte order')
    args = parser.parse_args()

    with sqlite3.connect(f'file:{Path(args.database).resolve()}?mode=rw', uri=True) as db:
        if args.command == 'list':
            for index, tag, pdu in db.execute('SELECT id, tag, pdu FROM messages WHERE iccid IS NULL ORDER BY id'):
                print(f'{index} tag={tag} pdu={pdu.hex().upper()}')
            return
        if not re.fullmatch(r'[0-9a-fA-F]{20}', args.iccid_hex):
            parser.error('iccid_hex must contain exactly 20 hexadecimal characters in SIM byte order')
        result = db.execute('UPDATE messages SET iccid = ? WHERE id = ? AND iccid IS NULL',
                            (bytes.fromhex(args.iccid_hex), args.id))
        if result.rowcount != 1:
            raise SystemExit('No matching unassigned message')
        print(f'Assigned message {args.id}')


if __name__ == '__main__':
    main()
