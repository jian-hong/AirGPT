"""Parking-lot backup decisions: deny-list restore, secrets, phone export, safety copies, cap.

These checks run on Linux. A reserved Windows name is refused here too, so a backup
made on this machine cannot plant one for a Windows host later.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import auth  # noqa: E402
import clipdrop  # noqa: E402
import db  # noqa: E402
from config import DATA_DIR  # noqa: E402


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buf.getvalue()


class RestoreRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dd = Path(self.tmp.name) / "data"
        self.dd.mkdir()
        self._old = clipdrop.DATA_DIR
        clipdrop.DATA_DIR = self.dd

    def tearDown(self):
        clipdrop.DATA_DIR = self._old
        self.tmp.cleanup()

    def test_reserved_name_and_control_file_are_refused_user_content_restores(self):
        (self.dd / "access_policy.json").write_text("ORIGINAL")
        (self.dd / "notes.txt").write_text("old")
        blob = _zip({
            "data/CON": "device",
            "data/access_policy.json": "EVIL",
            "data/notes.txt": "from-backup",
            "data/marketplace/hosting.json": '{"ok":1}',
            "data/skills/note.txt": "skill",
            "data/vault/n.txt": "vault",
        })
        code, out = clipdrop._restore_package(blob)
        self.assertEqual(code, 200, out)
        self.assertFalse((self.dd / "CON").exists(), "a reserved Windows name must be refused on Linux")
        self.assertEqual((self.dd / "access_policy.json").read_text(), "ORIGINAL")
        self.assertEqual((self.dd / "notes.txt").read_text(), "from-backup")
        self.assertEqual((self.dd / "marketplace" / "hosting.json").read_text(), '{"ok":1}')
        self.assertEqual((self.dd / "skills" / "note.txt").read_text(), "skill")
        self.assertEqual((self.dd / "vault" / "n.txt").read_text(), "vault")
        skipped = {s["file"]: s["why"] for s in out["skipped"]}
        self.assertIn("data/CON", skipped)
        self.assertIn("reserved", skipped["data/CON"].lower())
        self.assertIn("data/access_policy.json", skipped)
        self.assertTrue(skipped["data/access_policy.json"])
        self.assertEqual(out["restored"], 4)

    def test_api_keys_stay_out_of_the_backup(self):
        (self.dd / "notes.txt").write_text("hello")
        (self.dd / "env.local").write_text("OPENAI_API_KEY=sk-PARKINGKEY\n")
        (self.dd / "auth_tokens.json").write_text('{"tok":"sekret-token"}')
        (self.dd / ".env").write_text("K=sk-DOTENV\n")
        zf = zipfile.ZipFile(io.BytesIO(clipdrop._export_package()))
        names = zf.namelist()
        self.assertIn("data/notes.txt", names)
        for secret in ("data/env.local", "data/auth_tokens.json", "data/.env", "env.local"):
            self.assertNotIn(secret, names)
        raw = b"".join(zf.read(n) for n in names)
        self.assertNotIn(b"sk-PARKINGKEY", raw)
        self.assertNotIn(b"sekret-token", raw)
        self.assertNotIn(b"sk-DOTENV", raw)
        left = {x["file"] for x in json.loads(zf.read("MANIFEST.json"))["left_out"]}
        self.assertIn("env.local", left)
        self.assertIn("auth_tokens.json", left)

    def test_successful_restore_keeps_only_three_safety_zips(self):
        (self.dd / "notes.txt").write_text("now")
        for i in range(1, 5):
            p = self.dd / f"pre-restore-2020010{i}-000000.zip"
            p.write_bytes(b"old")
            os.utime(p, (i, i))
        code, out = clipdrop._restore_package(_zip({"data/notes.txt": "next"}))
        self.assertEqual(code, 200, out)
        left = sorted(p.name for p in self.dd.glob("pre-restore-*.zip"))
        self.assertEqual(len(left), 3)
        self.assertEqual(len(left), clipdrop._SAFETY_ZIP_KEEP)
        self.assertNotIn("pre-restore-20200101-000000.zip", left)
        self.assertNotIn("pre-restore-20200102-000000.zip", left)
        self.assertIn("pre-restore-20200103-000000.zip", left)
        self.assertIn("pre-restore-20200104-000000.zip", left)
        safety = Path(out["safety_copy"])
        self.assertTrue(safety.is_file())
        self.assertIn(safety.name, left)
        self.assertEqual((self.dd / "notes.txt").read_text(), "next")

    def test_over_cap_names_the_cap_and_says_there_is_no_override(self):
        old = clipdrop._RESTORE_MIN_CAP
        clipdrop._RESTORE_MIN_CAP = 1000
        try:
            (self.dd / "notes.txt").write_text("keep")
            have = sum(f.stat().st_size for f in self.dd.rglob("*") if f.is_file())
            cap = max(1000, clipdrop._RESTORE_CAP_FACTOR * have)
            before = (self.dd / "notes.txt").read_text()
            code, out = clipdrop._restore_package(_zip({"data/big.bin": b"x" * (cap + 1)}))
        finally:
            clipdrop._RESTORE_MIN_CAP = old
        self.assertEqual(code, 400, out)
        self.assertIn("far more", out["error"])
        self.assertIn(str(out.get("cap", cap)), out["error"])
        self.assertEqual(out.get("cap"), cap)
        self.assertIn("no override", out["error"])
        self.assertEqual((self.dd / "notes.txt").read_text(), before)
        self.assertFalse(list(self.dd.glob("pre-restore-*")))
        self.assertFalse((self.dd / "big.bin").exists())


class PhoneAndGuestExport(unittest.TestCase):
    """A joined phone may export one chat. A share guest may not. Neither gets /api/export."""

    TUNNEL = "x.trycloudflare.com"
    STATE = ("workspace.json", "auth_tokens.json", "token_session_acl.json", "session_shares.json", "token_meta.json")

    @classmethod
    def setUpClass(cls):
        cls._saved = {}
        for name in cls.STATE:
            f = DATA_DIR / name
            cls._saved[name] = f.read_bytes() if f.is_file() else None
            if f.is_file():
                f.unlink()
        auth._tokens.clear()
        auth._session_shares.clear()
        cls.host_tok = auth.init_workspace("host@example.com", "abcd1")["token"]
        cls.joined = auth.join_workspace("abcd1")["token"]
        cls.sid_a = db.create_session("Guest chat A")["id"]
        cls.sid_b = db.create_session("Secret chat B")["id"]
        db.add_message(device_ip="1.1.1.1", device_name="d", text="A-TEXT-visible", source="chat", session_id=cls.sid_a)
        db.add_message(device_ip="1.1.1.1", device_name="d", text="TOP-SECRET-B-MESSAGE", source="chat", session_id=cls.sid_b)
        cls.view = cls._share(cls.sid_a, "view")
        cls.post = cls._share(cls.sid_a, "post")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]
        cls._nonce = {}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for name, data in cls._saved.items():
            f = DATA_DIR / name
            if data is None:
                if f.is_file():
                    f.unlink()
            else:
                f.write_bytes(data)
        auth._tokens.clear()
        auth._session_shares.clear()
        try:
            db.delete_session(cls.sid_a)
            db.delete_session(cls.sid_b)
        except Exception:
            pass

    @staticmethod
    def _share(sid, acl):
        share = auth.issue_session_share(sid, acl=acl, host_verified=True)["share_token"]
        return auth.redeem_session_share(share)["token"]

    @classmethod
    def _establish(cls, tok):
        if tok not in cls._nonce:
            c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=15)
            c.request("POST", "/api/establish", headers={
                "Host": cls.TUNNEL, "X-AirGPT-Token": tok, "CF-Connecting-IP": "9.9.250.1",
            })
            cls._nonce[tok] = json.loads(c.getresponse().read())["session_nonce"]
            c.close()
        return cls._nonce[tok]

    def req(self, method, path, tok):
        h = {"Host": self.TUNNEL, "CF-Connecting-IP": "9.9.1.8", "X-AirGPT-Token": tok,
             "X-AirGPT-Session-Nonce": self._establish(tok)}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        c.request(method, path, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = raw.decode("utf-8", "replace")
        return r.status, body

    def test_phone_exports_one_chat_not_the_whole_pc(self):
        st, body = self.req("GET", "/api/sessions/export?session_id=%d&format=md" % self.sid_a, self.joined)
        self.assertEqual(st, 200, body)
        self.assertIn("A-TEXT-visible", body)
        for path in ("/api/export", "/api/export?package=1"):
            st, out = self.req("GET", path, self.joined)
            self.assertEqual(st, 403, path)
            self.assertIn("host", str(out).lower())

    def test_share_guest_cannot_export(self):
        for tok in (self.view, self.post):
            st, out = self.req("GET", "/api/sessions/export?session_id=%d&format=md" % self.sid_a, tok)
            self.assertEqual(st, 403, out)
            self.assertIn("export", str(out).lower())
            st, out = self.req("GET", "/api/sessions/export?session_id=%d&format=md" % self.sid_b, tok)
            self.assertEqual(st, 404, out)
            self.assertNotIn("TOP-SECRET", str(out))
            st, _ = self.req("GET", "/api/export?package=1", tok)
            self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main()
