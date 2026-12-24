"""VM-2.1: the liveness contract the VM monitor relies on.

The liveness probe is GET /api/health (the page polls it; /healthz and /health
are aliases served by the same branch in clipdrop.Handler.do_GET). It must:
answer 200 with no token, also to a remote device before a passcode is set
(it is in _S1_OPEN_PATHS), return a small fixed JSON key set, carry no secret,
host IP or hostname, and answer within 2 seconds.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import clipdrop  # noqa: E402

PROBE = "/api/health"
ALIASES = ("/healthz", "/health")
KEYS = {"ok", "service", "version"}
TUNNEL_HOST = "abc.trycloudflare.com"
PHONE_IP = "203.0.113.9"


class HealthContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {}, method="GET")
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            status = e.code
        return status, raw, time.monotonic() - t0

    def _assert_contract(self, status, raw, elapsed):
        self.assertEqual(status, 200, raw)
        self.assertLess(elapsed, 2.0)
        self.assertLess(len(raw), 256, "health body must stay small")
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(set(body), KEYS)
        self.assertIs(body["ok"], True)
        self.assertEqual(body["service"], "airgpt")
        self.assertIsInstance(body["version"], str)
        return raw.decode("utf-8")

    def _assert_no_leak(self, text):
        lower = text.lower()
        for word in ("token", "secret", "password", "passcode", "key", "auth"):
            self.assertNotIn(word, lower)
        leaks = {socket.gethostname(), socket.getfqdn(), "127.0.0.1", "0.0.0.0", PHONE_IP}
        try:
            leaks.update(socket.gethostbyname_ex(socket.gethostname())[2])
        except OSError:
            pass
        for item in leaks:
            if item and len(item) > 1:
                self.assertNotIn(item.lower(), lower)

    def test_probe_from_loopback_without_token(self):
        status, raw, elapsed = self._get(PROBE)
        text = self._assert_contract(status, raw, elapsed)
        self._assert_no_leak(text)

    def test_probe_from_remote_without_token_or_passcode(self):
        status, raw, elapsed = self._get(PROBE, {"Host": TUNNEL_HOST, "CF-Connecting-IP": PHONE_IP})
        text = self._assert_contract(status, raw, elapsed)
        self._assert_no_leak(text)
        self.assertNotIn(TUNNEL_HOST, text)

    def test_aliases_return_the_same_body(self):
        _, probe_raw, _ = self._get(PROBE)
        for path in ALIASES:
            status, raw, elapsed = self._get(path)
            self._assert_contract(status, raw, elapsed)
            self.assertEqual(json.loads(raw), json.loads(probe_raw), path)

    def test_probe_is_on_the_open_lists(self):
        self.assertIn(PROBE, clipdrop._S1_OPEN_PATHS)
        self.assertIn(PROBE, clipdrop._GUEST_GET)


if __name__ == "__main__":
    unittest.main()
