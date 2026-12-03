"""VM-2.2: the log size caps the app has today hold.

Two log writers exist, both with a size cap and one rollover file:

- crashlog.py writes data/crash.log. It checks the size before every record. Past
  MAX_BYTES (2 MiB) the file moves to crash.log.1 and the old .1 is dropped.
- supervisor.py tees the child's output into data/server.out.log and
  data/server.err.log, capped at MAX_LOG_BYTES (4 MiB). It checks the size only
  when it spawns the child, not while the child runs. This file tests the
  spawn-time rollover only.

App stdout (python clipdrop.py, or a systemd unit) is not written to a file by
the app, so it has no cap here.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import crashlog  # noqa: E402
import supervisor  # noqa: E402

MIB = 1024 * 1024


class CrashLogCapTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = crashlog.DATA_DIR
        crashlog.DATA_DIR = Path(self._tmp.name)

    def tearDown(self):
        crashlog.DATA_DIR = self._orig
        self._tmp.cleanup()

    def test_cap_value(self):
        self.assertEqual(crashlog.MAX_BYTES, 2 * MIB)

    def test_cap_holds_over_many_rollovers(self):
        pad = "x" * (64 * 1024)
        written = 0
        n = 0
        while written < 3 * crashlog.MAX_BYTES + MIB:
            crashlog.note("vm22_fill", n=n, pad=pad)
            written += len(pad)
            n += 1
        log = crashlog.log_path()
        old = log.with_suffix(".log.1")
        one_record = max(len(line) for line in log.read_bytes().splitlines()) + 1
        # A record is checked before it is written, so a file may pass the cap by one record.
        self.assertLessEqual(log.stat().st_size, crashlog.MAX_BYTES + one_record)
        self.assertTrue(old.is_file(), "no rollover file after writing past the cap")
        self.assertLessEqual(old.stat().st_size, crashlog.MAX_BYTES + one_record)
        self.assertEqual(sorted(p.name for p in Path(self._tmp.name).iterdir()), ["crash.log", "crash.log.1"])
        # The newest record is in the live file, not lost to the rollover.
        self.assertIn(f'"n": {n - 1},', log.read_text(encoding="utf-8").splitlines()[-1])
        # Total on disk stays near two caps however much was written.
        total = log.stat().st_size + old.stat().st_size
        self.assertLessEqual(total, 2 * (crashlog.MAX_BYTES + one_record))
        self.assertLess(total, written)

    def test_under_cap_no_rollover(self):
        crashlog.note("vm22_small", n=1)
        log = crashlog.log_path()
        self.assertTrue(log.is_file())
        self.assertFalse(log.with_suffix(".log.1").exists())


class SupervisorSpawnRolloverTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_cap_value(self):
        self.assertEqual(supervisor.MAX_LOG_BYTES, 4 * MIB)

    def test_over_cap_moves_to_dot_one_and_replaces_old(self):
        out = self.dir / "server.out.log"
        old = self.dir / "server.out.log.1"
        old.write_bytes(b"older run\n")
        out.write_bytes(b"y" * (supervisor.MAX_LOG_BYTES + 1))
        supervisor._rotate(out)
        self.assertFalse(out.exists())
        self.assertEqual(old.stat().st_size, supervisor.MAX_LOG_BYTES + 1)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["server.out.log.1"])

    def test_at_cap_stays(self):
        out = self.dir / "server.err.log"
        out.write_bytes(b"z" * supervisor.MAX_LOG_BYTES)
        supervisor._rotate(out)
        self.assertEqual(out.stat().st_size, supervisor.MAX_LOG_BYTES)
        self.assertFalse((self.dir / "server.err.log.1").exists())


if __name__ == "__main__":
    unittest.main()
