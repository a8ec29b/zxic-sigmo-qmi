import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class UnassignedSMSTest(unittest.TestCase):
    def test_assignment_is_explicit_and_preserves_other_records(self):
        script = Path(__file__).resolve().parent.parent / 'scripts/wms-unassigned.py'
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'wms.sqlite3'
            with sqlite3.connect(database) as db:
                db.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY, tag INTEGER, pdu BLOB, iccid BLOB)')
                db.executemany('INSERT INTO messages VALUES (?, ?, ?, ?)', [
                    (1, 1, b'\x00\x01', None), (2, 1, b'\x00\x02', None),
                    (3, 1, b'\x00\x03', b'0123456789')])
            command = [sys.executable, str(script), '--database', str(database)]
            listing = subprocess.run(command + ['list'], check=True, capture_output=True, text=True).stdout
            self.assertEqual(listing.splitlines(), ['1 tag=1 pdu=0001', '2 tag=1 pdu=0002'])
            self.assertNotEqual(subprocess.run(command + ['assign', '1', '123'], capture_output=True).returncode, 0)
            subprocess.run(command + ['assign', '1', '1234567890ABCDEF1234'], check=True, capture_output=True)
            self.assertNotEqual(subprocess.run(command + ['assign', '1', '00000000000000000000'], capture_output=True).returncode, 0)
            with sqlite3.connect(database) as db:
                rows = db.execute('SELECT id, iccid FROM messages ORDER BY id').fetchall()
            self.assertEqual(rows, [(1, bytes.fromhex('1234567890ABCDEF1234')), (2, None), (3, b'0123456789')])


if __name__ == '__main__':
    unittest.main()
