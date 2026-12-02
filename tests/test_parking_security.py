"""Parking-lot security decisions: pinned link fetch, CSV formulas, auth buckets, Mermaid, terminal.

The resolver stub returns a public address once and a loopback address after that.
The fetch must connect to the first address. A second lookup would be the rebinding.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import ai_engine  # noqa: E402
import clipdrop  # noqa: E402
import hosting  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class LinkFetchPin(unittest.TestCase):
    def test_fetch_connects_to_the_address_it_already_checked(self):
        calls = []
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, port, *args, **kwargs):
            # Other lookups (a health probe on 127.0.0.1) are not this link.
            if host != "example.com":
                return real_getaddrinfo(host, port, *args, **kwargs)
            calls.append(host)
            ip = "93.184.216.34" if len(calls) == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        connected = []
        real_socket = socket.socket

        class RecordingSocket(real_socket):
            def connect(self, addr):
                connected.append(tuple(addr))
                if addr[0] == "93.184.216.34":
                    raise TimeoutError("stop before the network")
                return super().connect(addr)

        socket.getaddrinfo = fake_getaddrinfo
        socket.socket = RecordingSocket
        ai_engine.set_link_fetch_restricted(True)
        try:
            out = ai_engine._fetch_url_evidence(["http://example.com/article"])
        finally:
            socket.getaddrinfo = real_getaddrinfo
            socket.socket = real_socket
            ai_engine.set_link_fetch_restricted(False)
            ai_engine._pin_tls.pins = None
        self.assertEqual(calls, ["example.com"], calls)
        self.assertIn(("93.184.216.34", 80), connected)
        self.assertNotIn(("127.0.0.1", 80), connected)
        self.assertIn("fetch failed", out)
        self.assertNotIn("private or internal", out)

    def test_private_literal_is_still_refused(self):
        with self.assertRaises(ai_engine._PrivateAddress):
            ai_engine._check_public_url("http://127.0.0.1/secret")
        with self.assertRaises(ai_engine._PrivateAddress):
            ai_engine._check_public_url("http://169.254.169.254/latest/meta-data/")


class UsageCsvFormula(unittest.TestCase):
    def test_cells_starting_with_formula_marks_are_neutralised(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        events = folder / "events.jsonl"
        models = ["=1+1", "+1+1", "-1+1", "@SUM(A1)"]
        events.write_text(
            "\n".join(
                json.dumps({
                    "ts": 1,
                    "date": "2020-01-01T00:00:00Z",
                    "model": model,
                    "tokens": 1,
                    "cost": 0,
                    "type": "included",
                })
                for model in models
            )
            + "\n",
            encoding="utf-8",
        )
        old = (hosting.USAGE_FILE, hosting.USAGE_DIR)
        hosting.USAGE_FILE, hosting.USAGE_DIR = events, folder
        try:
            text = hosting.usage_csv()
        finally:
            hosting.USAGE_FILE, hosting.USAGE_DIR = old
        cells = [line.split(",")[2] for line in text.splitlines()[1:] if line.strip()]
        self.assertEqual(set(cells), {"'=1+1", "'+1+1", "'-1+1", "'@SUM(A1)"})
        for cell in cells:
            self.assertNotIn(cell[:1], "=+-@")


class AuthFailCap(unittest.TestCase):
    def test_address_buckets_are_capped_without_clearing_a_lockout(self):
        clipdrop._auth_fails.clear()
        old = clipdrop._AUTH_FAIL_MAX_BUCKETS
        clipdrop._AUTH_FAIL_MAX_BUCKETS = 5
        now = time.time()
        try:
            for _ in range(clipdrop._AUTH_FAIL_LIMIT):
                clipdrop._auth_fail_add("victim", now)
            self.assertTrue(clipdrop._auth_fail_blocked("victim", now))
            for i in range(30):
                clipdrop._auth_fail_add("other-%d" % i, now)
            self.assertLessEqual(len(clipdrop._auth_fails), clipdrop._AUTH_FAIL_MAX_BUCKETS)
            self.assertGreaterEqual(len(clipdrop._auth_fails["victim"]), clipdrop._AUTH_FAIL_LIMIT)
            self.assertTrue(clipdrop._auth_fail_blocked("victim", now))
            for _ in range(clipdrop._AUTH_FAIL_LIMIT):
                clipdrop._auth_fail_add("newbie", now)
            self.assertLessEqual(len(clipdrop._auth_fails), clipdrop._AUTH_FAIL_MAX_BUCKETS)
            self.assertTrue(clipdrop._auth_fail_blocked("newbie", now))
            self.assertTrue(clipdrop._auth_fail_blocked("victim", now))
        finally:
            clipdrop._AUTH_FAIL_MAX_BUCKETS = old
            clipdrop._auth_fails.clear()


class MermaidUrl(unittest.TestCase):
    def test_label_image_and_theme_css_do_not_fetch(self):
        script = r"""
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const code = fs.readFileSync(path.join(process.cwd(), "ui/sanitize.js"), "utf8");
const context = {};
vm.createContext(context);
function FakeEl(cls) {
  this.className = cls;
  this.classList = { contains: (c) => this.className.split(/\s+/).indexOf(c) >= 0 };
}
Object.defineProperty(FakeEl.prototype, "innerHTML", {
  configurable: true,
  enumerable: true,
  get() { return this._html || ""; },
  set(v) { this._html = v; }
});
context.Element = FakeEl;
context.window = context;
vm.runInContext(code, context);
const sample = [
  "<svg>",
  "<style>svg{background:url(https://evil.test/theme.png)} @import 'https://evil.test/i.css';</style>",
  '<image href="https://evil.test/node.png" />',
  "<img src='https://evil.test/label.png'>",
  '<path marker-end="url(#arrowHead)" />',
  "<rect fill=\"url('#grad')\" />",
  "</svg>"
].join("");
const out = context.AirSanitize.cleanMermaidSvg(sample);
if (/evil\.test/.test(out)) { console.error("fetch left in cleaner: " + out); process.exit(1); }
if (!/url\(#arrowHead\)/.test(out)) { console.error("fragment url dropped: " + out); process.exit(2); }
if (!/url\('#grad'\)/.test(out)) { console.error("quoted fragment dropped: " + out); process.exit(3); }
const el = new context.Element("mermaid");
el.innerHTML = sample;
if (/evil\.test/.test(el._html || "")) { console.error("hook still fetches: " + el._html); process.exit(4); }
if (!/url\(#arrowHead\)/.test(el._html || "")) { console.error("hook dropped marker: " + el._html); process.exit(5); }
const plain = new context.Element("chat");
plain.innerHTML = "<p>keep</p>";
if (plain._html !== "<p>keep</p>") { console.error("hook rewrote other html: " + plain._html); process.exit(6); }
"""
        proc = subprocess.run(
            ["node", "-"],
            input=script,
            text=True,
            capture_output=True,
            cwd=str(ROOT),
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_model_html_allow_list_has_no_style_attribute(self):
        src = (ROOT / "ui" / "sanitize.js").read_text(encoding="utf-8")
        attrs = src.split("var ATTRS=", 1)[1].split(";", 1)[0]
        self.assertNotIn("style", attrs)
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("mathNonce", page)
        self.assertIn("KXMATH", page)


class TerminalAllowList(unittest.TestCase):
    def test_allow_list_is_not_widened_and_is_not_called_a_boundary(self):
        from OpenIDE.terminal_pty import _allowed, run_command

        self.assertTrue(_allowed("git status"))
        text = (ROOT / "OpenIDE" / "terminal_pty.py").read_text(encoding="utf-8").lower()
        self.assertNotIn("security boundary", text)
        self.assertNotIn("authentication boundary", text)
        for cmd in ("bash -c id", "sh -c id", "curl https://example.com", "powershell -c id", "python -c \"print(1)\""):
            self.assertFalse(_allowed(cmd), cmd)
            out = run_command(cmd)
            self.assertFalse(out.get("ok"), cmd)
            err = ((out.get("error") or "") + (out.get("stderr") or "")).lower()
            self.assertNotIn("security boundary", err)
            self.assertNotIn("authentication boundary", err)


if __name__ == "__main__":
    unittest.main()
