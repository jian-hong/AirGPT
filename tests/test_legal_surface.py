"""EPIC-D12 / LEGAL-01..03: the in-app legal surface.

LEGAL-01  GET /legal/terms|privacy|contact renders legal/<name>.md as escaped HTML, public.
LEGAL-02  GET /api/legal/status, POST /api/legal/accept (host-only), data/legal_consent.json.
LEGAL-03  Terms / Privacy / Contact links on index.html, admin.html, p2p-drop.html, viewer.html.

Everything runs in-process on an ephemeral port against a temp data dir and a temp legal
dir (clipdrop.LEGAL_DIR / clipdrop.DATA_DIR are patched). Nothing here touches the real data/
folder, the real legal/ folder, a tunnel, or :8765. A guest is what a phone really is: a
tunnel Host header, a forwarded client IP and a real join token (same harness as
test_guest_boundary.py / test_s1_passcode_posture.py).

What these tests do NOT cover, honestly: the dialog's focus trap, Escape handling and the
fail-closed retry state are JavaScript in index.html. The markup contract is pinned here;
the behaviour was verified in a browser (see the LEGAL-02 report), not by pytest.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")
if not os.environ.get("AIRGPT_DATA_DIR"):
    # clipdrop creates data/ and opens the SQLite file at import. Never the real one.
    _scratch = tempfile.mkdtemp(prefix="airgpt-legal-test-")
    os.environ["AIRGPT_DATA_DIR"] = _scratch
    atexit.register(shutil.rmtree, _scratch, True)

import access_policy  # noqa: E402
import auth  # noqa: E402
import clipdrop  # noqa: E402

TUNNEL_HOST = "abc.trycloudflare.com"
PHONE_IP = "203.0.113.9"
PASSCODE = "secret123"
HOST_EMAIL = "host-legal@example.com"
HOST_ONLY_BODY = {"error": "host only"}
THREE = ("terms", "privacy", "contact")

HOSTILE_MD = """# Hostile <script>alert(1)</script>

<script>alert(1)</script>

<img src=x onerror=1>

[x](javascript:alert(1)) [y](data:text/html,<script>alert(1)</script>) [z](https://ok.example/p?a=1&b=2)

Raw & ampersand, <b>not bold</b>, [q](https://x.example/"onmouseover="alert(1)) and [r]( javascript:alert(1)).

| h | <i>i</i> |
|---|---|
| <script>alert(2)</script> | [j](javascript:alert(3)) |

- <svg onload=alert(1)>
- **strong** and `code <u>`

> <iframe src=//evil.example></iframe>
"""

ALLOWED_TAGS = {
    "html", "head", "meta", "title", "style", "body", "main", "nav", "p", "a", "strong", "code",
    "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "table", "thead", "tbody", "tr", "th",
    "td", "blockquote", "hr", "div", "em",
}


class _Audit(HTMLParser):
    """What a browser would actually build from the response."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.els: list[dict] = []
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        d = {k.lower(): (v if v is not None else "") for k, v in attrs}
        d["_tag"] = tag
        self.els.append(d)

    handle_startendtag = handle_starttag

    def handle_data(self, data):
        self.text.append(data)

    @property
    def tags(self) -> set[str]:
        return {e["_tag"] for e in self.els}


def audit_html(test: unittest.TestCase, body: str) -> _Audit:
    """Fail unless the page is made only of the renderer's fixed tags and safe attributes."""
    a = _Audit()
    a.feed(body)
    a.close()
    test.assertEqual(a.tags - ALLOWED_TAGS, set(), "a tag the renderer must never emit")
    for e in a.els:
        tag = e["_tag"]
        for k, v in e.items():
            if k == "_tag":
                continue
            test.assertFalse(k.startswith("on"), f"event handler attribute {k} on <{tag}>")
            test.assertNotIn(k, ("src", "srcdoc", "style", "action", "formaction"), f"{k} on <{tag}>")
        if "href" in e:
            test.assertEqual(tag, "a")
            href = e["href"]
            external = href.lower().startswith(("http://", "https://"))
            test.assertTrue(external or href == "/" or href.startswith("/legal/"), f"unexpected href {href!r}")
            if external:
                test.assertEqual(e.get("target"), "_blank", href)
                test.assertEqual(set(e.get("rel", "").split()), {"noopener", "noreferrer"}, href)
    return a


def external_links(body: str) -> list[dict]:
    """Every <a> pointing off-site, with its attributes."""
    out = []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            d = {k.lower(): (v or "") for k, v in attrs}
            if tag == "a" and d.get("href", "").lower().startswith(("http://", "https://")):
                out.append(d)

    P().feed(body)
    return out


class LegalBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.data = root / "data"
        self.data.mkdir()
        self.legal = root / "legal"
        self.legal.mkdir()
        (root / "secret.md").write_text("OUTSIDE-SECRET-MARKER", encoding="utf-8")
        (root / "secret").write_text("OUTSIDE-SECRET-MARKER", encoding="utf-8")
        self.version = "7.7.7"
        self._write_legal_files()

        self._saved = {
            "ws": auth.WORKSPACE_FILE,
            "toks": auth.TOKENS_FILE,
            "tokens": dict(auth._tokens),
            "data_dir": clipdrop.DATA_DIR,
            "legal_dir": getattr(clipdrop, "LEGAL_DIR", None),  # None: code without LEGAL-01
            "files": clipdrop.db.FILES,
            "thumbs": clipdrop.db.THUMBS,
            "policy": access_policy.POLICY_FILE,
        }
        auth.WORKSPACE_FILE = self.data / "workspace.json"
        auth.TOKENS_FILE = self.data / "auth_tokens.json"
        auth._tokens.clear()
        clipdrop.DATA_DIR = self.data
        clipdrop.LEGAL_DIR = self.legal
        clipdrop.db.FILES = self.data / "files"
        clipdrop.db.THUMBS = self.data / "thumbs"
        access_policy.POLICY_FILE = self.data / "access_policy.json"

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
        if self._saved["legal_dir"] is None:
            del clipdrop.LEGAL_DIR
        else:
            clipdrop.LEGAL_DIR = self._saved["legal_dir"]
        clipdrop.db.FILES = self._saved["files"]
        clipdrop.db.THUMBS = self._saved["thumbs"]
        access_policy.POLICY_FILE = self._saved["policy"]
        clipdrop._establish.clear()
        clipdrop._establish_token.clear()
        self._tmp.cleanup()

    # ----- fixtures / helpers --------------------------------------------------------
    def _write_legal_files(self, version: str | None = None):
        v = version or self.version
        (self.legal / "VERSION").write_text(f"# Legal document version - a comment\n{v}\n", encoding="utf-8")
        (self.legal / "terms.md").write_text("# Terms of Use\n\nTERMS-BODY-MARKER\n", encoding="utf-8")
        (self.legal / "privacy.md").write_text("# Privacy notice\n\nPRIVACY-BODY-MARKER\n", encoding="utf-8")
        (self.legal / "contact.md").write_text("# Contact\n\nCONTACT-BODY-MARKER\n", encoding="utf-8")

    def _set_version(self, v: str):
        (self.legal / "VERSION").write_text(f"# comment\n{v}\n", encoding="utf-8")

    def _arm(self):
        auth.init_workspace(HOST_EMAIL, PASSCODE)
        self.guest_token = auth.join_workspace(PASSCODE)["token"]

    def _guest(self, extra=None, token=True):
        h = {"Host": TUNNEL_HOST, "CF-Connecting-IP": PHONE_IP, "Content-Type": "application/json"}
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
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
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

    def _page(self, name, headers=None):
        code, h, raw = self._raw("GET", f"/legal/{name}", headers if headers is not None else self._host())
        return code, h, raw.decode("utf-8")

    @property
    def consent_file(self) -> Path:
        return self.data / "legal_consent.json"

    def _accept(self, headers=None, body=None):
        return self._call("POST", "/api/legal/accept", headers or self._host(), {"age_ok": True} if body is None else body)


# ===================================================================================
# LEGAL-01
# ===================================================================================
class LegalPagesTest(LegalBase):
    def test_three_pages_render_from_their_markdown_file(self):
        for name, marker in (("terms", "TERMS-BODY-MARKER"), ("privacy", "PRIVACY-BODY-MARKER"),
                             ("contact", "CONTACT-BODY-MARKER")):
            code, headers, body = self._page(name)
            self.assertEqual(code, 200, name)
            self.assertIn(marker, body)
            self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            self.assertIn('<meta name="viewport"', body)
            self.assertIn("prefers-color-scheme", body)
            self.assertIn('<a href="/">', body, "a link back to the app")
            audit_html(self, body)

    def test_markdown_constructs_become_the_fixed_tags(self):
        (self.legal / "terms.md").write_text(
            "# H1\n\n## H2\n\nPara one\ncontinues **bold** here and [site](https://example.com/a?b=1&c=2).\n\n"
            "- item a\n- item b\n  wrapped\n\n1. first\n2. *second*\n\n"
            "| Col A | Col B |\n|---|---|\n| a1 | **b1** |\n| a2 | b2 |\n\n> quoted\n\n---\n",
            encoding="utf-8",
        )
        _c, _h, body = self._page("terms")
        for needle in ("<h1>H1</h1>", "<h2>H2</h2>", "<p>Para one continues <strong>bold</strong> here and ",
                       "<ul><li>item a</li><li>item b wrapped</li></ul>", "<ol><li>first</li><li><em>second</em></li></ol>",
                       "<th>Col A</th>", "<td><strong>b1</strong></td>", "<blockquote><p>quoted</p></blockquote>", "<hr>"):
            self.assertIn(needle, body)
        links = external_links(body)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["href"], "https://example.com/a?b=1&c=2")
        self.assertEqual(links[0]["target"], "_blank")
        self.assertEqual(set(links[0]["rel"].split()), {"noopener", "noreferrer"})
        self.assertIn("https://example.com/a?b=1&amp;c=2", body, "the & in the href is escaped")

    def test_hostile_source_leaves_nothing_executable(self):
        (self.legal / "privacy.md").write_text(HOSTILE_MD, encoding="utf-8")
        code, headers, body = self._page("privacy")
        self.assertEqual(code, 200)
        a = audit_html(self, body)  # tag allow-list, no on*/src/style attrs, href allow-list
        self.assertEqual({k for e in a.els for k in e} & {"onerror", "onload", "onmouseover", "onclick"}, set())
        low = body.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("<img", low)
        self.assertNotIn("<svg", low)
        self.assertNotIn("<iframe", low)
        self.assertNotIn("<u>", low)
        self.assertNotIn('href="javascript', low)
        self.assertNotIn('href="data:', low)
        # Shown as text, not dropped: the source characters are all still there, escaped.
        shown = "".join(a.text)
        self.assertIn("<script>alert(1)</script>", shown)
        self.assertIn("<img src=x onerror=1>", shown)
        self.assertIn("Raw & ampersand", shown)
        self.assertIn("&amp; ampersand", body, "a raw & is escaped, not passed through")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        # The only off-site links are the two http(s) ones; neither can carry a handler.
        hrefs = [d["href"] for d in external_links(body)]
        self.assertEqual(sorted(hrefs), sorted(['https://ok.example/p?a=1&b=2', 'https://x.example/"onmouseover="alert(1)']))
        for d in external_links(body):
            self.assertEqual(set(d), {"href", "target", "rel"}, "no attribute beyond href/target/rel")
        # Belt and braces: the browser is told not to run script or load anything at all.
        self.assertIn("default-src 'none'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

    def test_link_url_rules(self):
        cases = {
            "[a](javascript:alert(1))": None,
            "[a](JAVASCRIPT:alert(1))": None,
            "[a](data:text/html,x)": None,
            "[a](vbscript:x)": None,
            "[a](//evil.example/x)": None,
            "[a](/local/path)": None,
            "[a](mailto:x@y.example)": None,
            "[a](ftp://h.example/x)": None,
            "[a](http://ok.example/x)": "http://ok.example/x",
            "[a](HTTPS://Ok.Example/x_(y))": "HTTPS://Ok.Example/x_(y)",
        }
        for src, href in cases.items():
            out = clipdrop._md_inline(src)
            if href is None:
                self.assertNotIn("<a", out, src)
                self.assertNotIn("href", out, src)
            else:
                self.assertIn(f'<a href="{href}" target="_blank" rel="noopener noreferrer">a</a>', out, src)

    def test_nesting_and_pathological_input_do_not_blow_up(self):
        for src in (">" * 5000 + " deep", "**" * 20000, "[" * 5000, "- " * 3000, "|" * 4000 + "\n" + "|-" * 2000):
            out = clipdrop._md_render(src)  # must return, not raise RecursionError / hang
            self.assertIsInstance(out, str)

    def test_missing_file_is_a_readable_404_not_a_stack_trace(self):
        (self.legal / "contact.md").unlink()
        code, headers, body = self._page("contact")
        self.assertEqual(code, 404)
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIn("not available", body)
        self.assertIn(self.version, body)
        self.assertNotIn("Traceback", body)
        self.assertNotIn("contact.md", body, "no filesystem path in the page")
        audit_html(self, body)

    def test_a_directory_or_oversized_file_is_the_same_404(self):
        (self.legal / "terms.md").unlink()
        (self.legal / "terms.md").mkdir()
        self.assertEqual(self._page("terms")[0], 404)
        (self.legal / "terms.md").rmdir()
        (self.legal / "terms.md").write_bytes(b"x" * (clipdrop._LEGAL_MAX_BYTES + 1))
        self.assertEqual(self._page("terms")[0], 404)

    def test_current_version_is_shown_and_follows_the_file(self):
        for name in THREE:
            _c, _h, body = self._page(name)
            self.assertIn("<strong>7.7.7</strong>", body)
            self.assertNotIn("a comment", body, "the '#' comment line is not the version")
        self._set_version("8.0.1")
        _c, _h, body = self._page("terms")
        self.assertIn("<strong>8.0.1</strong>", body)
        self.assertNotIn("7.7.7", body, "nothing cached: the page follows legal/VERSION")

    def test_version_is_escaped_too(self):
        self._set_version("<b>1</b>&")
        _c, _h, body = self._page("terms")
        self.assertIn("&lt;b&gt;1&lt;/b&gt;&amp;", body)
        audit_html(self, body)

    def test_tokenless_visitor_can_read_all_three_when_a_passcode_is_set(self):
        self._arm()
        for name in THREE:
            code, _h, body = self._page(name, self._guest(token=False))
            self.assertEqual(code, 200, name)
            self.assertIn(name.upper() + "-BODY-MARKER", body)
        # ...and that is all the passcode left open: the app API still wants a token.
        code, _h, body = self._call("GET", "/api/legal/status", self._guest(token=False))
        self.assertEqual(code, 401, body)

    def test_head_works_and_post_is_not_public(self):
        self._arm()
        code, headers, raw = self._raw("HEAD", "/legal/terms", self._guest(token=False))
        self.assertEqual((code, raw), (200, b""))
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        code, _h, body = self._call("POST", "/legal/terms", self._guest(token=False), {})
        self.assertEqual(code, 401, body)

    def test_s1_still_holds_for_a_remote_peer_with_no_passcode(self):
        self.assertFalse(auth.status()["passcode_set"])
        for name in THREE:
            code, _h, body = self._call("GET", f"/legal/{name}", self._guest(token=False))
            self.assertEqual(code, 403, body)
            self.assertEqual(body.get("code"), "s1_passcode_required", body)
            self.assertTrue(body.get("s1"), body)
        # The host itself still reads them with no passcode and no token.
        self.assertEqual(self._page("terms")[0], 200)

    def test_only_the_three_names_are_routable_and_nothing_outside_the_dir_is_read(self):
        seen: list[str] = []
        real = clipdrop._legal_read

        def spy(filename, limit):
            seen.append(filename)
            return real(filename, limit)

        paths = (
            "/legal/..%2fsecret", "/legal/..%2f..%2fsecret", "/legal/..%2fsecret.md",
            "/legal/%2e%2e/secret", "/legal/../secret", "/legal/terms/../../secret",
            "/legal/terms/../../x", "/legal/..%2f..", "/legal/..%5c..%5csecret", "/legal/....//secret",
            "/legal/", "/legal/terms/", "/legal/Terms", "/legal/TERMS", "/legal/terms.md",
            "/legal/VERSION", "/legal/%74erms", "/legal/terms%00", "/legal/terms%2f", "/legal/foo",
            "/legal/terms/extra", "/legal/%20terms", "/legal/terms%20",
        )
        with mock.patch.object(clipdrop, "_legal_read", side_effect=spy):
            for p in paths:
                code, _h, raw = self._raw("GET", p, self._host())
                self.assertIn(code, (200, 400, 404), p)
                self.assertNotIn(b"OUTSIDE-SECRET-MARKER", raw, p)
        # A traversal that survives URL parsing is still not one of the three names.
        for p in ("/legal/..%2fsecret", "/legal/terms/../../x", "/legal/..%2f..", "/legal/VERSION",
                  "/legal/terms/", "/legal/Terms", "/legal/%74erms", "/legal/terms.md"):
            code, _h, raw = self._raw("GET", p, self._host())
            self.assertEqual(code, 404, p)
            self.assertIn(b"There is no such page", raw, p)
        # Every file the handler ever asked for is one of the four fixed names.
        self.assertLessEqual(set(seen), {"VERSION", "terms.md", "privacy.md", "contact.md"})

    def test_legal_dir_env_override(self):
        other = Path(self._tmp.name) / "elsewhere"
        self.assertEqual(clipdrop._resolve_legal_dir({"AIRGPT_LEGAL_DIR": str(other)}), other)
        self.assertEqual(clipdrop._resolve_legal_dir({"AIRGPT_LEGAL_DIR": "  "}), clipdrop.ROOT / "legal")
        self.assertEqual(clipdrop._resolve_legal_dir({}), clipdrop.ROOT / "legal")

    def test_shipped_documents_render_safely(self):
        """The real legal/*.md (whatever they say today) go through the same renderer."""
        clipdrop.LEGAL_DIR = ROOT / "legal"
        shipped = [n for n in THREE if (ROOT / "legal" / f"{n}.md").is_file()]
        self.assertIn("terms", shipped)
        self.assertIn("privacy", shipped)
        ver = clipdrop._legal_version()
        for name in shipped:
            code, _h, body = self._page(name)
            self.assertEqual(code, 200, name)
            self.assertIn(f"<strong>{ver}</strong>", body)
            audit_html(self, body)


# ===================================================================================
# LEGAL-02
# ===================================================================================
class LegalStatusAndAcceptTest(LegalBase):
    def test_status_shape_has_exactly_the_five_keys_and_no_personal_data(self):
        self._arm()
        code, _h, body = self._call("GET", "/api/legal/status", self._host())
        self.assertEqual(code, 200, body)
        self.assertEqual(set(body), {"version", "accepted", "accepted_version", "accepted_at", "is_host"})
        self.assertEqual(body["version"], self.version)
        self.assertIs(body["accepted"], False)
        self.assertIsNone(body["accepted_version"])
        self.assertIsNone(body["accepted_at"])
        self.assertIs(body["is_host"], True)
        blob = json.dumps(body)
        for personal in (HOST_EMAIL, PASSCODE, self.guest_token, "email", "token", "ip", "name", "dob", "birth"):
            self.assertNotIn(personal, blob)

    def test_a_guest_sees_is_host_false_and_no_extra_keys(self):
        self._arm()
        code, _h, body = self._call("GET", "/api/legal/status", self._guest())
        self.assertEqual(code, 200, body)
        self.assertEqual(set(body), {"version", "accepted", "accepted_version", "accepted_at", "is_host"})
        self.assertIs(body["is_host"], False)
        # A forged forwarded IP does not turn a tunnel peer into the host.
        code, _h, body = self._call("GET", "/api/legal/status", self._guest({"X-Forwarded-For": "127.0.0.1"}))
        self.assertIs(body["is_host"], False)

    def test_remote_peer_without_a_passcode_gets_the_s1_refusal_not_a_status(self):
        code, _h, body = self._call("GET", "/api/legal/status", self._guest(token=False))
        self.assertEqual(code, 403, body)
        self.assertEqual(body.get("code"), "s1_passcode_required", body)

    def test_accept_requires_age_ok_true(self):
        for bad in ({}, {"age_ok": False}, {"age_ok": "true"}, {"age_ok": 1}, {"age_ok": None},
                    {"age_ok": "yes"}, {"accept": True}, [], ["age_ok"], "age_ok", 7):
            code, _h, body = self._accept(body=bad)
            self.assertEqual(code, 400, f"{bad!r}: {body}")
            self.assertIs(body.get("ok"), False)
        for raw in (b"{not json", b"\xff\xfe", b"null"):
            code, _h, body = self._call("POST", "/api/legal/accept", self._host(), raw)
            self.assertEqual(code, 400, raw)
        self.assertFalse(self.consent_file.exists(), "a refused accept wrote a record")
        self.assertEqual(self._call("GET", "/api/legal/status", self._host())[2]["accepted"], False)

    def test_accept_writes_only_the_three_keys(self):
        code, _h, body = self._accept()
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        rec = json.loads(self.consent_file.read_text(encoding="utf-8"))
        self.assertEqual(set(rec), {"version", "accepted_at", "age_attested"})
        self.assertEqual(rec["version"], self.version)
        self.assertIs(rec["age_attested"], True)
        from datetime import datetime
        datetime.fromisoformat(rec["accepted_at"])  # a real timestamp
        # Extra keys the client sends (a name, a date of birth) are never stored.
        self.consent_file.unlink()
        code, _h, _b = self._accept(body={"age_ok": True, "dob": "2000-01-01", "name": "A", "email": "a@b.c"})
        self.assertEqual(code, 200)
        self.assertEqual(set(json.loads(self.consent_file.read_text(encoding="utf-8"))),
                         {"version", "accepted_at", "age_attested"})
        # And status now says accepted, with what was stored.
        _c, _h, st = self._call("GET", "/api/legal/status", self._host())
        self.assertIs(st["accepted"], True)
        self.assertEqual(st["accepted_version"], self.version)
        self.assertEqual(st["accepted_at"], json.loads(self.consent_file.read_text(encoding="utf-8"))["accepted_at"])

    def test_accept_is_host_only_a_guest_gets_403_and_nothing_is_written(self):
        self._arm()
        with mock.patch.object(clipdrop, "_legal_consent_write", wraps=clipdrop._legal_consent_write) as w:
            for method in ("POST", "PATCH", "DELETE"):
                code, _h, body = self._call(method, "/api/legal/accept", self._guest(), {"age_ok": True})
                self.assertEqual(code, 403, method)
                self.assertEqual(body, HOST_ONLY_BODY, method)
            # forged "I am local" headers do not help a tunnel peer
            for extra in ({"X-Forwarded-For": "127.0.0.1"}, {"CF-Connecting-IP": "127.0.0.1"}):
                code, _h, body = self._call("POST", "/api/legal/accept", self._guest(extra), {"age_ok": True})
                self.assertEqual((code, body), (403, HOST_ONLY_BODY), extra)
            w.assert_not_called()
        self.assertFalse(self.consent_file.exists(), "a guest recorded the host's acceptance")
        _c, _h, st = self._call("GET", "/api/legal/status", self._host())
        self.assertIs(st["accepted"], False)

    def test_accept_without_a_token_is_not_a_back_door(self):
        self._arm()
        code, _h, body = self._call("POST", "/api/legal/accept", self._guest(token=False), {"age_ok": True})
        self.assertEqual(code, 401, body)
        self.assertFalse(self.consent_file.exists())

    def test_accept_by_a_remote_peer_with_no_passcode_is_s1_refused(self):
        code, _h, body = self._call("POST", "/api/legal/accept", self._guest(token=False), {"age_ok": True})
        self.assertEqual(code, 403, body)
        self.assertEqual(body.get("code"), "s1_passcode_required", body)
        self.assertFalse(self.consent_file.exists())

    def test_the_gate_entry_is_pinned_and_the_prefix_list_is_unchanged(self):
        self.assertIn("/api/legal/accept", clipdrop._HOST_ONLY_WRITE_PATHS)
        for m in ("POST", "PUT", "PATCH", "DELETE", "post"):
            self.assertTrue(clipdrop._is_host_only_write(m, "/api/legal/accept"), m)
        for m in ("GET", "HEAD", "OPTIONS"):
            self.assertFalse(clipdrop._is_host_only_write(m, "/api/legal/accept"), m)
        # Method-aware and exact: the status read is open, near-miss paths are not swept in.
        self.assertFalse(clipdrop._is_host_only_write("POST", "/api/legal/status"))
        self.assertFalse(clipdrop._is_host_only_write("POST", "/api/legal/accept/x"))
        self.assertFalse(clipdrop._is_host_only_path("/api/legal/status"))
        self.assertFalse(clipdrop._is_host_only_path("/api/legal/accept"))
        # D12 did not drop a prefix. The closed set is 29 after the integration's
        # later routes (bundle, space, import, push, crew, suite) joined S1-02's three.
        self.assertEqual(len(clipdrop._HOST_ONLY_PREFIXES), 29)
        self.assertIn("/api/push/", clipdrop._HOST_ONLY_PREFIXES)
        for prefix in ("/api/export", "/api/input-notes", "/api/netie", "/api/bundle"):
            self.assertIn(prefix, clipdrop._HOST_ONLY_PREFIXES)

    def test_a_version_bump_prompts_again(self):
        self.assertEqual(self._accept()[0], 200)
        self.assertIs(self._call("GET", "/api/legal/status", self._host())[2]["accepted"], True)
        self._set_version("7.7.8")
        _c, _h, st = self._call("GET", "/api/legal/status", self._host())
        self.assertIs(st["accepted"], False)
        self.assertEqual(st["version"], "7.7.8")
        self.assertEqual(st["accepted_version"], "7.7.7", "what was accepted is still reported")
        self.assertEqual(self._accept()[0], 200)
        _c, _h, st = self._call("GET", "/api/legal/status", self._host())
        self.assertIs(st["accepted"], True)
        self.assertEqual(st["accepted_version"], "7.7.8")

    def test_accepted_needs_an_exact_version_match(self):
        for stored in ("7.7", "7.7.7.0", "7.7.7 ", "v7.7.7", ""):
            self.consent_file.write_text(json.dumps(
                {"version": stored, "accepted_at": "2026-10-06T00:00:00+00:00", "age_attested": True}), encoding="utf-8")
            self.assertIs(self._call("GET", "/api/legal/status", self._host())[2]["accepted"], False, repr(stored))

    def test_a_hand_edited_record_is_not_trusted(self):
        good = {"version": self.version, "accepted_at": "2026-10-06T00:00:00+00:00", "age_attested": True}
        self.consent_file.write_text(json.dumps(good), encoding="utf-8")
        self.assertIs(self._call("GET", "/api/legal/status", self._host())[2]["accepted"], True)
        for bad in (dict(good, age_attested=False), {k: v for k, v in good.items() if k != "age_attested"},
                    dict(good, age_attested="true"), dict(good, version=7), dict(good, accepted_at=None), [good], "x", 3):
            self.consent_file.write_text(json.dumps(bad), encoding="utf-8")
            code, _h, st = self._call("GET", "/api/legal/status", self._host())
            self.assertEqual(code, 200, bad)
            self.assertIs(st["accepted"], False, bad)

    def test_missing_version_file_still_lets_consent_be_recorded(self):
        (self.legal / "VERSION").unlink()
        _c, _h, st = self._call("GET", "/api/legal/status", self._host())
        self.assertEqual(st["version"], clipdrop._LEGAL_NO_VERSION)
        self.assertEqual(self._accept()[0], 200)
        self.assertIs(self._call("GET", "/api/legal/status", self._host())[2]["accepted"], True)

    def test_a_corrupt_existing_file_is_not_accepted_and_is_replaced_by_accept(self):
        for junk in (b'{"version": "7.7.7", "accep', b"\x00\x01\x02", b"", b"[[[[" * 5000):
            self.consent_file.write_bytes(junk)
            code, _h, st = self._call("GET", "/api/legal/status", self._host())
            self.assertEqual(code, 200, junk[:10])
            self.assertIs(st["accepted"], False)
            code, _h, body = self._accept()
            self.assertEqual(code, 200, body)
            rec = json.loads(self.consent_file.read_text(encoding="utf-8"))
            self.assertEqual(set(rec), {"version", "accepted_at", "age_attested"})
            self.consent_file.unlink()

    def test_the_write_is_atomic_a_failure_leaves_the_old_record_and_no_temp_file(self):
        self.assertEqual(self._accept()[0], 200)
        before = self.consent_file.read_bytes()
        self._set_version("7.7.9")
        with mock.patch.object(clipdrop.os, "replace", side_effect=OSError("disk full")):
            code, _h, body = self._accept()
        self.assertEqual(code, 500, body)
        self.assertIs(body["ok"], False)
        self.assertNotIn("disk full", json.dumps(body), "no internal detail in the response")
        self.assertEqual(self.consent_file.read_bytes(), before, "the previous record survived a failed write")
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.startswith(".legal_consent")], [])
        # A failure while writing the temp file (before the swap) is the same story.
        with mock.patch.object(clipdrop.json, "dump", side_effect=OSError("write failed")):
            code, _h, _b = self._accept()
        self.assertEqual(code, 500)
        self.assertEqual(self.consent_file.read_bytes(), before)
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.startswith(".legal_consent")], [])

    def test_the_write_goes_through_a_temp_file_in_the_same_folder_then_a_swap(self):
        calls = []
        real = clipdrop.os.replace

        def spy(src, dst):
            calls.append((Path(src), Path(dst), Path(src).read_text(encoding="utf-8")))
            return real(src, dst)

        with mock.patch.object(clipdrop.os, "replace", side_effect=spy):
            self.assertEqual(self._accept()[0], 200)
        self.assertEqual(len(calls), 1)
        src, dst, content = calls[0]
        self.assertEqual(src.parent, dst.parent)
        self.assertEqual(dst, self.consent_file)
        self.assertNotEqual(src, dst)
        self.assertEqual(set(json.loads(content)), {"version", "accepted_at", "age_attested"}, "complete before the swap")

    def test_a_guest_cannot_download_the_consent_record(self):
        self._arm()
        self.assertEqual(self._accept()[0], 200)
        code, _h, raw = self._raw("GET", "/data/legal_consent.json", self._guest())
        self.assertEqual(code, 403, raw[:80])
        self.assertNotIn(b"age_attested", raw)

    def test_host_with_a_passcode_set_still_accepts_without_a_token(self):
        self._arm()
        code, _h, body = self._accept()
        self.assertEqual(code, 200, body)


# ===================================================================================
# LEGAL-02 / LEGAL-03: markup contracts (behaviour was verified in a browser)
# ===================================================================================
def _src(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


class _Els(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.els: list[dict] = []
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        d = {k.lower(): (v if v is not None else "") for k, v in attrs}
        d["_tag"] = tag
        self.els.append(d)

    def handle_data(self, data):
        self.text.append(data)


def els(fragment: str) -> _Els:
    p = _Els()
    p.feed(fragment)
    return p


class DialogMarkupTest(unittest.TestCase):
    def setUp(self):
        src = _src("index.html")
        m = re.search(r'<div class="legal-gate" id="legalGate".*?<!-- /legalGate -->', src, re.S)
        self.assertIsNotNone(m, "the first-run dialog is in index.html")
        self.frag = m.group(0)
        self.src = src
        self.p = els(self.frag)
        self.by_id = {e["id"]: e for e in self.p.els if "id" in e}

    def test_it_is_a_modal_dialog_named_by_its_heading(self):
        box = self.by_id["legalGateBox"]
        self.assertEqual(box.get("role"), "dialog")
        self.assertEqual(box.get("aria-modal"), "true")
        self.assertIn(box.get("aria-labelledby"), self.by_id)
        self.assertEqual(self.by_id[box["aria-labelledby"]]["_tag"], "h2")
        self.assertIn("hidden", self.by_id["legalGate"], "hidden until the script decides")

    def test_two_labelled_checkboxes_and_a_disabled_accept(self):
        boxes = [e for e in self.p.els if e["_tag"] == "input" and e.get("type") == "checkbox"]
        self.assertEqual(len(boxes), 2)
        self.assertNotIn("checked", boxes[0])
        self.assertNotIn("checked", boxes[1])
        text = "".join(self.p.text)
        self.assertIn("I am 18 or older", text)
        self.assertIn("I accept the Terms and Privacy notice", text)
        self.assertIn("disabled", self.by_id["legalAcceptBtn"])
        self.assertEqual(self.by_id["legalAcceptBtn"]["_tag"], "button")

    def test_links_open_a_new_tab_with_noopener(self):
        links = {e["href"]: e for e in self.p.els if e["_tag"] == "a"}
        self.assertEqual(set(links), {"/legal/terms", "/legal/privacy"})
        for e in links.values():
            self.assertEqual(e.get("target"), "_blank")
            self.assertIn("noopener", e.get("rel", "").split())

    def test_there_is_no_close_control(self):
        buttons = [e for e in self.p.els if e["_tag"] == "button"]
        self.assertEqual(sorted(b["id"] for b in buttons), ["legalAcceptBtn", "legalRetryBtn"])
        low = self.frag.lower()
        for word in ("close", "dismiss", "cancel", "&times;", "×"):
            self.assertNotIn(word, low)

    def test_the_retry_state_exists_and_says_what_failed(self):
        self.assertIn("hidden", self.by_id["legalGateRetry"])
        self.assertIn("Could not check your agreement status.", self.frag)
        self.assertEqual(self.by_id["legalRetryBtn"]["_tag"], "button")

    def test_the_gate_runs_before_the_ui_is_initialised_and_only_for_the_host(self):
        boot = self.src[self.src.index("async function bootApp(force)"):]
        boot = boot[:boot.index("initMermaid()")]
        self.assertIn("await ensureLegalGate()", boot)
        gate = self.src[self.src.index("const _legalHostOrigin"):self.src.index("async function bootApp(force)")]
        self.assertIn("'Escape'", gate)
        self.assertIn("st.is_host&&!st.accepted", gate)
        self.assertIn("/api/legal/status", gate)
        self.assertIn("/api/legal/accept", gate)
        self.assertIn("Could not check", self.frag)
        # Only a loopback origin fails closed; a phone never gets stuck on a failed check.
        self.assertIn("127\\.0\\.0\\.1|localhost|\\[::1\\]", gate)
        self.assertIn("if(!_legalHostOrigin()){_legalGateClose();return}", gate)
        # The honest limit is written next to the code.
        self.assertIn("does not stop a local HTTP client", self.src)

    # ----- D4: something visible while the status call is in flight ----------------------
    def test_a_checking_state_exists_inside_the_dialog_and_is_not_interactive(self):
        pane = self.by_id["legalGateChecking"]
        self.assertEqual(pane.get("role"), "status")
        self.assertIn("hidden", pane)
        frag = self.frag[self.frag.index('id="legalGateChecking"'):self.frag.index('id="legalGateForm"')]
        self.assertIn("Checking your agreement status...", frag)
        self.assertEqual(
            [e for e in els(frag).els if e["_tag"] in ("button", "a", "input", "select", "textarea")], [],
            "nothing to click or tab to while checking")

    def test_the_checking_state_is_shown_before_the_status_call_not_after_it_fails(self):
        gate = self.src[self.src.index("async function _legalGateRun()"):self.src.index("function _legalPane(")]
        self.assertLess(gate.index("_legalGateShowChecking()"), gate.index("await _legalStatus()"))
        self.assertIn("if(_legalHostOrigin())_legalGateShowChecking()", gate)  # host UI only
        # fail-closed rules are as they were: a failed call on the host origin ends in Retry
        self.assertIn("await _legalGateRetry()", gate)
        self.assertIn("if(!_legalHostOrigin()){_legalGateClose();return}", gate)

    # ----- D5: no app shortcut fires behind the dialog ------------------------------------
    def test_a_window_capture_keydown_listener_swallows_shortcuts_while_the_gate_is_open(self):
        gate = self.src[self.src.index("function _legalGateOpen()"):self.src.index("function _legalGateAsk(")]
        self.assertIn("window.addEventListener('keydown',_legalKeyTrap,true)", gate)
        self.assertIn("window.removeEventListener('keydown',_legalKeyTrap,true)", gate)
        trap = gate[gate.index("_legalKeyTrap=e=>{"):gate.index("window.addEventListener")]
        self.assertLess(trap.index("e.stopPropagation()"), trap.index("'Escape'"), "every key, not just Tab")
        self.assertIn("if(e.key==='Escape'){e.preventDefault();return}", trap)
        # Tab is only redirected at the ends of the dialog; Space / Enter are never cancelled.
        self.assertNotIn("'Enter'", trap)
        self.assertNotIn("' '", trap)
        self.assertNotIn("stopImmediatePropagation", gate)
        # The shortcut that was observed leaking is the app's own document-level one.
        self.assertIn("e.key.toLowerCase()==='u'", self.src)

    # ----- D6: focus lands somewhere sensible after Accept --------------------------------
    def test_focus_moves_to_the_composer_or_main_after_accept(self):
        run = self.src[self.src.index("async function _legalGateRun()"):self.src.index("function _legalPane(")]
        self.assertIn("await _legalGateAsk(st.version);_legalGateClose();_legalFocusApp()", run)
        focus = self.src[self.src.index("function _legalFocusApp()"):self.src.index("function _legalFocusables()")]
        self.assertIn("$('input')", focus)
        self.assertIn("$('main')", focus)
        self.assertIn("tabindex", focus)


class LegalLinksTest(unittest.TestCase):
    NAMES = ("/legal/terms", "/legal/privacy", "/legal/contact")

    def _anchors(self, fragment: str) -> dict[str, dict]:
        return {e["href"]: e for e in els(fragment).els if e["_tag"] == "a" and e.get("href", "").startswith("/legal/")}

    def _check_links(self, fragment: str, where: str):
        links = self._anchors(fragment)
        self.assertEqual(set(links), set(self.NAMES), where)
        for href, e in links.items():
            self.assertEqual(e.get("target"), "_blank", f"{where} {href}")
            self.assertIn("noopener", e.get("rel", "").split(), f"{where} {href}")
            self.assertTrue(e.get("aria-label", "").strip(), f"{where} {href}: an accessible name")
            self.assertIn(href.rsplit("/", 1)[1].capitalize(), e["aria-label"])

    def test_each_standalone_page_has_the_three_links_in_a_labelled_nav(self):
        for page in ("admin.html", "p2p-drop.html", "viewer.html"):
            src = _src(page)
            m = re.search(r'<nav[^>]*aria-label="Legal"[^>]*>.*?</nav>', src, re.S)
            self.assertIsNotNone(m, page)
            self._check_links(m.group(0), page)
            self.assertIn("a:focus-visible", src, f"{page}: a visible focus ring")

    def test_index_html_has_a_sidebar_footer_and_the_settings_privacy_links(self):
        src = _src("index.html")
        side = re.search(r'<nav class="side-legal legal-links"[^>]*aria-label="Legal"[^>]*>.*?</nav>', src, re.S)
        self.assertIsNotNone(side)
        self._check_links(side.group(0), "sidebar")
        # Inside the sidebar's always-visible nav block, ahead of the scrolling list: the phone
        # drawer currently runs past the bottom of the viewport, so a bottom footer is unreachable.
        aside = src[src.index('<aside class="side" id="side">'):src.index("</aside>", src.index('<aside class="side" id="side">'))]
        self.assertIn('id="sideLegal"', aside)
        self.assertLess(aside.index('id="sideLegal"'), aside.index('id="sideScrollChats"'))
        priv = src[src.index("<h4>Privacy</h4>"):]
        priv = priv[:priv.index("</div>")]
        self._check_links(priv, "settings privacy")
        css = _src("ui/legal.css")
        self.assertIn(".legal-links a:focus-visible", css)

    def test_the_phone_layout_block_was_not_touched(self):
        """SHELL-04 owns the 760px rules: the legal CSS lives outside them."""
        css = _src("ui/legal.css")
        self.assertIn("/* LEGAL-02 / LEGAL-03", css)
        self.assertNotIn("@media", css)
        self.assertNotIn("grid-template-columns", css)



class ServedPagesTest(LegalBase):
    """The pages as the server actually sends them, not the files on disk."""

    def test_index_admin_and_p2p_are_served_with_the_three_links(self):
        for route in ("/", "/admin", "/p2p"):
            code, _h, raw = self._raw("GET", route, self._host())
            self.assertEqual(code, 200, route)
            page = raw.decode("utf-8")
            hrefs = {e["href"] for e in els(page).els if e["_tag"] == "a" and e.get("href", "").startswith("/legal/")}
            self.assertEqual(hrefs, set(LegalLinksTest.NAMES), route)

    def test_the_served_links_resolve_to_pages(self):
        for href in LegalLinksTest.NAMES:
            self.assertEqual(self._raw("GET", href, self._host())[0], 200, href)


# ===================================================================================
# Hardening round (verifier defects D1, D2, D2b, D3)
# ===================================================================================
_FILE_CAP = 256 * 1024 - 1  # the largest file _legal_read will accept


def _repeat(unit: str) -> str:
    return (unit * (_FILE_CAP // len(unit) + 1))[:_FILE_CAP]


# Shapes that made (or could make) a backtracking pattern rescan the rest of a line from
# every starting position. Each one is a whole 256 KB file.
PATHOLOGICAL = {
    "open-bracket": _repeat("["),
    "link-open": _repeat("[a]("),
    "star": _repeat("*"),
    "backtick": _repeat("`"),
    "pipe": _repeat("|"),
    "bold-open": _repeat("**a "),
    "em-open": _repeat("*a "),
    "code-open": _repeat("`a "),
    "link-unclosed": _repeat("[a](x "),
    "link-parens": _repeat("[a]((x)"),
    "heading-spaces": "# a" + " " * (_FILE_CAP - 5) + "x",
    "heading-hashes": "# a " + "# " * (_FILE_CAP // 2 - 4) + "x",
    "rule-then-x": "-" * (_FILE_CAP - 1) + "x",
    "quote": _repeat(">"),
    "bullets": _repeat("- "),
    "lines-of-brackets": ("[" * 50 + "\n") * (_FILE_CAP // 51),
    "lines-of-links": ("[a](" * 12 + "\n") * (_FILE_CAP // 49),
    "one-long-url": "[a](http://" + "x" * (_FILE_CAP - 20) + ")",
    "table-of-pipes": ("|" * (_FILE_CAP // 2)) + "\n" + "|-" * (_FILE_CAP // 4),
}

_TIMING_CHILD = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
import clipdrop
shapes = json.load(open(sys.argv[2], encoding="utf-8"))
for name, src in shapes.items():
    t = time.perf_counter()
    clipdrop._md_render(src)
    print(json.dumps([name, time.perf_counter() - t]), flush=True)
"""


class RendererSpeedTest(unittest.TestCase):
    """D1: `clipdrop._md_render('[' * 40000)` took ~50 s and held the GIL the whole time.

    Run in a child process on purpose: a regression here does not return, and a runaway
    regex cannot be interrupted from a thread of the same interpreter.
    """

    BUDGET = 2.0       # generous: today every shape is well under 0.2 s
    CHILD_LIMIT = 90   # seconds for the whole child, imports included

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.tmp = tempfile.mkdtemp(prefix="airgpt-legal-speed-")
        shapes = Path(cls.tmp) / "shapes.json"
        shapes.write_text(json.dumps(PATHOLOGICAL), encoding="utf-8")
        child = Path(cls.tmp) / "child.py"
        child.write_text(_TIMING_CHILD, encoding="utf-8")
        env = dict(os.environ, AIRGPT_DATA_DIR=str(Path(cls.tmp) / "data"), AIRGPT_NO_BROWSER="1")
        cls.timings: dict[str, float] = {}
        cls.error = ""
        try:
            r = subprocess.run([sys.executable, str(child), str(ROOT), str(shapes)], env=env,
                               capture_output=True, text=True, timeout=cls.CHILD_LIMIT)
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            for line in out.splitlines():
                if line.startswith("["):
                    name, secs = json.loads(line)
                    cls.timings[name] = secs
            hung = [n for n in PATHOLOGICAL if n not in cls.timings]
            cls.error = f"renderer still running after {cls.CHILD_LIMIT}s; first hung shape: {hung[:1]}"
            return
        for line in r.stdout.splitlines():
            if line.startswith("["):
                name, secs = json.loads(line)
                cls.timings[name] = secs
        if r.returncode != 0:
            cls.error = f"child failed: {r.stderr[-400:]}"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_every_pathological_256kb_file_renders_in_under_two_seconds(self):
        self.assertEqual(self.error, "", self.error)
        self.assertEqual(set(self.timings), set(PATHOLOGICAL))
        slow = {n: round(t, 2) for n, t in self.timings.items() if t >= self.BUDGET}
        self.assertEqual(slow, {}, "shapes over the time budget")

    def test_the_requested_shapes_are_all_in_the_set_at_full_size(self):
        for shape in ("open-bracket", "link-open", "star", "backtick", "pipe"):
            self.assertIn(shape, PATHOLOGICAL)
            self.assertLessEqual(len(PATHOLOGICAL[shape]), _FILE_CAP)
            self.assertGreater(len(PATHOLOGICAL[shape]), 200_000)

    def test_headings_still_drop_a_closing_run_of_hashes_only_when_it_is_one(self):
        self.assertEqual(clipdrop._md_render("## Title ##"), "<h2>Title</h2>")
        self.assertEqual(clipdrop._md_render("# C#"), "<h1>C#</h1>")
        self.assertEqual(clipdrop._md_render("### Plain   "), "<h3>Plain</h3>")
        self.assertEqual(clipdrop._md_render("# Issue #12 #"), "<h1>Issue #12</h1>")

    def test_links_with_a_bracket_in_the_label_follow_commonmark_and_stay_safe(self):
        out = clipdrop._md_inline("[a [b](https://c.example) d")
        self.assertIn('<a href="https://c.example"', out)
        self.assertIn("[a ", out)
        self.assertNotIn('<a href="javascript', clipdrop._md_inline("[[x](javascript:alert(1))"))


class RendererInputCleaningTest(LegalBase):
    """D2b: NUL and bidi / zero-width controls never reach the page; empty is said, not blank."""

    CONTROLS = (
        [chr(0)] + [chr(c) for c in range(0x200B, 0x2010)] + [chr(c) for c in range(0x202A, 0x202F)]
        + [chr(c) for c in range(0x2066, 0x206A)] + [chr(0xFEFF)]
    )

    def test_controls_are_stripped_from_the_rendered_page(self):
        mid = "".join(self.CONTROLS)
        (self.legal / "terms.md").write_bytes(
            f"# Ti{mid}tle\n\nbefore{mid}after [lin{mid}k](https://ok.example/p) end{chr(0x202E)}evil\n".encode("utf-8"))
        code, _h, body = self._page("terms")
        self.assertEqual(code, 200)
        for ch in self.CONTROLS + [chr(0x202E)]:
            self.assertNotIn(ch, body, f"U+{ord(ch):04X} survived")
        self.assertIn("<h1>Title</h1>", body)
        self.assertIn("beforeafter", body)
        self.assertIn(">link</a>", body)
        self.assertIn("endevil", body)

    def test_controls_are_stripped_from_the_version_too(self):
        (self.legal / "VERSION").write_bytes(f"# c\n1.{chr(0x202E)}2{chr(0)}.3\n".encode("utf-8"))
        self.assertEqual(clipdrop._legal_version(), "1.2.3")
        _c, _h, body = self._page("terms")
        self.assertNotIn(chr(0x202E), body)

    def test_ordinary_unicode_is_left_alone(self):
        text = "Privasi — “quotes” éè 中文 \U0001F600"
        (self.legal / "terms.md").write_text(text + "\n", encoding="utf-8")
        _c, _h, body = self._page("terms")
        self.assertIn(text, body)

    def test_an_empty_file_says_so_instead_of_a_blank_page(self):
        for content in (b"", b"\n\n  \t\n", f"{chr(0)}{chr(0x200B)}\n".encode("utf-8"), b"\xef\xbb\xbf"):
            (self.legal / "privacy.md").write_bytes(content)
            code, _h, body = self._page("privacy")
            self.assertEqual(code, 200, content)
            self.assertIn("<p>This page is empty.</p>", body, content)
            self.assertIn(self.version, body)
            audit_html(self, body)


class LegalReadContainmentTest(LegalBase):
    """D2: a planted legal/terms.md -> data/auth_tokens.json must not be served."""

    def _link(self, name: str, target: Path):
        link = self.legal / name
        if link.exists() or link.is_symlink():
            link.unlink()
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError, AttributeError) as e:  # Windows without Developer Mode
            self.skipTest(f"cannot create a symlink here: {e}")
        return link

    def test_a_symlinked_legal_file_is_refused_with_the_normal_404(self):
        secret = self.data / "auth_tokens.json"
        secret.write_text('{"tok": "SYMLINK-SECRET-MARKER"}', encoding="utf-8")
        self._link("terms.md", secret)
        code, headers, body = self._page("terms")
        self.assertEqual(code, 404)
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertIn("not available", body)
        self.assertNotIn("SYMLINK-SECRET-MARKER", body)
        # ...and tokenless, the way a stranger on the tunnel would ask
        self._arm()
        code, _h, body = self._page("terms", self._guest(token=False))
        self.assertEqual(code, 404)
        self.assertNotIn("SYMLINK-SECRET-MARKER", body)

    def test_a_symlinked_version_file_is_not_followed_either(self):
        secret = self.data / "workspace.json"
        secret.write_text("9.9.9-from-secret", encoding="utf-8")
        self._link("VERSION", secret)
        self.assertEqual(clipdrop._legal_version(), clipdrop._LEGAL_NO_VERSION)
        _c, _h, body = self._page("privacy")
        self.assertNotIn("9.9.9-from-secret", body)

    def test_the_resolved_path_check_holds_even_if_is_symlink_is_fooled(self):
        """Second line of defence: a link anywhere on the path, a junction, a mount."""
        secret = self.data / "auth_tokens.json"
        secret.write_text("RESOLVE-SECRET-MARKER", encoding="utf-8")
        self._link("contact.md", secret)
        with mock.patch.object(Path, "is_symlink", return_value=False):
            self.assertIsNone(clipdrop._legal_read("contact.md", 1 << 20))
        self.assertIsNone(clipdrop._legal_read("contact.md", 1 << 20))

    def test_a_legal_dir_that_is_itself_a_link_still_serves_its_own_files(self):
        """Not over-refusing: a developer may point the legal folder at a link."""
        real = Path(self._tmp.name) / "real-legal"
        real.mkdir()
        (real / "terms.md").write_text("# Real\n\nLINKED-DIR-MARKER\n", encoding="utf-8")
        linkdir = Path(self._tmp.name) / "legal-link"
        try:
            os.symlink(real, linkdir, target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"cannot create a directory symlink here: {e}")
        clipdrop.LEGAL_DIR = linkdir
        code, _h, body = self._page("terms")
        self.assertEqual(code, 200)
        self.assertIn("LINKED-DIR-MARKER", body)

    def test_plain_files_are_still_read(self):
        self.assertIn("TERMS-BODY-MARKER", clipdrop._legal_read("terms.md", 1 << 20))
        self.assertIsNone(clipdrop._legal_read("no-such.md", 1 << 20))


class ConsentConcurrencyTest(LegalBase):
    """D3: concurrent accepts returned intermittent 500s on Windows (os.replace PermissionError)."""

    def _accept_status(self):
        req = urllib.request.Request(
            self.base + "/api/legal/accept", data=json.dumps({"age_ok": True}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except Exception as e:  # a reset socket is a failure too
            return type(e).__name__

    def test_25_threads_by_20_rounds_all_get_200(self):
        threads_n, rounds = 25, 20
        results: list = []
        lock = threading.Lock()
        barrier = threading.Barrier(threads_n)

        def worker():
            for _ in range(rounds):
                barrier.wait(timeout=120)  # all 25 arrive together, every round
                st = self._accept_status()
                with lock:
                    results.append(st)

        ts = [threading.Thread(target=worker) for _ in range(threads_n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=300)
        self.assertEqual(len(results), threads_n * rounds)
        bad = [r for r in results if r != 200]
        self.assertEqual(bad, [], f"{len(bad)} of {len(results)} concurrent accepts failed")
        rec = json.loads(self.consent_file.read_text(encoding="utf-8"))
        self.assertEqual(set(rec), {"version", "accepted_at", "age_attested"})
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.startswith(".legal_consent")], [])

    def test_accepts_and_status_reads_can_race_without_a_failure(self):
        stop = threading.Event()
        bad: list = []
        keys = {"version", "accepted", "accepted_version", "accepted_at", "is_host"}

        def reader():
            while not stop.is_set():
                code, _h, body = self._call("GET", "/api/legal/status", self._host())
                if code != 200 or set(body) != keys:
                    bad.append((code, body))

        def writer():
            for _ in range(15):
                st = self._accept_status()
                if st != 200:
                    bad.append(st)

        rs = [threading.Thread(target=reader) for _ in range(4)]
        ws = [threading.Thread(target=writer) for _ in range(8)]
        for t in rs + ws:
            t.start()
        for t in ws:
            t.join(timeout=180)
        stop.set()
        for t in rs:
            t.join(timeout=30)
        self.assertEqual(bad, [])

    def test_writes_in_this_process_take_turns(self):
        """Deterministic on any OS: no two writers are ever inside os.replace at once."""
        inside, worst, real = [0], [0], clipdrop.os.replace
        lock = threading.Lock()

        def spy(src, dst):
            with lock:
                inside[0] += 1
                worst[0] = max(worst[0], inside[0])
            time.sleep(0.01)
            try:
                return real(src, dst)
            finally:
                with lock:
                    inside[0] -= 1

        errors: list = []

        def go():
            try:
                clipdrop._legal_consent_write("7.7.7")
            except Exception as e:
                errors.append(e)

        with mock.patch.object(clipdrop.os, "replace", side_effect=spy):
            ts = [threading.Thread(target=go) for _ in range(12)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(worst[0], 1, "two consent writes overlapped")

    def test_a_transient_permission_error_is_retried_then_succeeds(self):
        real, calls = clipdrop.os.replace, []

        def flaky(src, dst):
            calls.append(1)
            if len(calls) < clipdrop._LEGAL_REPLACE_TRIES:
                raise PermissionError(13, "in use by another process")
            return real(src, dst)

        with mock.patch.object(clipdrop.os, "replace", side_effect=flaky), \
                mock.patch.object(clipdrop.time, "sleep"):
            code, _h, body = self._accept()
        self.assertEqual(code, 200, body)
        self.assertEqual(len(calls), clipdrop._LEGAL_REPLACE_TRIES)
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.startswith(".legal_consent")], [])

    def test_a_permanent_permission_error_still_ends_in_a_500_and_cleans_up(self):
        with mock.patch.object(clipdrop.os, "replace", side_effect=PermissionError(13, "locked")), \
                mock.patch.object(clipdrop.time, "sleep"):
            code, _h, body = self._accept()
        self.assertEqual(code, 500, body)
        self.assertFalse(self.consent_file.exists())
        self.assertEqual([p.name for p in self.data.iterdir() if p.name.startswith(".legal_consent")], [])

    def test_the_retry_budget_is_five_tries_of_about_twenty_ms(self):
        self.assertGreaterEqual(clipdrop._LEGAL_REPLACE_TRIES, 5)
        self.assertGreaterEqual(clipdrop._LEGAL_REPLACE_WAIT, 0.02)


if __name__ == "__main__":
    unittest.main()
