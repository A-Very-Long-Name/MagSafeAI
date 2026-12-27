import os
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory(dir="/private/tmp")
        cls.binary = Path(cls.build.name) / "sim"
        subprocess.run(
            [
                "/usr/bin/clang",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-O2",
                "-DFAKE_DEVICE",
                "-DOWNER_UID=" + str(os.getuid()),
                "native/guard.c",
                "tests/fake_device.c",
                "-o",
                cls.binary,
            ],
            cwd=ROOT,
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.build.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.dir = Path(self.tmp.name)
        self.sockets = []
        self.addCleanup(self.cleanup_guard)
        self.start()

    def start(self):
        self.proc = subprocess.Popen([self.binary], cwd=self.dir)
        self.c = self.connect()

    def connect(self):
        c = socket.socket(socket.AF_UNIX)
        c.settimeout(5)
        self.sockets.append(c)
        # The first launch of a freshly linked test binary can be delayed
        # by the OS. This does not change the simulated device watchdog.
        for _ in range(400):
            try:
                c.connect(str(self.dir / "sim.sock"))
                return c
            except (FileNotFoundError, ConnectionRefusedError):
                if self.proc.poll() is not None:
                    break
                time.sleep(0.02)
        self.fail("guard unavailable, exit=" + str(self.proc.poll()))

    def cleanup_guard(self):
        for s in self.sockets:
            s.close()
        if hasattr(self, "proc"):
            if self.proc.poll() is None:
                self.proc.terminate()
            self.proc.wait(timeout=5)
        self.tmp.cleanup()

    def step(self, n):
        self.c.sendall(bytes([n]))
        return struct.unpack("!BBBBI", self.c.recv(8, socket.MSG_WAITALL))

    def records(self):
        return [int(x) for x in (self.dir / "record").read_text().split()]

    def released(self):
        for _ in range(120):
            if self.records()[-1] == 0 and (self.dir / "sim.lease").stat().st_size == 0:
                return
            time.sleep(0.02)
        self.fail("no reset")

    def test_invalid_byte_and_deduplication(self):
        self.assertEqual(self.step(254)[:4], (0, 3, 1, 0))
        self.assertEqual(self.step(6)[:4], (0, 6, 1, 1))
        self.assertEqual(self.step(6)[:4], (0, 6, 1, 0))
        self.assertEqual(self.step(255)[:4], (0, 6, 1, 0))
        self.assertEqual(self.step(5)[0], 2)
        self.released()
        self.assertEqual(self.records(), [6, 0])

    def test_other_codes(self):
        for n in (2, 5, 8, 12, 32, 200, 253):
            self.assertEqual(self.step(n)[0], 2)
            self.c.close()
            self.c = self.connect()
        self.assertFalse((self.dir / "record").exists())

    def test_lease_expires(self):
        self.step(7)
        self.released()
        self.assertEqual(self.records(), [7, 0])

    def test_disconnect(self):
        self.step(3)
        self.c.close()
        self.released()
        self.assertEqual(self.records(), [3, 0])

    def test_second_client_and_lock(self):
        self.assertEqual(self.step(6)[0], 0)
        self.assertEqual(self.connect().recv(8)[0], 6)
        self.assertEqual(subprocess.run([self.binary], cwd=self.dir).returncode, 73)
        self.assertEqual(self.step(255)[0], 0)
        self.assertEqual(self.records(), [6])

    def test_crash_restarts_and_repairs(self):
        self.step(4)
        self.proc.kill()
        self.proc.wait()
        self.assertGreater((self.dir / "sim.lease").stat().st_size, 0)
        self.start()
        self.released()
        self.assertEqual(self.records(), [4, 0])

    def test_hardware_failure(self):
        (self.dir / "writefail").touch()
        self.assertEqual(self.step(3), (3, 255, 1, 1, 123))
        (self.dir / "writefail").unlink()
        self.released()

    def test_mismatched_readback(self):
        (self.dir / "mismatch").touch()
        self.assertEqual(self.step(7)[0], 4)
        (self.dir / "mismatch").unlink()
        self.released()

    def test_cable_lost(self):
        self.step(6)
        (self.dir / "detached").touch()
        self.assertEqual(self.step(255)[0], 5)
        self.released()
        self.c = self.connect()
        self.assertEqual(self.step(7)[0], 5)
        self.assertEqual(self.records(), [6, 0])

    def test_signal(self):
        self.step(6)
        self.proc.terminate()
        self.proc.wait(timeout=3)
        self.assertEqual(self.records(), [6, 0])
        self.assertFalse((self.dir / "sim.sock").exists())

    def test_stalled_read_watchdog(self):
        self.step(4)
        (self.dir / "hang").touch()
        self.c.sendall(bytes([255]))
        self.assertLess(self.proc.wait(timeout=5), 0)
        (self.dir / "hang").unlink()
        self.start()
        self.released()

    def test_throttle(self):
        self.assertEqual(self.step(6)[0], 0)
        self.assertEqual(self.step(7)[0], 7)
        time.sleep(0.09)
        self.assertEqual(self.step(7)[0], 0)
        self.assertEqual(self.step(0)[0], 0)
        self.assertEqual(self.records(), [6, 7, 0])
