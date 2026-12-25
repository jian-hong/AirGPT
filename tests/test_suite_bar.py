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
