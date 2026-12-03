"""VM-2.1: the systemd unit for AirGPT in the agent VM.

String-level checks, like tests/test_ready03_bundle.py. Nothing is installed
or started. The unit must keep AirGPT on loopback with the tunnel off, run as
an unprivileged user, and carry no secret value.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIT = ROOT / "bundle" / "airgpt.service"


def _text() -> str:
    return UNIT.read_text(encoding="utf-8")


def _directives() -> list[tuple[str, str]]:
    """(key, value) for every non-comment directive line."""
    out = []
    for line in _text().splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";", "[")):
            continue
        key, _, value = s.partition("=")
        out.append((key.strip(), value.strip()))
    return out


def _values(key: str) -> list[str]:
    return [v for k, v in _directives() if k == key]


def _env() -> dict[str, str]:
    env = {}
    for raw in _values("Environment"):
        for part in raw.split():
            name, _, val = part.strip('"').partition("=")
            env[name] = val
    return env


def test_unit_file_exists_and_has_sections():
    text = _text()
    for section in ("[Unit]", "[Service]", "[Install]"):
        assert section in text
    assert "—" not in text and "–" not in text


def test_loopback_bind_on_8765():
    env = _env()
    assert env.get("AIRGPT_BIND") == "127.0.0.1"
    assert "8765" in _text()
    # clipdrop.py fixes the port; the unit relies on it.
    assert "PORT = 8765" in (ROOT / "clipdrop.py").read_text(encoding="utf-8")
    assert "0.0.0.0" not in _text()
    assert "::" not in "".join(_values("Environment"))


def test_tunnel_off_and_no_browser():
    env = _env()
    assert env.get("AIRGPT_TUNNEL") == "0"
    assert env.get("AIRGPT_NO_BROWSER") == "1"


def test_token_by_file_path_only():
    env = _env()
    assert env.get("NETIE_TOKEN_FILE", "").startswith("/")
    assert not _values("EnvironmentFile")
    for name, val in env.items():
        upper = name.upper()
        if upper == "NETIE_TOKEN_FILE":
            continue
        for word in ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSCODE"):
            assert word not in upper, f"{name} looks like a secret value"
    text = _text()
    assert not re.search(r"(?i)\b\w*(KEY|TOKEN|SECRET|PASSWORD)=\S", text.replace("NETIE_TOKEN_FILE=", ""))


def test_unprivileged_and_restart():
    user = _values("User")
    assert user and user[0] not in ("root", "0", "")
    assert _values("Restart") == ["on-failure"]
    assert not _values("DynamicUser") or _values("DynamicUser") == ["false"]


def test_hardening():
    assert _values("NoNewPrivileges") == ["true"]
    assert _values("ProtectSystem") == ["strict"]
    assert _values("ProtectHome") == ["true"]
    assert _values("MemoryMax") == ["2G"]
    rw = _values("ReadWritePaths")
    data_dir = _env().get("AIRGPT_DATA_DIR")
    assert data_dir and rw == [data_dir], "ReadWritePaths must be the data dir only"


def test_exec_start_runs_clipdrop():
    exec_start = _values("ExecStart")
    assert len(exec_start) == 1
    assert exec_start[0].endswith("clipdrop.py")
    assert "--tunnel" not in exec_start[0]


def test_no_forbidden_mounts_or_paths():
    text = _text()
    assert "/mnt/user" not in text
    assert not re.search(r"/mnt/disk", text)
    assert "docker.sock" not in text
    for key in ("BindPaths", "BindReadOnlyPaths", "ReadWritePaths"):
        for v in _values(key):
            assert not v.startswith("/mnt"), v
            assert v not in ("/", "/home", "/root", "/etc", "/var")
