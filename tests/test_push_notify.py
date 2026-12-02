"""AIRGPT-PUSH-16: host notification queue. Flag off. No network send.

The queue lives under AIRGPT_DATA_DIR. These tests point that at pytest's
tmp_path and inject a clock. They do not sleep and do not bind 8765.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import auth  # noqa: E402
import clipdrop  # noqa: E402
import push_notify  # noqa: E402

SECRET = "sek-TRANSCRIPT-9f3c1a"
TRANSCRIPT = "USER TRANSCRIPT LINE alpha-bravo"
BODY = "do not store this body"
MESSAGE = "do not store this message"
LEAKS = (SECRET, TRANSCRIPT, BODY, MESSAGE)


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("AIRGPT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIRGPT_PUSH", raising=False)
    push_notify.reset()
    yield
    push_notify.reset()


def call(server, method, path, body=None, host=None):
    port = server.server_address[1]
    headers = {"Host": host or "127.0.0.1:%d" % port}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        parsed = json.loads(raw.decode() or "{}")
    except ValueError:
        parsed = {"_raw": raw.decode("utf-8", "replace")}
    return resp.status, parsed, raw


def queue_file(tmp_path):
    return tmp_path / "push_queue.json"


def assert_no_leaks(raw, tmp_path):
    for leak in LEAKS:
        assert leak.encode() not in raw
        for path in tmp_path.rglob("*"):
            if path.is_file():
                assert leak.encode() not in path.read_bytes()


def test_waiting_stores_one_titled_notification(monkeypatch, server, tmp_path):
    monkeypatch.setenv("AIRGPT_PUSH", "1")
    status, body, raw = call(server, "POST", "/api/push/notify", {"kind": "waiting"})
    assert status == 200
    assert body == {"sent": True, "title": "Waiting on you"}
    assert b"Waiting on you" in raw
    status, pending, _ = call(server, "GET", "/api/push/pending")
    assert status == 200
    assert pending == {"titles": ["Waiting on you"]}
    assert json.loads(queue_file(tmp_path).read_text(encoding="utf-8")) == pending


def test_finished_stores_agent_finished(monkeypatch, server, tmp_path):
    monkeypatch.setenv("AIRGPT_PUSH", "1")
    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "finished"})
    assert status == 200
    assert body == {"sent": True, "title": "Agent finished"}
    _, pending, _ = call(server, "GET", "/api/push/pending")
    assert pending == {"titles": ["Agent finished"]}


def test_second_waiting_inside_window_stores_nothing_extra(monkeypatch, server, tmp_path):
    monkeypatch.setenv("AIRGPT_PUSH", "1")
    now = {"t": 0.0}
    monkeypatch.setattr(push_notify, "_clock", lambda: now["t"])
    assert push_notify.WINDOW_S == 30.0

    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "waiting"})
    assert status == 200 and body["sent"] is True

    now["t"] = 10.0
    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "waiting"})
    assert status == 200
    assert body == {"sent": False, "reason": "cooldown"}
    _, pending, _ = call(server, "GET", "/api/push/pending")
    assert pending == {"titles": ["Waiting on you"]}

    # A different kind is not the same burst.
    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "finished"})
    assert body == {"sent": True, "title": "Agent finished"}

    now["t"] = 29.0
    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "waiting"})
    assert body == {"sent": False, "reason": "cooldown"}

    now["t"] = 30.0
    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "waiting"})
    assert body == {"sent": True, "title": "Waiting on you"}
    _, pending, _ = call(server, "GET", "/api/push/pending")
    assert pending == {"titles": ["Waiting on you", "Agent finished", "Waiting on you"]}
    stored = queue_file(tmp_path).read_text(encoding="utf-8")
    assert json.loads(stored) == pending


def test_transcript_and_secret_are_not_stored_or_returned(monkeypatch, server, tmp_path):
    monkeypatch.setenv("AIRGPT_PUSH", "1")
    payload = {
        "kind": "waiting",
        "transcript": TRANSCRIPT,
        "secret": SECRET,
        "body": BODY,
        "message": MESSAGE,
    }
    status, body, raw = call(server, "POST", "/api/push/notify", payload)
    assert status == 200
    assert body == {"sent": True, "title": "Waiting on you"}
    _, pending, pending_raw = call(server, "GET", "/api/push/pending")
    assert pending == {"titles": ["Waiting on you"]}
    assert set(pending) == {"titles"}
    assert json.loads(queue_file(tmp_path).read_text(encoding="utf-8")) == {"titles": ["Waiting on you"]}
    assert_no_leaks(raw + pending_raw, tmp_path)


def test_unknown_kind_stores_nothing(monkeypatch, server, tmp_path):
    monkeypatch.setenv("AIRGPT_PUSH", "1")
    status, body, raw = call(server, "POST", "/api/push/notify", {
        "kind": "please wait",
        "transcript": TRANSCRIPT,
        "secret": SECRET,
    })
    assert status == 400
    assert body == {"sent": False, "reason": "unknown_kind"}
    assert not queue_file(tmp_path).exists()
    _, pending, pending_raw = call(server, "GET", "/api/push/pending")
    assert pending == {"titles": []}
    assert_no_leaks(raw + pending_raw, tmp_path)


def test_flag_off_stores_nothing(monkeypatch, server, tmp_path):
    payload = {
        "kind": "waiting",
        "transcript": TRANSCRIPT,
        "secret": SECRET,
        "body": BODY,
        "message": MESSAGE,
    }
    for value in (None, "0", ""):
        push_notify.reset()
        if value is None:
            monkeypatch.delenv("AIRGPT_PUSH", raising=False)
        else:
            monkeypatch.setenv("AIRGPT_PUSH", value)
        status, body, raw = call(server, "POST", "/api/push/notify", payload)
        assert status == 403
        assert body == {"sent": False, "reason": "flag_off"}
        assert not queue_file(tmp_path).exists()
        _, pending, pending_raw = call(server, "GET", "/api/push/pending")
        assert pending == {"titles": []}
        assert_no_leaks(raw + pending_raw, tmp_path)

    monkeypatch.setenv("AIRGPT_PUSH", "1")
    status, body, _ = call(server, "POST", "/api/push/notify", {"kind": "finished"})
    assert status == 200
    assert body == {"sent": True, "title": "Agent finished"}
    assert json.loads(queue_file(tmp_path).read_text(encoding="utf-8")) == {
        "titles": ["Agent finished"],
    }


def test_non_host_is_refused_and_stores_nothing(monkeypatch, server, tmp_path):
    monkeypatch.setenv("AIRGPT_PUSH", "1")
    # A passcode exists, so S1 is open, and the phone gate is disarmed, so auth
    # passes. The host-only line is then the one that refuses. The file is in
    # the temp dir, not the real workspace.
    ws = tmp_path / "workspace.json"
    ws.write_text(json.dumps({
        "email": "host@example.com",
        "salt": "s",
        "pass_hash": "not-a-real-hash",
        "passcode_off": True,
    }), encoding="utf-8")
    monkeypatch.setattr(auth, "WORKSPACE_FILE", ws)

    payload = {
        "kind": "waiting",
        "transcript": TRANSCRIPT,
        "secret": SECRET,
        "body": BODY,
        "message": MESSAGE,
    }
    status, body, raw = call(
        server, "POST", "/api/push/notify", payload, host="attacker.example",
    )
    other, other_body, _ = call(server, "GET", "/api/audit", host="attacker.example")
    assert status == other == 403
    assert body == other_body == {"error": "host only"}
    get_status, get_body, get_raw = call(
        server, "GET", "/api/push/pending", host="attacker.example",
    )
    assert get_status == 403
    assert get_body == {"error": "host only"}
    assert not queue_file(tmp_path).exists()
    _, pending, pending_raw = call(server, "GET", "/api/push/pending")
    assert pending == {"titles": []}
    assert_no_leaks(raw + get_raw + pending_raw, tmp_path)
