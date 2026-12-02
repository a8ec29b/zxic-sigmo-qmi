import os
import pty
import select
import subprocess
import tempfile
import termios
import tty
import unittest
from pathlib import Path


class RPMUSBMultiTest(unittest.TestCase):
    def test_two_independent_bidirectional_ports_and_disconnect(self):
        source = Path(__file__).resolve().parent.parent / 'experiments/rpm_usb_multi.c'
        with tempfile.TemporaryDirectory() as directory:
            binary = str(Path(directory) / 'relay')
            subprocess.run(['cc', '-DZXIC_HOST_TEST', '-O2', '-Wall', '-Wextra', '-Werror',
                            str(source), '-o', binary], check=True)
            ports = [pty.openpty() for _ in range(4)]
            def close_ports():
                for master, slave in ports:
                    if master >= 0:
                        os.close(master)
                    os.close(slave)
            self.addCleanup(close_ports)
            tty.setraw(ports[0][1])
            tty.setraw(ports[2][1])
            original = termios.tcgetattr(ports[1][1])
            paths = [os.ttyname(slave) for _, slave in ports]
            process = subprocess.Popen([binary, *paths], stderr=subprocess.PIPE)
            try:
                self.assertEqual(process.stderr.readline(), b'READY\n')
                messages = [bytes(range(256)) * (i + 1) for i in range(4)]
                for (master, _), message in zip(ports, messages):
                    os.write(master, message)
                for index, expected in enumerate((messages[1], messages[0], messages[3], messages[2])):
                    master = ports[index][0]
                    received = bytearray()
                    while len(received) < len(expected):
                        self.assertTrue(select.select([master], [], [], 2)[0])
                        received.extend(os.read(master, len(expected) - len(received)))
                    self.assertEqual(received, expected)
                os.close(ports[2][0])
                ports[2] = (-1, ports[2][1])
                self.assertEqual(process.wait(timeout=2), 1)
                self.assertIn(b'port lost', process.stderr.read())
                self.assertEqual(termios.tcgetattr(ports[1][1]), original)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stderr.close()
