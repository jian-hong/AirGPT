"""VM-2.2: the server comes back after a stop, and the data is still there.

Starts the real app (clipdrop.main) as a child process twice on the same tmp
data folder. The first run saves one snippet through POST /api/snippets, the
second run must list it.

Port: clipdrop.py fixes PORT = 8765 and reads no env override, and 8765 is a
live service on the agent VM. The child is started with `python -c` that sets
clipdrop.PORT to a free ephemeral port before calling clipdrop.main(). That is
the only difference from `python clipdrop.py`. No app code changes.

Stop: proc.terminate(). On POSIX that is SIGTERM, what systemd sends. Python
keeps the default SIGTERM action, so the process ends at once with -SIGTERM:
no Python shutdown code runs, atexit does not run, and the app prints no
shutdown line. The test pins that: the last crash.log record after the stop is
still the "start" note, never an "exit" record. The data survives because each
write is committed before the HTTP answer. On Windows, terminate() is
TerminateProcess with exit code 1.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE_PORT = 8765
HEALTH = "/api/health"
BOOT_SECONDS = 90.0

_CHILD = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import clipdrop\n"
    "clipdrop.PORT = int(sys.argv[2])\n"
    "clipdrop.main()\n"
)

# A clean stop by terminate(), per platform. See the module docstring.
STOP_CODES = (0, 1) if os.name == "nt" else (0, -signal.SIGTERM)


def _free_port() -> int:
    for _ in range(20):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        finally:
            s.close()
        if port != LIVE_PORT:
            return port
    raise RuntimeError("no free ephemeral port")


def _child_env(data_dir: str, home: str) -> dict:
    """Only what the child needs. No tokens, no provider keys, nothing inherited."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": home,
        "AIRGPT_DATA_DIR": data_dir,
        "AIRGPT_BIND": "127.0.0.1",
        "AIRGPT_TUNNEL": "0",
        "AIRGPT_NO_BROWSER": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.name == "nt":
        # Windows cannot start Python, sockets or temp files without these.
        for key in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        env.update(USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, TEMP=home, TMP=home)
    return env


def _call(port: int, path: str, payload=None, timeout: float = 10.0):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def _crash_records(data_dir: str) -> list[dict]:
    path = Path(data_dir) / "crash.log"
    out = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("{"):
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


class RestartTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self._tmp.name, "data")
        self.home = os.path.join(self._tmp.name, "home")
        os.makedirs(self.data_dir)
        os.makedirs(self.home)
        self.env = _child_env(self.data_dir, self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def _start(self, port: int, log: Path) -> subprocess.Popen:
        self.assertNotEqual(port, LIVE_PORT)
        fh = open(log, "wb")
        try:
            return subprocess.Popen([sys.executable, "-c", _CHILD, str(ROOT), str(port)],
                                    cwd=self._tmp.name, env=self.env, stdin=subprocess.DEVNULL,
                                    stdout=fh, stderr=subprocess.STDOUT)
        finally:
            fh.close()

    def _wait_healthy(self, proc: subprocess.Popen, port: int, log: Path) -> None:
        deadline = time.monotonic() + BOOT_SECONDS
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.fail(f"server exited {proc.returncode} before health:\n{log.read_text(errors='replace')[-2000:]}")
            try:
                code, body = _call(port, HEALTH, timeout=2.0)
                if code == 200:
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.25)
        self.fail(f"no 200 from {HEALTH} in {BOOT_SECONDS}s:\n{log.read_text(errors='replace')[-2000:]}")

    def _stop(self, proc: subprocess.Popen) -> int:
        proc.terminate()
        return proc.wait(timeout=20)

    @staticmethod
    def _kill(proc) -> None:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)

    def test_item_survives_a_stop_and_start(self):
        logs = Path(self._tmp.name)
        port1 = _free_port()
        first = second = None
        try:
            first = self._start(port1, logs / "run1.log")
            self._wait_healthy(first, port1, logs / "run1.log")
            self.assertEqual(_call(port1, "/api/snippets")[1].get("items"), [])
            code, saved = _call(port1, "/api/snippets", {"title": "VM-2.2 restart", "body": "kept {{x}}"})
            self.assertEqual(code, 200, saved)
            sid = saved["item"]["id"]

            self.assertIn(self._stop(first), STOP_CODES)
            records = _crash_records(self.data_dir)
            self.assertTrue(records, "crash.log has no records after the first run")
            # Pinned: a SIGTERM stop writes no shutdown line. The last record is the boot note.
            self.assertEqual((records[-1].get("kind"), records[-1].get("event")), ("note", "start"))
            self.assertNotIn("exit", [r.get("kind") for r in records])

            port2 = _free_port()
            second = self._start(port2, logs / "run2.log")
            self._wait_healthy(second, port2, logs / "run2.log")
            code, got = _call(port2, "/api/snippets")
            self.assertEqual(code, 200, got)
            items = got.get("items") or []
            self.assertEqual([(i["title"], i["body"]) for i in items], [("VM-2.2 restart", "kept {{x}}")])
            self.assertEqual(items[0]["id"], sid)
            self.assertIn(self._stop(second), STOP_CODES)
            starts = [r for r in _crash_records(self.data_dir) if r.get("event") == "start"]
            self.assertEqual(len(starts), 2)
        finally:
            self._kill(first)
            self._kill(second)


if __name__ == "__main__":
    unittest.main()
