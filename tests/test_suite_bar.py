"""The switcher at the top left: which apps the page is told about, and who is told (suite_bar.py)."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apps_hub  # noqa: E402
import clipdrop  # noqa: E402
import crew_link  # noqa: E402
import suite_bar  # noqa: E402
import suite_list  # noqa: E402
from test_guest_boundary import GuestBoundaryBase  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APPS = [
    {"id": "crew", "name": "Crew", "url": "http://127.0.0.1:8020/app", "viewers": True},
    {"id": "airgpt", "name": "AirGPT", "url": "http://127.0.0.1:8765/"},
    {"id": "dms", "name": "DMS", "url": "http://127.0.0.1:8090", "health": "http://127.0.0.1:8090/health"},
    {"id": "vault", "name": "OpenVault", "url": "javascript:alert(1)"},
]


def test_the_copies_from_netie_crew_are_not_edited():
    """ui/netie-bar/netie-bar.js and suite_list.py come from Netie-AI/Cortex, packages/netie_bar. Change them there."""
    folder = ROOT / "ui" / "netie-bar"
    want = dict(reversed(line.split()) for line in (folder / "netie-bar.js.sha256").read_text(encoding="utf-8").splitlines())
    assert set(want) == {"netie-bar.js", "suite_list.py"}
    for name, file in (("netie-bar.js", folder / "netie-bar.js"), ("suite_list.py", ROOT / "suite_list.py")):
        # A checkout on Windows may write CRLF. The copy is still the copy.
        assert hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == want[name], name
    version = (folder / "VERSION").read_text(encoding="utf-8").strip()
    assert f"Netie bar {version} " in (folder / "netie-bar.js").read_text(encoding="utf-8")[:80]


def test_where_the_list_is(monkeypatch, tmp_path):
    import config
    import settings

    env = tmp_path / "env.local"
    monkeypatch.setattr(settings, "ENV_FILE", env)
    monkeypatch.delenv("AIRGPT_SUITE_FILE", raising=False)
    assert suite_bar.file() == config.DATA_DIR / "suite.json"
    env.write_text(f"AIRGPT_SUITE_FILE={tmp_path / 'shared.json'}\n", encoding="utf-8")
    assert suite_bar.file() == tmp_path / "shared.json"
    monkeypatch.setenv("AIRGPT_SUITE_FILE", str(tmp_path / "other.json"))
    assert suite_bar.file() == tmp_path / "other.json"


@pytest.mark.parametrize("body", [None, b"", b"{", b"[]", b'{"apps": 3}', b'{"apps": [' + b" " * 5_000_000 + b"]}", "\u00e9".encode("latin-1")], ids=["none", "empty", "cut", "a list", "a number", "5 MB", "not text"])
def test_no_file_breaks_the_page(monkeypatch, tmp_path, body):
    file = tmp_path / "suite.json"
    monkeypatch.setenv("AIRGPT_SUITE_FILE", str(file))
    if body is not None:
        file.write_bytes(body)
    assert suite_bar.answer(True) == {"here": "airgpt", "apps": []}


def _offer(apps, keep=False):
    code, got = suite_bar.offered(json.dumps({"apps": apps, "keep": keep}).encode())
    return code, got


def test_a_list_from_crew_on_another_computer_is_shown_first_and_kept_after_a_yes(monkeypatch, tmp_path):
    import config
    import settings

    monkeypatch.delenv("AIRGPT_SUITE_FILE", raising=False)
    monkeypatch.setattr(settings, "ENV_FILE", tmp_path / "env.local")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    file = tmp_path / "suite.json"
    hurt = [None, 3, {"id": "bank", "url": "https://evil.example/"}, {"id": "deck", "url": "https://owner:pw@deck.example/"}, {"id": "crew", "url": "https://second.example/"}]
    code, got = _offer([{**APPS[0], "health": "http://127.0.0.1:1/health"}, *hurt, *APPS[1:]])
    assert code == 200 and got == {"ok": True, "same": False, "apps": [{"id": a["id"], "name": a["name"], "url": a["url"]} for a in APPS[:3]]}
    assert not file.exists(), "showing it keeps nothing"
    code, got = _offer(APPS[:3], keep=True)
    kept = json.loads(file.read_text(encoding="utf-8"))["apps"]
    assert code == 200 and [a["id"] for a in kept] == ["crew", "airgpt", "dms"] and all(set(a) == {"id", "name", "url", "about", "viewers"} for a in kept), "an address where Crew's server asks means nothing here"
    assert kept[0]["viewers"] is True and suite_list.read(file).state == "ok" and sorted(p.name for p in tmp_path.iterdir()) == ["suite.json"]
    assert _offer(APPS[:3])[1]["same"] is True
    _offer(APPS[:2], keep=True)
    assert len(json.loads((tmp_path / "suite.json.before").read_text(encoding="utf-8"))["apps"]) == 3, "the one before is still there"


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'{"apps": 4}', b'{"apps": [1, 2]}', json.dumps({"apps": APPS[:1]}).encode(), b"\xff\xfe"], ids=["nothing", "cut", "a list", "a number", "no apps", "one app", "not text"])
def test_what_is_no_list_is_refused(monkeypatch, tmp_path, raw):
    monkeypatch.setenv("AIRGPT_SUITE_FILE", str(tmp_path / "suite.json"))
    code, got = suite_bar.offered(raw)
    assert code == 400 and got == {"ok": False, "error": "There is no list of Netie apps in this link."}


def test_a_list_that_a_setting_names_is_left_alone(monkeypatch, tmp_path):
    monkeypatch.setenv("AIRGPT_SUITE_FILE", str(tmp_path / "suite.json"))
    code, got = _offer(APPS[:3], keep=True)
    assert code == 409 and "AIRGPT_SUITE_FILE" in got["error"] and list(tmp_path.iterdir()) == []


def test_crew_that_airgpt_starts_writes_the_same_file(monkeypatch, tmp_path):
    """An owner adds the apps on Crew's page, and AirGPT shows them. Nobody edits a file or a setting."""
    monkeypatch.setenv("AIRGPT_SUITE_FILE", str(tmp_path / "suite.json"))
    monkeypatch.delenv("CREW_SUITE_FILE", raising=False)
    got: list[dict] = []

    class Started:
        returncode = 0

        def __init__(self, *a, env=None, **k):
            got.append(env)

        def poll(self):
            return 0

    monkeypatch.setattr(apps_hub.subprocess, "Popen", Started)
    monkeypatch.setattr(apps_hub, "_port_open", lambda port: False)
    monkeypatch.setattr(apps_hub, "_app_by_id", lambda i: {"id": i, "port": 1, "start": ["x"], "cwd": str(tmp_path)})
    apps_hub.start("crew")
    assert got[-1]["CREW_SUITE_FILE"] == str(tmp_path / "suite.json")
    monkeypatch.setenv("CREW_SUITE_FILE", "/set/by/hand.json")
    apps_hub.start("crew")
    assert got[-1]["CREW_SUITE_FILE"] == "/set/by/hand.json"
    monkeypatch.delenv("CREW_SUITE_FILE")
    apps_hub.start("ltx2")
    assert "CREW_SUITE_FILE" not in got[-1]


class TheListOverHttp(GuestBoundaryBase):
    """The real handler, with a real token for each kind of caller."""

    def setUp(self):
        super().setUp()
        file = self.data / "suite.json"
        file.write_text(json.dumps({"apps": APPS}), encoding="utf-8")
        self.asked: list[str] = []

        def ask(address: str) -> bool:
            self.asked.append(address)
            return "8090" not in address

        self.needs = mock.Mock(return_value=3)
        for patch in (
            mock.patch.dict(os.environ, {"AIRGPT_SUITE_FILE": str(file)}),
            mock.patch.object(suite_bar, "_health", suite_list.Health(ask)),
            mock.patch.object(crew_link, "needs", self.needs),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_host_gets_every_app_and_what_waits(self):
        code, headers, got = self._call("GET", "/suite.json", {})
        assert code == 200 and got["here"] == "airgpt"
        assert [(a["id"], a["up"], a["needs"]) for a in got["apps"]] == [("crew", True, 3), ("airgpt", True, None), ("dms", False, None)]
        assert set(got["apps"][0]) == {"id", "name", "url", "about", "up", "needs"}, "where the server asks is not told"
        assert "javascript" not in json.dumps(got)
        assert sorted(self.asked) == ["http://127.0.0.1:8020/app", "http://127.0.0.1:8090/health"], "it does not ask itself"
        self._call("GET", "/suite.json", {})
        assert len(self.asked) == 2, "at most once a minute"

    def test_a_page_of_somebody_else_cannot_read_it(self):
        for name in ("evil.example", "abc.trycloudflare.com"):  # a name that somebody points at this PC
            code, _h, got = self._call("GET", "/suite.json", {"Host": name})
            assert code == 403 and "apps" not in got, name
        assert self.asked == [] and not self.needs.called
        _code, headers, _got = self._call("GET", "/suite.json", {"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in {k.lower() for k in headers}

    def test_only_this_pc_takes_a_list(self):
        self._arm()
        with mock.patch.object(suite_bar, "offered") as took:
            for headers in (self._guest(), {"Origin": "https://evil.example"}, {"Host": "evil.example"}):
                assert self._call("POST", "/api/suite", headers, {"apps": APPS[:3], "keep": True})[0] in (401, 403)
            assert not took.called
            took.return_value = (200, {"ok": True})
            assert self._call("POST", "/api/suite", {}, {"apps": APPS[:3]})[0] == 200 and took.called

    def test_a_joined_phone_sees_what_was_opened_to_viewers(self):
        self._arm()
        token = self._guest()["X-AirGPT-Token"]
        with mock.patch.object(clipdrop, "_is_local_host", lambda ip: False):
            code, _h, got = self._call("GET", "/suite.json", {"X-AirGPT-Token": token})
            assert code == 200 and [(a["id"], a["needs"]) for a in got["apps"]] == [("crew", None), ("airgpt", None)]
            assert not self.needs.called
            assert self._call("GET", "/suite.json", {})[0] == 401, "and nobody without a token"

    def test_over_a_public_tunnel_there_is_nothing_to_switch_to(self):
        self._arm()
        code, _h, got = self._call("GET", "/suite.json", self._guest())
        assert (code, got) == (200, {"here": "airgpt", "apps": []}) and self.asked == []

    def test_a_link_to_one_chat_does_not_open_the_list(self):
        self._arm()
        with mock.patch.object(clipdrop.app_auth, "token_session_acl", lambda t: {"session_id": 1, "acl": "post"}):
            code, _h, got = self._call("GET", "/suite.json", self._guest())
        assert code == 403 and "apps" not in got
