"""The one model table: no retired names, and each vendor gets a request it accepts."""
from __future__ import annotations

from pathlib import Path

import ai_engine
import model_table

ROOT = Path(__file__).resolve().parents[1]

# Shut down or announced for shutdown on the vendor's own page, checked 2026-12-25.
RETIRED = (
    "gemini-2.0-flash", "gemini-2.5-flash", "gpt-4o", "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile", "qwen/qwen3.6-27b", "deepseek-chat", "deepseek-reasoner",
)


def test_table_names_no_retired_model():
    for key, row in model_table.TABLE.items():
        bare = row[2].split("/", 1)[-1] if row[2].startswith(("google/", "openai/")) else row[2]
        assert bare not in RETIRED and row[2] not in RETIRED, key
        assert row[4].startswith("https://"), key


def test_no_retired_model_is_written_at_a_call_site():
    for name in ("ai_engine.py", "idea_to_paper.py"):
        src = (ROOT / name).read_text(encoding="utf-8")
        for dead in RETIRED:
            assert f'"{dead}"' not in src and f"models/{dead}:" not in src, (name, dead)


def test_override_variable_wins_and_garbage_is_ignored():
    assert model_table.model_id("openai", {"OPENAI_MODEL": "gpt-6.2-sol"}) == "gpt-6.2-sol"
    assert model_table.model_id("openai", {"OPENAI_MODEL": "a b?"}) == "gpt-6-luna"


def _run(monkeypatch, key: str, reply: dict) -> list[tuple[str, dict, dict]]:
    calls: list[tuple[str, dict, dict]] = []

    def fake_post(url, headers, body, timeout=12):
        calls.append((url, headers, body))
        return reply

    monkeypatch.setattr(ai_engine, "load_env", lambda: {key: "k-test", "OPENVAULT_URL": "http://x.test"})
    monkeypatch.setattr(ai_engine, "_http_post", fake_post)
    monkeypatch.setattr(ai_engine, "_endpoint_reachable", lambda *a, **k: False)
    monkeypatch.setattr(ai_engine, "_lockdown_block", lambda: None)
    monkeypatch.setattr(ai_engine, "_chat_tool_defs", lambda task: [])
    monkeypatch.setattr(ai_engine, "_pii_for_cloud", lambda t: t)
    monkeypatch.setattr(ai_engine, "_engine_config", lambda: {})
    monkeypatch.setattr(ai_engine, "_routing_file", lambda: {})
    ai_engine._provider_cooldown.clear()
    ai_engine._standard_llm("hello")
    ai_engine._provider_cooldown.clear()
    return calls


def test_gpt6_gets_no_temperature_and_no_max_tokens(monkeypatch):
    calls = _run(monkeypatch, "OPENAI_API_KEY", {"choices": [{"message": {"content": "hi"}}]})
    body = calls[0][2]
    assert body["model"] == "gpt-6-luna"
    assert "temperature" not in body and "max_tokens" not in body
    assert body["max_completion_tokens"] > 0 and body["reasoning_effort"] == "none"


def test_gemini_key_travels_in_a_header_without_sampling_fields(monkeypatch):
    reply = {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}
    url, headers, body = _run(monkeypatch, "GOOGLE_API_KEY", reply)[0]
    assert "gemini-3.5-flash-lite:generateContent" in url and "k-test" not in url
    assert headers["x-goog-api-key"] == "k-test"
    assert "temperature" not in body["generationConfig"]


def test_claude_asks_for_low_effort_and_leaves_room_to_think(monkeypatch):
    calls = _run(monkeypatch, "ANTHROPIC_API_KEY", {"content": [{"type": "text", "text": "hi"}]})
    body = calls[0][2]
    assert body["model"] == "claude-sonnet-5-6"
    assert body["output_config"] == {"effort": "low"} and body["max_tokens"] >= 4096
    assert "temperature" not in body
