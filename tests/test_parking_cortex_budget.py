"""P24: the Cortex run payload only carries fields the engine route has.

POST /api/engine/run EngineRunIn has no skill pack and no token budget.
A stopped event already in the response body is kept. This is not a live stream.
"""
from __future__ import annotations

from unittest import mock

import cortex_client


def _ready(post):
    return (
        mock.patch.object(cortex_client, "ensure_engine", lambda **_k: {"ok": True}),
        mock.patch.object(
            cortex_client,
            "health",
            lambda: {"ok": True, "url": "http://127.0.0.1:8011", "raw": {"status": "ok", "pack": "dms"}},
        ),
        mock.patch.object(
            cortex_client,
            "_get",
            lambda path, timeout=1.5, **_k: {"ok": True, "config": {}} if str(path).endswith("/specs") else None,
        ),
        mock.patch.object(cortex_client, "_post", post),
    )


def _run(post, **kw):
    patches = _ready(post)
    for p in patches:
        p.start()
    try:
        return cortex_client.engine_agent_loop("hi", **kw)
    finally:
        for p in reversed(patches):
            p.stop()


def test_payload_omits_skill_pack_and_budget_and_keeps_stopped():
    seen: dict = {}

    def fake_post(path, body, timeout=1.5, **_k):
        seen["path"] = path
        seen["body"] = body
        return {
            "ok": False,
            "stop_reason": "stopped",
            "events": [
                {"type": "token", "text": "partial"},
                {"type": "stopped", "text": "Stopped."},
            ],
        }

    out = _run(fake_post, skill_pack="research", token_budget=400, max_steps=4)
    assert seen["path"] == "/api/engine/run"
    body = seen["body"]
    assert body["architecture_preset"] == "agent"
    assert body["prompt"] == "hi"
    assert body["max_steps"] == 4
    assert "skill_pack" not in body
    assert "token_budget" not in body
    assert "skill" not in body
    types = [ev.get("type") for ev in out["events"]]
    assert "stopped" in types
    assert out["stop_reason"] == "stopped"


def test_ok_body_does_not_filter_a_stopped_event():
    def fake_post(path, body, timeout=1.5, **_k):
        return {
            "ok": True,
            "content": "partial",
            "events": [{"type": "token", "text": "partial"}, {"type": "stopped"}],
        }

    out = _run(fake_post)
    assert [ev.get("type") for ev in out["events"]] == ["token", "stopped"]
