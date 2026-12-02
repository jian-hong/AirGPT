"""Product shell for the parking-lot rows this lane owns.

P3 chart confirm, P5 one sheet, P18 archive and joins, P23 explicit web and
values-only packs, P29 the format-version-1 notice.
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import zipfile
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import http.client as http_client
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import auth  # noqa: E402
import clipdrop  # noqa: E402
import db  # noqa: E402
import parking_routes  # noqa: E402
from config import DATA_DIR, ROOT  # noqa: E402

FORBIDDEN_PORTS = {8765, 8010, 8011, 5000}
_AUTH_FILES = (
    "auth_tokens.json",
    "token_session_acl.json",
    "session_shares.json",
    "token_meta.json",
)


def _serve():
    for _ in range(5):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
        if srv.server_address[1] not in FORBIDDEN_PORTS:
            return srv
        srv.server_close()
    raise RuntimeError("ephemeral port landed on a reserved port")


class Client:
    def __init__(self, port: int):
        self.port = port

    def request(self, method, path, body=None, remote=False, token=None, raw=False):
        headers = {}
        if remote:
            headers["Host"] = "x.trycloudflare.com"
            headers["CF-Connecting-IP"] = "203.0.113.50"
        else:
            headers["Host"] = "127.0.0.1:%d" % self.port
        if token:
            headers["X-AirGPT-Token"] = token
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn = http_client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        status = resp.status
        conn.close()
        if raw:
            return status, payload
        try:
            return status, json.loads(payload.decode() or "{}")
        except ValueError:
            return status, payload.decode("utf-8", "replace")


@pytest.fixture(scope="module")
def http():
    tmp = Path(os.environ.get("TMPDIR") or "/tmp") / "airgpt-parking-product"
    tmp.mkdir(parents=True, exist_ok=True)
    saved = {
        "db": db.DB_PATH,
        "policy": __import__("access_policy").POLICY_FILE,
        "ws": auth.WORKSPACE_FILE,
    }
    import access_policy

    db.DB_PATH = tmp / "clipdrop.db"
    access_policy.POLICY_FILE = tmp / "access_policy.json"
    auth.WORKSPACE_FILE = tmp / "workspace.json"
    for path in (db.DB_PATH, access_policy.POLICY_FILE, auth.WORKSPACE_FILE):
        if path.exists():
            path.unlink()
    db.init_db()
    srv = _serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    client = Client(srv.server_address[1])
    yield client
    srv.shutdown()
    srv.server_close()
    db.DB_PATH = saved["db"]
    access_policy.POLICY_FILE = saved["policy"]
    auth.WORKSPACE_FILE = saved["ws"]


@pytest.fixture()
def rag(tmp_path, monkeypatch):
    from rag import store

    root = tmp_path / "rag"
    root.mkdir()
    monkeypatch.setattr(store, "RAG_DIR", root)
    monkeypatch.setattr(store, "DB_PATH", root / "rag.db")
    monkeypatch.setattr(store, "BLOB_DIR", root)
    store.init()
    return store


@contextmanager
def joined_phone():
    """Passcode set, and a token for a phone that joined with it."""
    prior = auth.WORKSPACE_FILE.read_bytes() if auth.WORKSPACE_FILE.is_file() else None
    try:
        if auth.WORKSPACE_FILE.is_file():
            auth.WORKSPACE_FILE.unlink()
        made = auth.init_workspace("host@example.com", "secret123")
        assert made["ok"], made
        with preserved_auth_files():
            joined = auth.join_workspace("secret123")
            assert joined["ok"], joined
            yield joined["token"]
    finally:
        if prior is None:
            if auth.WORKSPACE_FILE.is_file():
                auth.WORKSPACE_FILE.unlink()
        else:
            auth.WORKSPACE_FILE.write_bytes(prior)


@contextmanager
def preserved_auth_files():
    saved = {}
    for name in _AUTH_FILES:
        path = DATA_DIR / name
        saved[name] = path.read_bytes() if path.is_file() else None
    tokens = dict(auth._tokens)
    shares = dict(auth._session_shares)
    revoked = set(auth._revoked_tokens)
    try:
        yield
    finally:
        auth._tokens.clear()
        auth._tokens.update(tokens)
        auth._session_shares.clear()
        auth._session_shares.update(shares)
        auth._revoked_tokens.clear()
        auth._revoked_tokens.update(revoked)
        for name, data in saved.items():
            path = DATA_DIR / name
            if data is None:
                if path.is_file():
                    path.unlink()
            else:
                path.write_bytes(data)


def _pack(sources, files):
    from rag import export_import

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        manifest = {
            "format": export_import.PACK_FORMAT,
            "version": 1,
            "space": {
                "name": "Old pack",
                "depth_default": "high",
                "modalities": ["text"],
                "profile": "local",
                "config": {},
            },
            "sources": sources,
            "integrity": {"algo": "sha256", "files": {}},
        }
        zf.writestr("manifest.json", json.dumps(manifest))
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_dispatch_leaves_paths_it_does_not_own():
    class Bare:
        def _json(self, code, data):
            raise AssertionError("unowned path must not be answered")

    assert parking_routes.dispatch(Bare(), "/api/sessions", "GET") is False
    assert parking_routes.dispatch(Bare(), "/p2p", "GET") is False


def test_top5_sales_proposes_a_bar_and_draws_nothing_until_confirm():
    from rag.chart_intent import propose

    src = Path(propose.__code__.co_filename).read_text(encoding="utf-8")
    for banned in ("ai_engine", "openai", "urllib", "requests"):
        assert banned not in src

    pending = propose("top 5 sales", confirm=False)
    assert pending["chart"] == "bar"
    assert pending["columns"] == ["sales"]
    assert "hides the order" in pending["reason"]
    assert pending["draw"] is None

    named = propose("top 5 sales", ["Region", "Sales"], confirm=False)
    assert named["columns"] == ["Region", "Sales"]
    assert named["draw"] is None

    drawn = propose("pie of the top 5 sales", ["Region", "Sales"], confirm=True)
    assert drawn["chart"] == "bar"
    assert drawn["draw"]["type"] == "bar"
    assert drawn["draw"]["columns"] == ["Region", "Sales"]
    assert drawn["draw"]["type"] != "pie"

    plain = propose("who manages the warehouse", confirm=True)
    assert plain["chart"] is None
    assert plain["draw"] is None


def test_chart_route_sends_the_same_proposal(http):
    js = (ROOT / "ui" / "chart_intent.js").read_text(encoding="utf-8")
    assert "confirm: !!confirm" in js
    assert "post(question, columns, true)" in js
    assert "Nothing drawn" in js

    status, body = http.request("POST", "/api/parking/chart", {"question": "top 5 sales", "confirm": False})
    assert status == 200
    assert body["chart"] == "bar"
    assert body["columns"] == ["sales"]
    assert body["draw"] is None

    status, drawn = http.request(
        "POST", "/api/parking/chart",
        {"question": "top 5 sales", "columns": ["Region", "Sales"], "confirm": True},
    )
    assert status == 200
    assert drawn["draw"]["type"] == "bar"
    assert drawn["draw"]["columns"] == ["Region", "Sales"]

    with joined_phone() as token:
        status, denied = http.request(
            "POST", "/api/parking/chart", {"question": "top 5 sales", "confirm": True},
            remote=True, token=token,
        )
    assert status == 403
    assert denied["error"] == "host only"


def test_sheet_table_caps_at_200_and_does_not_substitute():
    sales = (["item"], [["ONLY-SALES"]])
    costs_rows = [["R%03d" % i] for i in range(1, 251)]
    frames = {"Sales": sales, "Costs": (["item"], costs_rows)}

    costs = parking_routes.sheet_table(frames, "Costs")
    assert costs["ok"] and costs["sheet"] == "Costs"
    assert costs["returned"] == 200
    assert costs["row_count"] == 250
    assert costs["capped"] is True
    flat = [cell for row in costs["rows"] for cell in row]
    assert "R001" in flat and "R200" in flat
    assert "R201" not in flat and "ONLY-SALES" not in flat

    missing = parking_routes.sheet_table(frames, "Other")
    assert missing["ok"] is False
    assert missing["rows"] == []
    assert missing["sheet"] == "Other"
    assert "ONLY-SALES" not in json.dumps(missing["rows"])

    unnamed = parking_routes.sheet_table(frames, None)
    assert unnamed["ok"] is False
    assert unnamed["rows"] == []


def test_sheet_route_returns_the_named_sheet_only(http, rag, tmp_path):
    import openpyxl

    from rag import ingest

    book = tmp_path / "book.xlsx"
    wb = openpyxl.Workbook()
    sales = wb.active
    sales.title = "Sales"
    sales.append(["item"])
    sales.append(["ONLY-SALES"])
    costs = wb.create_sheet("Costs")
    costs.append(["item"])
    costs.append(["ONLY-COSTS"])
    wb.save(book)
    rows = tmp_path / "rows.csv"
    lines = ["n"] + ["R%03d" % i for i in range(1, 251)]
    rows.write_text("\n".join(lines) + "\n", encoding="utf-8")

    space = rag.create_space("Sheets")
    out = ingest.ingest_paths(int(space["id"]), [book, rows], force=True)
    assert out.get("ok"), out
    sources = {s["title"]: int(s["id"]) for s in rag.list_sources(int(space["id"]))}

    status, body = http.request(
        "GET", "/api/parking/sheet?source_id=%d&sheet=Costs" % sources["book.xlsx"],
    )
    assert status == 200, body
    assert body["sheet"] == "Costs"
    flat = [cell for row in body["rows"] for cell in row]
    assert "ONLY-COSTS" in flat
    assert "ONLY-SALES" not in flat

    status, missing = http.request(
        "GET", "/api/parking/sheet?source_id=%d&sheet=Other" % sources["book.xlsx"],
    )
    assert status == 404
    assert missing["rows"] == []
    assert "ONLY-SALES" not in json.dumps(missing.get("rows"))

    status, capped = http.request("GET", "/api/parking/sheet?source_id=%d" % sources["rows.csv"])
    assert status == 200, capped
    assert capped["returned"] == 200
    assert capped["row_count"] == 250
    assert capped["capped"] is True
    values = [cell for row in capped["rows"] for cell in row]
    assert "R200" in values and "R201" not in values

    js = (ROOT / "ui" / "sheet_view.js").read_text(encoding="utf-8")
    assert "payload.rows" in js
    assert "grafana" not in js.lower()
    assert "peerjs" not in js.lower()


def test_archived_list_and_restore_use_the_same_unarchive_write(http):
    sid = db.create_session("Parking archive chat")["id"]
    db.update_session_meta(sid, archived=True)
    assert all(s["id"] != sid for s in db.list_sessions(200))

    status, body = http.request("GET", "/api/parking/archived")
    assert status == 200
    assert any(c["id"] == sid and c["title"] == "Parking archive chat" for c in body["chats"])

    with joined_phone() as token:
        status, denied = http.request(
            "POST", "/api/parking/archived/%d/restore" % sid, {}, remote=True, token=token,
        )
    assert status == 403 and denied["error"] == "host only"
    assert db.get_session(sid)["archived"]

    status, restored = http.request("POST", "/api/parking/archived/%d/restore" % sid, {})
    assert status == 200 and restored["ok"] and restored["archived"] is False
    again = db.get_session(sid)
    assert again and not again["archived"]
    status, body = http.request("GET", "/api/parking/archived")
    assert all(c["id"] != sid for c in body["chats"])
    assert any(s["id"] == sid for s in db.list_sessions(200))

    status, missing = http.request("POST", "/api/parking/archived/999999/restore", {})
    assert status == 404


def test_share_guest_cannot_list_archived_chats(http):
    with preserved_auth_files():
        sid = db.create_session("Share target chat")["id"]
        share = auth.issue_session_share(sid, "view", host_verified=True)
        assert share["ok"], share
        guest = auth.redeem_session_share(share["share_token"])
        assert guest["ok"], guest
        status, body = http.request("GET", "/api/parking/archived", token=guest["token"], remote=True)
    assert status == 403
    assert "chats" not in body


def test_join_approve_and_deny_are_persisted_for_the_host(http):
    import access_policy

    access_policy.request_access("203.0.113.77", "Phone")
    access_policy.request_access("203.0.113.78", "Other")
    status, listed = http.request("GET", "/api/parking/joins")
    assert status == 200
    pending = {p["ip"] for p in listed["pending"]}
    assert "203.0.113.77" in pending and "203.0.113.78" in pending

    with joined_phone() as token:
        status, denied = http.request(
            "POST", "/api/parking/joins/approve", {"ip": "203.0.113.77", "name": "Phone"},
            remote=True, token=token,
        )
    assert status == 403 and denied["error"] == "host only"
    disk = json.loads(access_policy.POLICY_FILE.read_text(encoding="utf-8"))
    assert all(e.get("ip") != "203.0.113.77" for e in disk["approved"])

    status, approved = http.request(
        "POST", "/api/parking/joins/approve", {"ip": "203.0.113.77", "name": "Phone"},
    )
    assert status == 200 and approved["ok"]
    disk = json.loads(access_policy.POLICY_FILE.read_text(encoding="utf-8"))
    assert any(e.get("ip") == "203.0.113.77" for e in disk["approved"])
    assert all(p.get("ip") != "203.0.113.77" for p in disk["pending"])

    status, rejected = http.request("POST", "/api/parking/joins/deny", {"ip": "203.0.113.78"})
    assert status == 200 and rejected["ok"]
    disk = json.loads(access_policy.POLICY_FILE.read_text(encoding="utf-8"))
    assert "203.0.113.78" in disk["denied"]
    assert all(p.get("ip") != "203.0.113.78" for p in disk["pending"])


def test_hook_import_error_is_not_hidden(monkeypatch):
    """A broken import inside a hook module must not look like 'no runner'."""
    import importlib

    def fake(name, package=None):
        if name == "hook_runner":
            raise ModuleNotFoundError("No module named 'requests'", name="requests")
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    monkeypatch.setattr(importlib, "import_module", fake)
    with pytest.raises(ModuleNotFoundError) as caught:
        parking_routes.find_hook_runner()
    assert caught.value.name == "requests"


def test_chart_button_waits_for_auth_and_hides_for_a_share_guest():
    js = (ROOT / "ui" / "chart_intent.js").read_text(encoding="utf-8")
    assert "AirUI.shareAcl" in js
    assert "DOMContentLoaded" not in js
    # The button is registered for the post-auth boot, not painted at parse time.
    tail = js[js.rfind("window.ChartIntent"):]
    assert "addBoot(boot)" in tail
    assert "boot();" not in tail


def test_hooks_stay_not_applied_and_admin_states_stay_unreachable(http):
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    assert "saved in this browser only and are not applied yet" in page
    ui = (ROOT / "ui" / "archive_ui.js").read_text(encoding="utf-8")
    assert "Your hooks are saved in this browser only and are not applied yet." in ui
    assert parking_routes.find_hook_runner() is None

    status, hooks = http.request("GET", "/api/parking/hooks")
    assert status == 200
    assert hooks["applied"] is False
    assert "not applied yet" in hooks["notice"]

    status, states = http.request("GET", "/api/parking/admin-states")
    assert status == 200
    assert states["detector"] is False
    assert states["suspicious"] == "unreachable"
    assert states["concern"] == "unreachable"
    assert "no detector" in states["notice"]
    route_src = (ROOT / "parking_routes.py").read_text(encoding="utf-8")
    assert "import audit" not in route_src


def test_p2p_on_a_phone_requires_the_existing_passcode_gate(http):
    page = (ROOT / "p2p-drop.html").read_text(encoding="utf-8")
    assert "unpkg.com/peerjs" in page
    assert "0.peerjs.com" in page
    ours = (ROOT / "parking_routes.py").read_text(encoding="utf-8")
    assert "peerjs" not in ours.lower()
    assert not list(ROOT.glob("**/peerjs*.js"))

    prior = auth.WORKSPACE_FILE.read_bytes() if auth.WORKSPACE_FILE.is_file() else None
    try:
        if auth.WORKSPACE_FILE.is_file():
            auth.WORKSPACE_FILE.unlink()
        made = auth.init_workspace("host@example.com", "secret123")
        assert made["ok"], made
        assert auth.passcode_required()

        status, body = http.request("GET", "/p2p", remote=True, raw=True)
        assert status == 401
        assert b"peerjs" not in body.lower()

        with preserved_auth_files():
            joined = auth.join_workspace("secret123")
            assert joined["ok"], joined
            status, body = http.request("GET", "/p2p", remote=True, token=joined["token"], raw=True)
        assert status == 200
        assert b"unpkg.com/peerjs" in body
        assert b"0.peerjs.com" in body
    finally:
        if prior is None:
            if auth.WORKSPACE_FILE.is_file():
                auth.WORKSPACE_FILE.unlink()
        else:
            auth.WORKSPACE_FILE.write_bytes(prior)


def test_ordinary_question_does_not_set_web_used(rag, tmp_path):
    from rag import answer, ingest

    note = tmp_path / "warehouse.txt"
    note.write_text("Priya manages the warehouse in Penang.\n", encoding="utf-8")
    space = rag.create_space("Web")
    out = ingest.ingest_paths(int(space["id"]), [note], force=True)
    assert out.get("ok"), out
    question = "who manages the warehouse in Penang"
    assert answer.wants_web(question) is False
    done = None
    for ev in answer.answer_events(int(space["id"]), question, use_llm=False):
        if ev.get("type") == "done":
            done = ev
    assert done is not None
    assert done.get("web_used") is False
    assert "web results" not in (done.get("answer") or "").lower()


def test_spreadsheet_pack_stays_values_only_text(rag, tmp_path):
    import openpyxl

    from rag import export_import, ingest

    book = tmp_path / "sales.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Region", "Amount"])
    ws.append(["North", 5])
    ws["C1"] = "CELL-VALUE-77"
    ws["D1"] = "=SUM(B2)"
    wb.save(book)
    original = book.read_bytes()
    space = rag.create_space("Pack")
    out = ingest.ingest_paths(int(space["id"]), [book], force=True)
    assert out.get("ok"), out
    pack = export_import.export_space(int(space["id"]), include_chats=False)
    with zipfile.ZipFile(io.BytesIO(pack)) as zf:
        names = [n for n in zf.namelist() if n.startswith("sources/")]
        assert names
        assert all(not n.lower().endswith((".xlsx", ".xlsm")) for n in names)
        blob = b"".join(zf.read(n) for n in names)
        assert original not in (zf.read(n) for n in names)
        assert b"CELL-VALUE-77" in blob
        assert b"[Content_Types].xml" not in pack
        assert b"xl/workbook.xml" not in pack
    imported = export_import.import_pack(pack, name="Copy", rebuild=False)
    assert imported.get("ok"), imported
    assert "no structured tables" not in (imported.get("notice") or "")


def test_format_version_1_text_pack_notices_it_has_no_structured_tables(rag):
    from rag import export_import

    text = _pack(
        [{
            "pack_path": "sources/0001__notes.txt",
            "title": "notes.txt",
            "content_hash": "",
            "meta": {},
        }],
        {"sources/0001__notes.txt": b"The warehouse in Penang stores rice.\n"},
    )
    out = export_import.import_pack(text, name="Old text", rebuild=False)
    assert out["ok"], out
    assert "format-version-1" in out["notice"]
    assert "no structured tables" in out["notice"]

    structured = _pack(
        [{
            "pack_path": "sources/0001__sales.csv",
            "title": "sales.xlsx",
            "content_hash": "",
            "table_sheet": "Sales",
            "table_workbook": "sales.xlsx",
            "meta": {},
        }],
        {"sources/0001__sales.csv": b"Region,Amount\nNorth,5\n"},
    )
    kept = export_import.import_pack(structured, name="Old sheet", rebuild=False)
    assert kept["ok"], kept
    assert "no structured tables" not in (kept.get("notice") or "")


def test_share_key_label_stays_not_enforced():
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    assert 'class="rag-not-enforced">Not enforced yet<' in page
    assert "These keys do not control access yet." in page
    assert "Enforced" not in page[page.index("Share this RAG"):page.index("Share this RAG") + 180]
