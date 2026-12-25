"""EPIC-D10 / S1-02 (F92a): a joined guest holds a token, not the host's machine.

The host-only gate is a deny-list. Anything not on it is open to every token holder,
including a phone that scanned the QR. Six surfaces were open: the config export (zips
all of data/ plus env.local), the credential / token / hash / licence / database files
under /data/, the Netie account routes (`_auth_ok` returns True for every one of them,
so the prefix is the only guard), the keystroke-notes recorder, the licence write, and
PATCH, which ran `_auth_ok` and nothing else.

These tests drive the HTTP a guest actually receives. A loopback-only request would
false-green: the phone's identity is a forwarded header, not `client_address[0]`, so
every guest call here carries a tunnel `Host`, `CF-Connecting-IP` and a real join token
(the same harness as test_host_gate_header_spoof.py and test_s1_passcode_posture.py).

Anything that has a side effect outside the process (keystroke hook, Netie session in
%LOCALAPPDATA%, licence file, the export zip, session rows) is replaced with a recorder,
so a refusal is proved by "the handler never ran", not only by the status code, and the
file is safe to run against code that still has the hole.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import access_policy  # noqa: E402
import agent_store  # noqa: E402
import auth  # noqa: E402
import clipdrop  # noqa: E402

TUNNEL_HOST = "abc.trycloudflare.com"
PHONE_IP = "203.0.113.9"
PASSCODE = "secret123"
HOST_EMAIL = "host@example.com"
HOST_ONLY_BODY = {"error": "host only"}
FAKE_ZIP = b"PK\x03\x04-fake-export-package"


class _Recorder:
    """Stand-in for a module whose real calls leave the process."""

    def __init__(self, **returns):
        self.calls: list[tuple] = []
        self._returns = returns

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def _call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            ret = self._returns.get(name, {"ok": True})
            return ret() if callable(ret) else ret

        return _call

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


class GuestBoundaryBase(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: Windows keeps a sqlite handle open on some runs.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data = Path(self._tmp.name) / "data"
        self.data.mkdir()

        # Auth files live INSIDE the scratch data dir, so the /data/ tests ask for the
        # real thing: the file holding the guest's own token and the passcode hash.
        self._saved = {
            "ws": auth.WORKSPACE_FILE,
            "toks": auth.TOKENS_FILE,
            "tokens": dict(auth._tokens),
            "data_dir": clipdrop.DATA_DIR,
            "files": clipdrop.db.FILES,
            "thumbs": clipdrop.db.THUMBS,
            "policy": access_policy.POLICY_FILE,
            "input_notes": clipdrop.input_notes,
            "netie_id": clipdrop.netie_id,
            "app_license": clipdrop.app_license,
            "export": clipdrop._export_package,
        }
        auth.WORKSPACE_FILE = self.data / "workspace.json"
        auth.TOKENS_FILE = self.data / "auth_tokens.json"
        auth._tokens.clear()
        clipdrop.DATA_DIR = self.data
        clipdrop.db.FILES = self.data / "files"
        clipdrop.db.THUMBS = self.data / "thumbs"
        access_policy.POLICY_FILE = self.data / "access_policy.json"

        self.notes = _Recorder(
            status={"recording": False},
            list_notes=[],
            read_note="KEYSTROKES-SECRET",
            start_recording={"ok": True, "recording": True},
            stop_recording={"ok": True, "recording": False},
        )
        self.netie = _Recorder(status={"ok": True, "email": "netie-secret@example.com"})
        self.lic = _Recorder(get_status={
            "sku": "personal", "business_features": False, "can_use_tunnel": True,
            "can_use_ai": True,
        })
        self.export_calls: list[int] = []

        def _fake_export() -> bytes:
            self.export_calls.append(1)
            return FAKE_ZIP

        clipdrop.input_notes = self.notes
        clipdrop.netie_id = self.netie
        clipdrop.app_license = self.lic
        clipdrop._export_package = _fake_export

        clipdrop._establish.clear()
        clipdrop._establish_token.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        auth.WORKSPACE_FILE = self._saved["ws"]
        auth.TOKENS_FILE = self._saved["toks"]
        auth._tokens.clear()
        auth._tokens.update(self._saved["tokens"])
        clipdrop.DATA_DIR = self._saved["data_dir"]
        clipdrop.db.FILES = self._saved["files"]
        clipdrop.db.THUMBS = self._saved["thumbs"]
        access_policy.POLICY_FILE = self._saved["policy"]
        clipdrop.input_notes = self._saved["input_notes"]
        clipdrop.netie_id = self._saved["netie_id"]
        clipdrop.app_license = self._saved["app_license"]
        clipdrop._export_package = self._saved["export"]
        clipdrop._establish.clear()
        clipdrop._establish_token.clear()
        self._tmp.cleanup()

    # ----- helpers -----------------------------------------------------------------
    def _arm(self):
        """Host sets a passcode; a phone joins with it and holds a real token."""
        auth.init_workspace(HOST_EMAIL, PASSCODE)
        self.guest_token = auth.join_workspace(PASSCODE)["token"]
        self.pass_hash = json.loads(auth.WORKSPACE_FILE.read_text(encoding="utf-8"))["pass_hash"]

    def _guest(self, extra=None, token=True):
        h = {
            "Host": TUNNEL_HOST,
            "CF-Connecting-IP": PHONE_IP,
            "Content-Type": "application/json",
        }
        if token:
            h["X-AirGPT-Token"] = self.guest_token
        if extra:
            h.update(extra)
        return h

    def _host(self, extra=None):
        h = {"Content-Type": "application/json"}
        if extra:
            h.update(extra)
        return h

    def _raw(self, method, path, headers=None, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def _call(self, method, path, headers=None, body=None):
        code, headers, raw = self._raw(method, path, headers, body)
        try:
            payload = json.loads(raw.decode() or "{}") if raw else {}
        except ValueError:
            payload = {"_non_json": True}
        return code, headers, payload

    def _assert_host_only(self, code, body, what=""):
        self.assertEqual(code, 403, f"{what}: {body}")
        self.assertEqual(body, HOST_ONLY_BODY, what)

    def _assert_s1(self, code, body):
        self.assertEqual(code, 403, body)
        self.assertEqual(body.get("code"), "s1_passcode_required", body)
        self.assertTrue(body.get("s1"), body)

    def _put(self, rel: str, content: bytes) -> Path:
        p = self.data / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return p


class GuestExportTest(GuestBoundaryBase):
    def setUp(self):
        super().setUp()
        self._arm()

    def test_export_package_is_host_only(self):
        code, headers, raw = self._raw("GET", "/api/export?package=1", self._guest())
        self.assertEqual(code, 403, raw[:80])
        self.assertEqual(json.loads(raw.decode()), HOST_ONLY_BODY)
        self.assertNotIn(b"PK", raw[:4], "a guest was handed the zip")
        self.assertEqual(self.export_calls, [], "_export_package ran for a guest")

    def test_export_history_is_host_only(self):
        code, _h, body = self._call("GET", "/api/export", self._guest())
        self._assert_host_only(code, body)


class GuestDataFilesTest(GuestBoundaryBase):
    """GET /data/<path>: the host's secrets are not uploads."""

    def setUp(self):
        super().setUp()
        self._arm()  # writes data/workspace.json (passcode hash) and data/auth_tokens.json
        self._put("join_codes.json", b'{"codes": "JOIN-CODE-MARKER"}')
        self._put("license.json", b'{"key": "LICENSE-KEY-MARKER"}')
        self._put("access_policy.json", b'{"mode": "business"}')
        self._put("token_meta.json", b'{"t": "TOKEN-META-MARKER"}')
        self._put("audit.jsonl", b'{"ev": "AUDIT-MARKER"}\n')
        self._put("clipdrop.db", b"SQLite format 3\x00DB-MARKER")
        self._put("clipdrop.db-wal", b"WAL-MARKER")
        self._put("clipdrop.db-shm", b"SHM-MARKER")
        self._put("openvault_connect_pack.json", b'{"pack": "PACK-MARKER"}')
        self._put("vault/keys.json", b'{"k": "VAULT-MARKER"}')
        self._put("input_notes/2026-10-06.md", b"NOTES-MARKER typed text")
        self._put("backups/clipdrop-backup.db", b"BACKUP-DB-MARKER")
        self._put("memory/mem.json", b'{"m": "MEMORY-MARKER"}')
        self.png = b"\x89PNG\r\n\x1a\n" + b"UPLOAD-BYTES" * 8
        self._put("files/2026-10-06/abc1234567.png", self.png)
        self._put("files/2026-10-06/note.txt", b"plain upload")
        self._put("thumbs/abc1234567.jpg", b"\xff\xd8\xff-thumb")
        self.markers = (
            b"JOIN-CODE-MARKER", b"LICENSE-KEY-MARKER", b"TOKEN-META-MARKER", b"AUDIT-MARKER",
            b"DB-MARKER", b"WAL-MARKER", b"SHM-MARKER", b"PACK-MARKER", b"VAULT-MARKER",
            b"NOTES-MARKER", b"BACKUP-DB-MARKER", b"MEMORY-MARKER",
            self.pass_hash.encode(), self.guest_token.encode(),
        )

    def _guest_get(self, rel: str, **kw):
        return self._raw("GET", "/data/" + rel, self._guest(**kw))

    def _assert_denied(self, rel: str):
        code, _h, raw = self._guest_get(rel)
        self.assertEqual(code, 403, f"/data/{rel} -> {code} {raw[:80]!r}")
        self.assertEqual(json.loads(raw.decode()), HOST_ONLY_BODY, rel)
        for m in self.markers:
            self.assertNotIn(m, raw, f"/data/{rel} leaked {m!r}")

    def test_credential_and_token_files_are_denied(self):
        for rel in ("auth_tokens.json", "token_meta.json", "join_codes.json", "access_policy.json",
                    "openvault_connect_pack.json"):
            self._assert_denied(rel)

    def test_passcode_hash_file_is_denied(self):
        self.assertIn(self.pass_hash, (self.data / "workspace.json").read_text(encoding="utf-8"))
        self._assert_denied("workspace.json")

    def test_licence_file_is_denied(self):
        self._assert_denied("license.json")

    def test_audit_trail_is_denied(self):
        self._assert_denied("audit.jsonl")

    def test_database_files_are_denied(self):
        for rel in ("clipdrop.db", "clipdrop.db-wal", "clipdrop.db-shm", "backups/clipdrop-backup.db"):
            self._assert_denied(rel)

    def test_state_in_sibling_folders_is_denied(self):
        """Not only root-level files: vault/, input_notes/, memory/ are state too."""
        for rel in ("vault/keys.json", "input_notes/2026-10-06.md", "memory/mem.json"):
            self._assert_denied(rel)

    def test_a_denied_name_is_refused_whether_or_not_it_exists(self):
        """A guest must not be able to tell a present credential file from an absent one."""
        code, _h, raw = self._guest_get("no_such_state_file.json")
        self.assertEqual(code, 403, raw[:80])
        code, _h, raw = self._guest_get("")
        self.assertEqual(code, 403, raw[:80])

    def test_spelling_tricks_do_not_reach_a_secret(self):
        """Case, percent-encoding, a trailing dot and a traversal all name a root-level file."""
        for rel in ("AUTH_TOKENS.JSON", "Workspace.Json", "%61uth_tokens.json", "auth_tokens.json.",
                    "files/../auth_tokens.json", "files/%2e%2e/workspace.json",
                    "thumbs/..%5cworkspace.json", "FILES/../clipdrop.db"):
            code, _h, raw = self._guest_get(rel)
            self.assertIn(code, (400, 403), f"/data/{rel} -> {code} {raw[:80]!r}")
            for m in self.markers:
                self.assertNotIn(m, raw, f"/data/{rel} leaked {m!r}")

    def test_the_guests_own_token_file_is_not_downloadable_by_query_token(self):
        """The UI sends the token as ?token= on /data/ URLs; that must not unlock secrets."""
        code, _h, raw = self._raw(
            "GET", f"/data/auth_tokens.json?token={self.guest_token}",
            {"Host": TUNNEL_HOST, "CF-Connecting-IP": PHONE_IP},
        )
        self.assertEqual(code, 403, raw[:80])
        self.assertNotIn(self.guest_token.encode(), raw)

    def test_uploads_the_ui_uses_are_still_served_to_a_guest(self):
        code, headers, raw = self._guest_get("files/2026-10-06/abc1234567.png")
        self.assertEqual(code, 200)
        self.assertEqual(raw, self.png)
        self.assertIn("image/png", headers.get("Content-Type", ""))
        code, _h, raw = self._guest_get("thumbs/abc1234567.jpg")
        self.assertEqual(code, 200)
        self.assertEqual(raw, b"\xff\xd8\xff-thumb")
        code, _h, raw = self._guest_get("files/2026-10-06/note.txt")
        self.assertEqual((code, raw), (200, b"plain upload"))

    def test_uploads_work_with_the_query_token_the_ui_actually_sends(self):
        """index.html fileUrl()/thumbUrl() append ?token= (an <img src> cannot set a header)."""
        code, _h, raw = self._raw(
            "GET", f"/data/files/2026-10-06/abc1234567.png?token={self.guest_token}",
            {"Host": TUNNEL_HOST, "CF-Connecting-IP": PHONE_IP},
        )
        self.assertEqual(code, 200, raw[:80])
        self.assertEqual(raw, self.png)

    def test_a_missing_upload_is_still_a_404_for_a_guest(self):
        code, _h, _raw = self._guest_get("files/2026-10-06/not-there.png")
        self.assertEqual(code, 404)

    def test_local_host_still_reads_the_whole_data_tree(self):
        """R-0005: the host must keep access to what it already had."""
        for rel, needle in (
            ("workspace.json", self.pass_hash.encode()),
            ("audit.jsonl", b"AUDIT-MARKER"),
            ("clipdrop.db", b"DB-MARKER"),
            ("vault/keys.json", b"VAULT-MARKER"),
            ("files/2026-10-06/abc1234567.png", b"UPLOAD-BYTES"),
        ):
            code, _h, raw = self._raw("GET", "/data/" + rel, self._host())
            self.assertEqual(code, 200, f"host lost /data/{rel}")
            self.assertIn(needle, raw)


class GuestNotesTest(GuestBoundaryBase):
    """/api/input-notes drives a system-wide keystroke recorder."""

    def setUp(self):
        super().setUp()
        self._arm()

    def test_notes_list_is_host_only(self):
        code, _h, body = self._call("GET", "/api/input-notes", self._guest())
        self._assert_host_only(code, body)
        self.assertEqual(self.notes.calls, [])

    def test_notes_read_is_host_only(self):
        code, _h, body = self._call("GET", "/api/input-notes?file=2026-10-06.md", self._guest())
        self._assert_host_only(code, body)
        self.assertNotIn("KEYSTROKES-SECRET", json.dumps(body))
        self.assertEqual(self.notes.calls, [])

    def test_notes_start_is_host_only(self):
        code, _h, body = self._call("POST", "/api/input-notes/start", self._guest(), {})
        self._assert_host_only(code, body)
        self.assertEqual(self.notes.calls, [], "a guest started the keystroke recorder")

    def test_notes_stop_is_host_only(self):
        code, _h, body = self._call("POST", "/api/input-notes/stop", self._guest(), {})
        self._assert_host_only(code, body)
        self.assertEqual(self.notes.calls, [])

    def test_notes_append_is_host_only(self):
        code, _h, body = self._call("POST", "/api/input-notes/append", self._guest(), {"text": "x"})
        self._assert_host_only(code, body)
        self.assertEqual(self.notes.calls, [])

    def test_local_host_keeps_the_notes_routes(self):
        code, _h, body = self._call("GET", "/api/input-notes", self._host())
        self.assertEqual(code, 200, body)
        self.assertTrue(body.get("ok"), body)
        code, _h, body = self._call("GET", "/api/input-notes?file=2026-10-06.md", self._host())
        self.assertEqual(code, 200, body)
        self.assertEqual(body.get("content"), "KEYSTROKES-SECRET")
        code, _h, body = self._call("POST", "/api/input-notes/start", self._host(), {})
        self.assertEqual(code, 200, body)
        code, _h, body = self._call("POST", "/api/input-notes/stop", self._host(), {})
        self.assertEqual(code, 200, body)
        self.assertIn("start_recording", self.notes.names())
        self.assertIn("stop_recording", self.notes.names())


class GuestNetieTest(GuestBoundaryBase):
    """_auth_ok returns True for /api/netie/*, so only the host-only prefix guards these."""

    def setUp(self):
        super().setUp()
        self._arm()

    def test_netie_account_read_is_host_only(self):
        code, _h, body = self._call("GET", "/api/netie/account", self._guest())
        self._assert_host_only(code, body)
        self.assertNotIn("netie-secret@example.com", json.dumps(body))
        self.assertEqual(self.netie.calls, [])

    def test_netie_account_read_is_host_only_without_a_token(self):
        code, _h, body = self._call("GET", "/api/netie/account", self._guest(token=False))
        self._assert_host_only(code, body)
        self.assertEqual(self.netie.calls, [])

    def test_netie_relink_is_host_only(self):
        code, _h, body = self._call(
            "POST", "/api/netie/account", self._guest(),
            {"action": "link", "email": "evil@example.com"},
        )
        self._assert_host_only(code, body)
        self.assertEqual(self.netie.calls, [], "a guest relinked the host's Netie account")

    def test_netie_logout_is_host_only(self):
        code, _h, body = self._call("POST", "/api/netie/account", self._guest(), {"action": "logout"})
        self._assert_host_only(code, body)
        self.assertEqual(self.netie.calls, [], "a guest logged the host out of Netie")

    def test_netie_login_is_host_only(self):
        code, _h, body = self._call(
            "POST", "/api/netie/account", self._guest(),
            {"action": "login", "email": "a@b.c", "password": "x"},
        )
        self._assert_host_only(code, body)
        self.assertEqual(self.netie.calls, [])

    def test_local_host_keeps_the_netie_account(self):
        code, _h, body = self._call("GET", "/api/netie/account", self._host())
        self.assertEqual(code, 200, body)
        self.assertEqual(body.get("email"), "netie-secret@example.com")
        code, _h, body = self._call("POST", "/api/netie/account", self._host(), {"action": "logout"})
        self.assertEqual(code, 200, body)
        self.assertIn("clear_session", self.netie.names())


class GuestLicenceTest(GuestBoundaryBase):
    def setUp(self):
        super().setUp()
        self._arm()

    def test_licence_activation_is_host_only(self):
        code, _h, body = self._call(
            "POST", "/api/license", self._guest(),
            {"activate": True, "key": "ANY-KEY", "email": "evil@example.com"},
        )
        self._assert_host_only(code, body)
        self.assertEqual(self.lic.names().count("activate_license"), 0, "a guest activated a licence")

    def test_licence_email_write_is_host_only(self):
        code, _h, body = self._call("POST", "/api/license", self._guest(), {"email": "evil@example.com"})
        self._assert_host_only(code, body)
        self.assertNotIn("set_email", self.lic.names(), "a guest rewrote the licence email")
        self.assertEqual(self.netie.calls, [], "a guest relinked Netie through the licence route")

    def test_licence_write_by_other_methods_is_host_only(self):
        for method in ("PATCH", "DELETE"):
            code, _h, body = self._call(method, "/api/license", self._guest(), {"email": "x@y.z"})
            self._assert_host_only(code, body, method)
        self.assertEqual(self.lic.names().count("activate_license"), 0)
        self.assertNotIn("set_email", self.lic.names())

    def test_licence_status_read_stays_open_for_the_plan_chip(self):
        code, _h, body = self._call("GET", "/api/license", self._guest())
        self.assertEqual(code, 200, body)
        self.assertEqual(body.get("sku"), "personal")

    def test_licence_write_is_a_method_rule_not_a_prefix(self):
        self.assertFalse(clipdrop._is_host_only_path("/api/license"))
        self.assertTrue(clipdrop._is_host_only_write("POST", "/api/license"))
        self.assertTrue(clipdrop._is_host_only_write("PUT", "/api/license"))
        self.assertFalse(clipdrop._is_host_only_write("GET", "/api/license"))
        self.assertFalse(clipdrop._is_host_only_write("HEAD", "/api/license"))
        self.assertFalse(clipdrop._is_host_only_write("POST", "/api/license/other"))

    def test_local_host_keeps_the_licence_write(self):
        code, _h, body = self._call("POST", "/api/license", self._host(), {"email": "me@example.com"})
        self.assertEqual(code, 200, body)
        self.assertIn("set_email", self.lic.names())
        code, _h, body = self._call(
            "POST", "/api/license", self._host(), {"activate": True, "key": "K", "email": "me@example.com"},
        )
        self.assertEqual(code, 200, body)
        self.assertIn("activate_license", self.lic.names())


class GuestPatchTest(GuestBoundaryBase):
    """do_PATCH ran _auth_ok alone: no S1, no host-only gate, no establish."""

    def setUp(self):
        super().setUp()
        self._meta = mock.patch.object(clipdrop.db, "update_session_meta", return_value=None)
        self.meta = self._meta.start()
        self._pin = mock.patch.object(agent_store, "set_agent_pinned", return_value={"id": 1})
        self.pin = self._pin.start()

    def tearDown(self):
        self._meta.stop()
        self._pin.stop()
        super().tearDown()

    def test_phone_without_passcode_patch_is_s1_refused(self):
        """No passcode exists: a remote PATCH must get code=s1_passcode_required."""
        self.assertFalse(auth.status()["passcode_set"])
        code, _h, body = self._call(
            "PATCH", "/api/sessions/1", self._guest(token=False), {"title": "hijacked"},
        )
        self._assert_s1(code, body)
        self.meta.assert_not_called()

    def test_phone_without_passcode_patch_with_a_token_is_s1_refused(self):
        self.assertFalse(auth.status()["passcode_set"])
        headers = self._guest(token=False, extra={"X-AirGPT-Token": "any-token-at-all"})
        code, _h, body = self._call("PATCH", "/api/agents/1", headers, {"pinned": True})
        self._assert_s1(code, body)
        self.pin.assert_not_called()

    def test_guest_patch_of_a_host_only_prefix_is_host_only(self):
        self._arm()
        code, _h, body = self._call("PATCH", "/api/agents/1", self._guest(), {"pinned": True})
        self._assert_host_only(code, body)
        self.pin.assert_not_called()
        code, _h, body = self._call("PATCH", "/api/cortex/routines/x", self._guest(), {})
        self._assert_host_only(code, body)

    def test_guest_patch_needs_the_handshake_where_post_does(self):
        """_needs_establish covers /api/ai*: PATCH there must be bound the way POST is."""
        self._arm()
        code, _h, body = self._call("PATCH", "/api/ai/config", self._guest(), {})
        self.assertEqual(code, 403, body)
        self.assertIn(body.get("code"), ("establish_required", "establish_unbound"), body)
        self.assertTrue(body.get("establish"), body)
        code, _h, est = self._call("POST", "/api/establish", self._guest())
        self.assertEqual(code, 200, est)
        code, _h, body = self._call(
            "PATCH", "/api/ai/config",
            self._guest({clipdrop.SESSION_NONCE_HEADER: est["session_nonce"]}), {},
        )
        # Past the gates; there is simply no PATCH route here.
        self.assertEqual(code, 404, body)

    def test_guest_patch_of_its_own_session_still_works(self):
        """R-0005: PATCH /api/sessions/ is a guest action; the new gates must not kill it."""
        self._arm()
        code, _h, body = self._call("PATCH", "/api/sessions/7", self._guest(), {"title": "mine"})
        self.assertEqual(code, 200, body)
        self.meta.assert_called_once()

    def test_local_host_patch_is_unchanged_with_and_without_a_passcode(self):
        code, _h, body = self._call("PATCH", "/api/sessions/7", self._host(), {"title": "a"})
        self.assertEqual(code, 200, body)
        self._arm()
        code, _h, body = self._call("PATCH", "/api/sessions/7", self._host(), {"title": "b"})
        self.assertEqual(code, 200, body)
        code, _h, body = self._call("PATCH", "/api/agents/1", self._host(), {"pinned": True})
        self.assertEqual(code, 200, body)
        self.assertEqual(self.meta.call_count, 2)


class GuestAuthStatusTest(GuestBoundaryBase):
    def test_guest_does_not_see_the_hosts_email(self):
        self._arm()
        code, _h, body = self._call("GET", "/api/auth/status", self._guest())
        self.assertEqual(code, 200, body)
        self.assertNotIn("host_email", body)
        self.assertNotIn(HOST_EMAIL, json.dumps(body))
        # The phone still has what it needs to name the lock.
        self.assertTrue(body.get("passcode_set"), body)
        self.assertTrue(body.get("s1_remote_open"), body)

    def test_tokenless_phone_does_not_see_the_hosts_email(self):
        self._arm()
        code, _h, body = self._call("GET", "/api/auth/status", self._guest(token=False))
        self.assertEqual(code, 200, body)
        self.assertNotIn("host_email", body)
        self.assertNotIn(HOST_EMAIL, json.dumps(body))

    def test_phone_before_any_passcode_gets_no_host_email_key(self):
        code, _h, body = self._call("GET", "/api/auth/status", self._guest(token=False))
        self.assertEqual(code, 200, body)
        self.assertNotIn("host_email", body)
        self.assertFalse(body.get("passcode_set"), body)
        self.assertFalse(body.get("s1_remote_open"), body)

    def test_local_host_still_gets_host_email(self):
        self._arm()
        code, _h, body = self._call("GET", "/api/auth/status", self._host())
        self.assertEqual(code, 200, body)
        self.assertEqual(body.get("host_email"), HOST_EMAIL)


class LocalHostUnchangedTest(GuestBoundaryBase):
    """The loopback host keeps every route the guests just lost (R-0005)."""

    def test_local_host_still_exports(self):
        self._arm()
        code, headers, raw = self._raw("GET", "/api/export?package=1", self._host())
        self.assertEqual(code, 200)
        self.assertEqual(raw, FAKE_ZIP)
        self.assertEqual(headers.get("Content-Type"), "application/zip")
        self.assertEqual(self.export_calls, [1])

    def test_local_host_still_exports_history(self):
        self._arm()
        with mock.patch.object(clipdrop.db, "build_day_summary_markdown", return_value="# history"):
            code, _h, body = self._call("GET", "/api/export", self._host())
        self.assertEqual(code, 200, body)
        self.assertEqual(body.get("markdown"), "# history")

    def test_local_host_reaches_all_of_them_with_no_passcode_at_all(self):
        """First-run host: no passcode, no token."""
        self.assertFalse(auth.status()["passcode_set"])
        code, _h, _raw = self._raw("GET", "/api/export?package=1", self._host())
        self.assertEqual(code, 200)
        code, _h, body = self._call("GET", "/api/input-notes", self._host())
        self.assertEqual(code, 200, body)
        code, _h, body = self._call("GET", "/api/netie/account", self._host())
        self.assertEqual(code, 200, body)
        code, _h, body = self._call("POST", "/api/license", self._host(), {"email": "me@example.com"})
        self.assertEqual(code, 200, body)

    def test_the_three_new_prefixes_are_on_the_list(self):
        for prefix in ("/api/export", "/api/input-notes", "/api/netie"):
            self.assertIn(prefix, clipdrop._HOST_ONLY_PREFIXES)
            self.assertTrue(clipdrop._is_host_only_path(prefix))
        self.assertTrue(clipdrop._is_host_only_path("/api/netie/account"))
        self.assertTrue(clipdrop._is_host_only_path("/api/input-notes/start"))
        # 20 at S1-02. Later integration prefixes (bundle, space, import, push, and the
        # rest) stay on the list, so the closed set is 29 (+ /api/crew, /api/suite) and still includes these three.
        self.assertEqual(len(clipdrop._HOST_ONLY_PREFIXES), 29)
        self.assertIn("/api/push/", clipdrop._HOST_ONLY_PREFIXES)
        self.assertIn("/api/bundle", clipdrop._HOST_ONLY_PREFIXES)
        # Reads the plan chip and the probe depend on stay off the list.
        for open_path in ("/api/license", "/api/auth/status", "/api/probe", "/api/health"):
            self.assertFalse(clipdrop._is_host_only_path(open_path), open_path)


if __name__ == "__main__":
    unittest.main()
