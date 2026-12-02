"""P17: Business needs a licence server, and a bug report has nowhere to go."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import license as app_license

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "index.html"


def _isolate(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(app_license, "LICENSE_FILE", tmp_path / "license.json")
    monkeypatch.setattr("netie_id.ACCOUNT_FILE", tmp_path / "account.json")


def test_personal_use_needs_no_key(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    status = app_license.get_status()
    assert status["sku"] == "personal"
    assert status["business_features"] is False
    assert status["can_use_ai"] is True
    assert status["licensed"] is False


def test_activate_without_server_does_not_mark_business(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr("ai_engine.load_env", lambda: {})
    posts: list = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: posts.append(a))
    out = app_license.activate_license("ABCD1234", "person@example.com")
    assert out == {"ok": False, "error": "no_licence_server"}
    assert posts == []
    assert not (tmp_path / "license.json").is_file()
    status = app_license.get_status()
    assert status["sku"] == "personal"
    assert status["business_features"] is False


def test_verify_none_refuses_even_when_called_directly(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(app_license, "_verify_online", lambda key, email="": None)
    out = app_license.activate_license("TEST-KEY-ABCDEFGH", "biz@example.com")
    assert out["ok"] is False
    assert out["error"] == "no_licence_server"
    assert not (tmp_path / "license.json").is_file()


def test_server_ok_still_activates(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr("ai_engine.load_env", lambda: {"AIRGPT_API_BASE": "http://licence.test"})

    class _Resp:
        def read(self):
            return b'{"ok":true,"org_id":"org_9","features":["dashboard"]}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen: dict = {}

    def _open(req, timeout=8):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _open)
    out = app_license.activate_license("TEST-KEY-ABCDEFGH", "biz@example.com")
    assert out["ok"] is True
    assert out["status"]["sku"] == "business"
    assert out["status"]["business_features"] is True
    assert seen["url"] == "http://licence.test/v1/license/verify"
    assert seen["body"]["key"] == "TEST-KEY-ABCDEFGH"
    saved = json.loads((tmp_path / "license.json").read_text(encoding="utf-8"))
    assert saved["sku"] == "business"
    assert saved["org_id"] == "org_9"


def test_server_rejection_does_not_mark_business(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr("ai_engine.load_env", lambda: {"AIRGPT_API_BASE": "http://licence.test"})

    class _Resp:
        def read(self):
            return b'{"ok":false,"error":"revoked"}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    out = app_license.activate_license("TEST-KEY-ABCDEFGH", "biz@example.com")
    assert out == {"ok": False, "error": "revoked"}
    assert not (tmp_path / "license.json").is_file()


def _js_function(html: str, name: str) -> str:
    token = f"function {name}("
    start = html.index(token)
    i = html.index("{", start)
    depth = 0
    for j in range(i, len(html)):
        ch = html[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start : j + 1]
    raise AssertionError(f"unclosed {name}")


def test_bug_report_refuses_and_log_omits_the_message():
    html = HTML.read_text(encoding="utf-8")
    assert "jianhong@netie.ai" not in html
    send = _js_function(html, "send")
    assert "mailto:" not in send
    assert "fetch(" not in send
    assert "location.href" not in send
    assert "detail:{error:attempt.log.error}" in send.replace(" ", "")
    click = _js_function(html, "bugClickRecord")
    assert "textContent" not in click
    script = "\n".join(
        [
            _js_function(html, "bugReportDestination"),
            click,
            _js_function(html, "bugReportAttempt"),
            "const posts=[];",
            "global.fetch=()=>{posts.push('fetch');};",
            "global.XMLHttpRequest=function(){posts.push('xhr');};",
            "const message='clicked Save the secret vault note';",
            "const out=bugReportAttempt(message);",
            "const rec=bugClickRecord({tagName:'BUTTON',id:'save',className:'btn primary',textContent:message});",
            "console.log(JSON.stringify({out,rec,posts}));",
        ]
    )
    proc = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["posts"] == []
    assert payload["out"]["ok"] is False
    assert payload["out"]["error"] == "no_report_destination"
    assert payload["out"]["posted"] is False
    log_line = json.dumps(payload["out"]["log"])
    assert "secret vault" not in log_line
    assert message_absent(log_line)
    assert "secret vault" not in json.dumps(payload["rec"])
    assert payload["rec"]["el"] == "button#save.btn.primary"


def message_absent(log_line: str) -> bool:
    return "clicked Save" not in log_line
