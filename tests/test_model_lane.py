"""Direct model lane: current DeepSeek ids, a bounded reasoner, named provider errors,
cascade order (EPIC-D13, MODEL-01..04).

Everything here runs against a stubbed HTTP layer: ``urllib.request.urlopen`` is replaced,
so no socket is opened, no provider is called and no real key is read. The keys below are
fabricated strings that exist only in this file. Cooldowns and env are reset per test.

What each group pins:
  * ids         - the DeepSeek id constants, their env override, thinking on/off, and that
                  the retired OpenRouter id is never requested
  * reasoner    - own bounded timeout; success; timeout / HTTP error / empty answer keep the
                  finished draft with a visible note and never raise; cooldown like any hop
  * errors      - 401/403, 402, 429 (+Retry-After), timeout, other -> a code and a plain
                  sentence naming the provider that was tried; no key material anywhere
  * order       - the request order the cascade really uses per task, openvault included,
                  and scripts/stress_model_routing.py knowing about openvault
"""
from __future__ import annotations

import copy
import email.message
import importlib.util
import io
import json
import os
import re
import socket
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import ai_engine  # noqa: E402

# Fabricated. Never real, never reused outside this file.
FAKE_DS_KEY = "sk-FAKEtest0000deepseek1111notreal2222"
FAKE_SEA_KEY = "FAKEsealion-key-0000-not-a-real-credential"
RETIRED_DEEPSEEK = {"deepseek-chat", "deepseek-reasoner"}
RETIRED_OPENROUTER = "google/gemini-2.0-flash-001"


# ---------------------------------------------------------------------------------------
# Stub HTTP layer
# ---------------------------------------------------------------------------------------
def http_error(status: int, body="", headers: dict | None = None) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    if not isinstance(body, (str, bytes)):
        body = json.dumps(body)
    data = body.encode() if isinstance(body, str) else body
    return urllib.error.HTTPError("https://stub.invalid/x", status, "stub", hdrs, io.BytesIO(data))


def ok(text: str, reasoning: str = "") -> dict:
    msg = {"content": text}
    if reasoning:
        msg["reasoning_content"] = reasoning
    return {"choices": [{"message": msg}]}


class _Resp:
    def __init__(self, payload: dict):
        self._b = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Net:
    """Stand-in for urllib.request.urlopen.

    ``route(substr, *behaviours)``: a request whose URL contains ``substr`` takes the next
    behaviour (the last one repeats). A behaviour is a payload dict (success), an exception
    (raised), or a zero-arg callable returning either (use it for HTTPError, whose body can
    only be read once). A request matching no route fails like an unreachable host.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.routes: list[tuple[str, list]] = []

    def route(self, substr: str, *behaviours) -> None:
        self.routes.append((substr, list(behaviours)))

    def calls_to(self, substr: str) -> list[dict]:
        return [c for c in self.calls if substr in c["url"]]

    def __call__(self, req, timeout=None):
        body = json.loads(req.data.decode()) if req.data else {}
        self.calls.append(
            {"url": req.full_url, "body": body, "timeout": timeout, "headers": dict(req.header_items())}
        )
        for sub, behaviours in self.routes:
            if sub in req.full_url:
                b = behaviours.pop(0) if len(behaviours) > 1 else behaviours[0]
                if callable(b):
                    b = b()
                if isinstance(b, BaseException):
                    raise b
                return _Resp(b)
        raise urllib.error.URLError("stub: no route for " + req.full_url)


class Lane:
    def __init__(self, env: dict, net: Net, notes: list):
        self.env, self.net, self.notes = env, net, notes


def _reset_cooldowns() -> None:
    ai_engine._provider_cooldown.clear()
    getattr(ai_engine, "_provider_last_fail", {}).clear()
    ai_engine._LAST_DEGRADATION.clear()


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    """Belt and braces: the urlopen stub is the only HTTP layer; a real connect is a bug."""

    def boom(self, *a, **k):
        raise AssertionError("test opened a real socket")

    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket.socket, "connect_ex", boom)


@pytest.fixture()
def lane(monkeypatch):
    env: dict[str, str] = {"OPENVAULT_URL": "http://openvault.test"}
    net = Net()
    notes: list[dict] = []
    monkeypatch.setattr(ai_engine, "load_env", lambda: dict(env))
    monkeypatch.setattr(ai_engine, "_lockdown_block", lambda: None)
    monkeypatch.setattr(ai_engine, "_engine_config", lambda: {})
    monkeypatch.setattr(ai_engine, "_routing_file", lambda: {})
    monkeypatch.setattr(ai_engine, "_endpoint_reachable", lambda *a, **k: False)
    monkeypatch.setattr(ai_engine, "_chat_tool_defs", lambda task: [])
    monkeypatch.setattr(ai_engine, "_pii_for_cloud", lambda text: text)
    for name in (
        "AIRGPT_DEEPSEEK_CHAT_MODEL",
        "AIRGPT_DEEPSEEK_REASONER_MODEL",
        "AIRGPT_OPENROUTER_GEMINI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    import crashlog

    monkeypatch.setattr(crashlog, "note", lambda *a, **k: notes.append({"a": a, "k": k}))
    monkeypatch.setattr(urllib.request, "urlopen", net)
    _reset_cooldowns()
    yield Lane(env, net, notes)
    _reset_cooldowns()


@pytest.fixture()
def chat(lane, monkeypatch):
    """chat_text_stream with everything except the model lane stubbed out."""
    effects: list[dict] = []
    monkeypatch.setattr(
        ai_engine, "_prepare_text_chat", lambda q, mode, **k: ("PROMPT " + q, "general", False, {})
    )
    monkeypatch.setattr(ai_engine, "load_skill_pack", lambda mode: "")
    monkeypatch.setattr(ai_engine, "route_request", lambda *a, **k: {"complexity": "high"})
    monkeypatch.setattr(ai_engine, "_wants_web", lambda q: False)
    monkeypatch.setattr(ai_engine, "_finish_chat_side_effects", lambda **k: effects.append(k))
    lane.effects = effects
    return lane


def run_chat(question: str = "What sets a PLL loop bandwidth?", **kw) -> list[dict]:
    return list(ai_engine.chat_text_stream(question, **kw))


def finished(events: list[dict]) -> dict:
    assert events, "no events"
    assert events[-1]["type"] == "done", events[-1]
    return events[-1]


def stub_draft(monkeypatch, text="THE FINISHED DRAFT", model="groq-70b"):
    monkeypatch.setattr(ai_engine, "_standard_llm", lambda p, s="", **k: (text, model))


def set_ds(lane) -> None:
    lane.env["DEEPSEEK_API_KEY"] = FAKE_DS_KEY


# ---------------------------------------------------------------------------------------
# MODEL-01: ids come from constants, overridable, and are the live ones
# ---------------------------------------------------------------------------------------
def test_deepseek_id_constants_are_the_live_ids_not_the_retired_ones():
    for const in (ai_engine.DEEPSEEK_CHAT_MODEL, ai_engine.DEEPSEEK_REASONER_MODEL):
        assert const not in RETIRED_DEEPSEEK
    # DeepSeek's Models & Pricing page, checked 2026-10-06: deepseek-flash / deepseek-v4-pro.
    assert ai_engine.DEEPSEEK_CHAT_MODEL == "deepseek-flash"
    assert ai_engine.DEEPSEEK_REASONER_MODEL == "deepseek-flash"


def test_chat_hop_sends_the_constant_with_thinking_off(lane):
    set_ds(lane)
    lane.net.route("api.deepseek.com", ok("hello there"))
    text, label = ai_engine._standard_llm("hi")
    (call,) = lane.net.calls_to("api.deepseek.com")
    assert call["body"]["model"] not in RETIRED_DEEPSEEK
    assert text == "hello there"
    assert call["body"]["model"] == ai_engine.DEEPSEEK_CHAT_MODEL
    assert label == ai_engine.DEEPSEEK_CHAT_MODEL  # the label shown is the id sent
    # Thinking is on by default for the live ids; the plain chat hop must switch it off.
    assert call["body"]["thinking"] == {"type": "disabled"}
    assert call["url"] == ai_engine.DEEPSEEK_CHAT_URL


@pytest.mark.parametrize("where", ["env_local", "process_env"])
def test_chat_id_env_override(lane, monkeypatch, where):
    set_ds(lane)
    if where == "env_local":
        lane.env["AIRGPT_DEEPSEEK_CHAT_MODEL"] = "deepseek-v4-pro"
    else:
        monkeypatch.setenv("AIRGPT_DEEPSEEK_CHAT_MODEL", "deepseek-v4-pro")
    lane.net.route("api.deepseek.com", ok("hello"))
    _, label = ai_engine._standard_llm("hi")
    (call,) = lane.net.calls_to("api.deepseek.com")
    assert call["body"]["model"] == "deepseek-v4-pro"
    assert label == "deepseek-v4-pro"


@pytest.mark.parametrize(
    "junk",
    ["bad id; rm -rf", "x" * 200, "has space", "../../etc", " "],
    ids=["shell", "too-long", "space", "path", "blank"],
)
def test_implausible_id_override_is_ignored(lane, junk):
    set_ds(lane)
    lane.env["AIRGPT_DEEPSEEK_CHAT_MODEL"] = junk
    lane.net.route("api.deepseek.com", ok("hello"))
    _, label = ai_engine._standard_llm("hi")
    assert label == ai_engine.DEEPSEEK_CHAT_MODEL


def test_reasoner_sends_the_constant_with_thinking_on(lane):
    set_ds(lane)
    lane.net.route("api.deepseek.com", ok("final answer", "because of physics"))
    text, model, reasoning = ai_engine._reasoning_llm("why?", "sys")
    (call,) = lane.net.calls_to("api.deepseek.com")
    assert call["body"]["model"] not in RETIRED_DEEPSEEK
    assert (text, reasoning) == ("final answer", "because of physics")
    assert call["body"]["model"] == ai_engine.DEEPSEEK_REASONER_MODEL
    assert model == ai_engine.DEEPSEEK_REASONER_MODEL
    # No separate reasoner id: thinking is a request parameter.
    assert call["body"]["thinking"] == {"type": "enabled"}
    assert call["body"]["reasoning_effort"] == "high"


def test_reasoner_id_env_override(lane):
    set_ds(lane)
    lane.env["AIRGPT_DEEPSEEK_REASONER_MODEL"] = "deepseek-v4-pro"
    lane.net.route("api.deepseek.com", ok("final", "thought"))
    _, model, _ = ai_engine._reasoning_llm("why?")
    assert model == "deepseek-v4-pro"
    assert lane.net.calls_to("api.deepseek.com")[0]["body"]["model"] == "deepseek-v4-pro"


def test_retired_openrouter_id_is_never_requested(lane):
    lane.env["OPENROUTER_API_KEY"] = "or-FAKE-0000-not-real"
    lane.net.route("openrouter.ai", lambda: http_error(404, {"error": {"message": "No endpoints"}}))
    with pytest.raises(RuntimeError):
        ai_engine._standard_llm("hi")
    cascade_ids = [c["body"]["model"] for c in lane.net.calls_to("openrouter.ai")]
    assert cascade_ids, "the OpenRouter hop never ran"
    assert RETIRED_OPENROUTER not in cascade_ids

    # The vision lane kept the retired id after the cascade dropped it.
    lane.net.calls.clear()
    with pytest.raises(RuntimeError):
        ai_engine._vision_llm("AAAA", "image/png", "describe", "system")
    vision_ids = [c["body"]["model"] for c in lane.net.calls_to("openrouter.ai")]
    assert vision_ids, "the OpenRouter vision hop never ran"
    assert RETIRED_OPENROUTER not in vision_ids
    assert vision_ids[0] == ai_engine.OPENROUTER_GEMINI_MODEL
    assert cascade_ids[-1] == ai_engine.OPENROUTER_GEMINI_MODEL  # one constant, both lanes


def test_openrouter_id_env_override_reaches_both_lanes(lane):
    lane.env["OPENROUTER_API_KEY"] = "or-FAKE-0000-not-real"
    lane.env["AIRGPT_OPENROUTER_GEMINI_MODEL"] = "google/gemini-9.9-flash"
    lane.net.route("openrouter.ai", lambda: http_error(404, "gone"))
    with pytest.raises(RuntimeError):
        ai_engine._standard_llm("hi")
    with pytest.raises(RuntimeError):
        ai_engine._vision_llm("AAAA", "image/png", "describe", "system")
    ids = [c["body"]["model"] for c in lane.net.calls_to("openrouter.ai")]
    assert ids.count("google/gemini-9.9-flash") == 2


# ---------------------------------------------------------------------------------------
# MODEL-02: the reasoner is bounded, and a failure keeps the finished draft
# ---------------------------------------------------------------------------------------
def test_reasoner_has_its_own_bounded_timeout(lane):
    set_ds(lane)
    lane.net.route("api.deepseek.com", ok("final", "thought"))
    ai_engine._reasoning_llm("why?")
    (call,) = lane.net.calls_to("api.deepseek.com")
    # Not _http_post's 12 s default (too short to think), and not unbounded.
    assert 12 < call["timeout"] <= 120
    assert call["timeout"] == ai_engine.REASONER_TIMEOUT_S


def test_dual_brain_success_returns_the_reasoned_answer(chat, monkeypatch):
    set_ds(chat)
    stub_draft(monkeypatch)
    chat.net.route("api.deepseek.com", ok("VERIFIED ANSWER", "step by step"))
    events = run_chat(model_tier="max")
    done = finished(events)
    assert not [e for e in events if e["type"] == "error"]
    assert done["analysis"] == "VERIFIED ANSWER"
    assert done["model"].startswith("dual:groq-70b+")
    assert done["model"].endswith("+" + ai_engine.DEEPSEEK_REASONER_MODEL)
    assert done["dual_brain"] is True
    assert done["reasoning"] == "step by step"
    assert "reasoner_skipped" not in done
    assert not any(k.startswith("deepseek") for k in ai_engine._provider_cooldown)


@pytest.mark.parametrize("thinking", [True, False])
def test_reasoner_timeout_keeps_the_draft_and_says_so(chat, monkeypatch, thinking):
    set_ds(chat)
    stub_draft(monkeypatch)
    chat.net.route("api.deepseek.com", TimeoutError("The read operation timed out"))
    events = run_chat(model_tier="max", thinking=thinking)  # must not raise
    done = finished(events)
    assert not [e for e in events if e["type"] == "error"]
    assert done["analysis"].startswith("THE FINISHED DRAFT")
    assert "Reasoning pass skipped" in done["analysis"]  # visible even with thinking off
    assert "timed out" in done["analysis"]
    assert done["model"] == "groq-70b"
    assert done["dual_brain"] is False
    # Streamed to the reader too, not only stored.
    streamed = "".join(e["text"] for e in events if e["type"] == "token")
    assert streamed == done["analysis"]
    # Marked failed on the cooldown every other hop uses.
    assert any(k.startswith("deepseek") for k in ai_engine._provider_cooldown)
    # What gets filed as the answer is the draft, not the note.
    assert chat.effects[-1]["answer"] == "THE FINISHED DRAFT"


@pytest.mark.parametrize(
    ("status", "headers", "phrase"),
    [
        (401, {}, "API key invalid or missing"),
        (402, {}, "out of credit"),
        (429, {"Retry-After": "7"}, "retry in 7s"),
        (500, {}, "HTTP 500"),
    ],
)
def test_reasoner_http_error_keeps_the_draft(chat, monkeypatch, status, headers, phrase):
    set_ds(chat)
    stub_draft(monkeypatch)
    chat.net.route("api.deepseek.com", lambda: http_error(status, {"error": {"message": "nope"}}, headers))
    done = finished(run_chat(model_tier="max"))
    assert done["analysis"].startswith("THE FINISHED DRAFT")
    assert "Reasoning pass skipped" in done["analysis"]
    assert phrase in done["analysis"]
    assert done["reasoner_skipped"].startswith("Reasoning pass skipped")
    assert any(k.startswith("deepseek") for k in ai_engine._provider_cooldown)


def test_reasoner_empty_answer_keeps_the_draft(chat, monkeypatch):
    set_ds(chat)
    stub_draft(monkeypatch)
    chat.net.route("api.deepseek.com", ok("", "all the budget went on thinking"))
    done = finished(run_chat(model_tier="max"))
    assert done["analysis"].startswith("THE FINISHED DRAFT")
    assert "empty response" in done["analysis"]


def test_reasoner_cooldown_spares_the_next_turn_another_timeout(chat, monkeypatch):
    set_ds(chat)
    stub_draft(monkeypatch)
    chat.net.route("api.deepseek.com", TimeoutError("timed out"))
    finished(run_chat(model_tier="max"))
    assert len(chat.net.calls_to("api.deepseek.com")) == 1
    second = finished(run_chat(model_tier="max"))
    assert len(chat.net.calls_to("api.deepseek.com")) == 1  # hop is cooling down: not called
    assert second["analysis"].startswith("THE FINISHED DRAFT")
    assert "Reasoning pass skipped" in second["analysis"]
    # The note keeps the real cause and says how long the hop is resting.
    assert "timed out" in second["analysis"]
    assert re.search(r"cooling down for \d+:\d{2}", second["analysis"])


def test_reasoner_failure_raises_a_classified_error_and_cools_the_hop(lane):
    set_ds(lane)
    lane.net.route("api.deepseek.com", lambda: http_error(429, "slow down", {"Retry-After": "3"}))
    with pytest.raises(Exception) as ei:
        ai_engine._reasoning_llm("why?")
    assert not isinstance(ei.value, urllib.error.HTTPError)  # callers never see the raw one
    assert ei.value.info["code"] == "rate_limit"
    (label,) = [k for k in ai_engine._provider_cooldown if k.startswith("deepseek")]
    left = ai_engine._provider_cooldown[label] - time.monotonic()
    assert 0 < left <= 4  # Retry-After honoured, not the 180 s throttle floor


# --- the reasoner has a WALL-CLOCK deadline, not just a per-read idle timeout ----------
# DeepSeek keeps the socket warm with keep-alive lines while it thinks, so urllib's idle
# timeout alone never fires. The blocking stub below stands in for that slow trickle: it
# holds the request open until the test releases it.
class Blocker:
    def __init__(self, outcome):
        self.release = threading.Event()
        self.outcome = outcome  # payload dict, exception, or zero-arg callable returning one

    def __call__(self):
        self.release.wait(3)  # a safety net only: the tests release it themselves
        return self.outcome() if callable(self.outcome) else self.outcome


def reasoner_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "airgpt-reasoner" and t.is_alive()]


def join_reasoner_threads() -> None:
    for t in reasoner_threads():
        t.join(3)


@pytest.fixture()
def thread_errors(monkeypatch):
    errs: list = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errs.append(args))
    return errs


LATE_OUTCOMES = {
    "answer": lambda: ok("LATE ANSWER", "late thought"),
    "http-500": lambda: http_error(500, {"error": {"message": f"late failure {FAKE_DS_KEY}"}}),
    "timeout": lambda: TimeoutError("late timeout"),
}


@pytest.mark.parametrize("late", sorted(LATE_OUTCOMES))
def test_reasoner_deadline_keeps_the_draft_and_a_late_worker_changes_nothing(
    chat, monkeypatch, thread_errors, late
):
    set_ds(chat)
    stub_draft(monkeypatch)
    monkeypatch.setattr(ai_engine, "REASONER_DEADLINE_S", 0.2)
    blocker = Blocker(LATE_OUTCOMES[late])
    chat.net.route("api.deepseek.com", blocker)
    try:
        t0 = time.monotonic()
        events = run_chat(model_tier="max")  # must not raise
        elapsed = time.monotonic() - t0
        done = finished(events)
        assert elapsed < 2.0
        assert not [e for e in events if e["type"] == "error"]
        assert done["analysis"].startswith("THE FINISHED DRAFT")
        assert "Reasoning pass skipped" in done["analysis"]  # visible note
        assert "timed out" in done["analysis"]
        assert done["model"] == "groq-70b" and done["dual_brain"] is False
        assert any(k.startswith("deepseek") for k in ai_engine._provider_cooldown)  # cooled
        assert reasoner_threads()  # the abandoned worker is still blocked

        before = (
            copy.deepcopy(events),
            dict(ai_engine._provider_cooldown),
            copy.deepcopy(getattr(ai_engine, "_provider_last_fail", {})),
            len(chat.notes),
            len(chat.effects),
        )
        blocker.release.set()
        join_reasoner_threads()
        assert not reasoner_threads()  # the worker really did finish

        # Its late result / exception was dropped: nothing raised, nothing changed, no
        # cooldown reset or extended, nothing new logged, no key anywhere.
        assert thread_errors == []
        after = (
            events,
            dict(ai_engine._provider_cooldown),
            getattr(ai_engine, "_provider_last_fail", {}),
            len(chat.notes),
            len(chat.effects),
        )
        assert after == before
        assert "LATE ANSWER" not in json.dumps(events)
        assert _leaks(json.dumps(chat.notes, default=str) + json.dumps(events), [FAKE_DS_KEY]) == []
    finally:
        blocker.release.set()


def test_reasoning_llm_raises_a_classified_timeout_at_the_deadline(lane, monkeypatch, thread_errors):
    set_ds(lane)
    monkeypatch.setattr(ai_engine, "REASONER_DEADLINE_S", 0.2)
    blocker = Blocker(ok("late", "late"))
    lane.net.route("api.deepseek.com", blocker)
    try:
        t0 = time.monotonic()
        with pytest.raises(Exception) as ei:
            ai_engine._reasoning_llm("why?")
        assert time.monotonic() - t0 < 2.0
        assert ei.value.info["code"] == "timeout"
        assert "timed out" in ei.value.info["message"]
        (label,) = [k for k in ai_engine._provider_cooldown if k.startswith("deepseek")]
        stamp = ai_engine._provider_cooldown[label]
        blocker.release.set()
        join_reasoner_threads()
        assert ai_engine._provider_cooldown[label] == stamp  # late finish does not touch it
        assert thread_errors == []
    finally:
        blocker.release.set()


def test_reasoner_that_answers_before_the_deadline_is_unchanged(chat, monkeypatch, thread_errors):
    set_ds(chat)
    stub_draft(monkeypatch)
    monkeypatch.setattr(ai_engine, "REASONER_DEADLINE_S", 5.0)

    def slow_but_in_time():
        time.sleep(0.15)
        return ok("VERIFIED ANSWER", "step by step")

    chat.net.route("api.deepseek.com", slow_but_in_time)
    done = finished(run_chat(model_tier="max"))
    assert done["analysis"] == "VERIFIED ANSWER"
    assert done["model"].startswith("dual:groq-70b+") and done["dual_brain"] is True
    assert done["reasoning"] == "step by step"
    assert "reasoner_skipped" not in done
    assert not any(k.startswith("deepseek") for k in ai_engine._provider_cooldown)
    join_reasoner_threads()
    assert not reasoner_threads() and thread_errors == []


def test_reasoner_error_before_the_deadline_still_surfaces_as_its_own_class(lane, monkeypatch):
    set_ds(lane)
    monkeypatch.setattr(ai_engine, "REASONER_DEADLINE_S", 5.0)
    lane.net.route("api.deepseek.com", lambda: http_error(402, "empty"))
    with pytest.raises(Exception) as ei:
        ai_engine._reasoning_llm("why?")
    assert ei.value.info["code"] == "credit"  # not flattened into "timeout" by the worker


def test_deadline_applies_to_the_followup_reasoner_site_too(lane, monkeypatch, thread_errors):
    set_ds(lane)
    monkeypatch.setattr(ai_engine, "REASONER_DEADLINE_S", 0.2)
    blocker = Blocker(ok("late", "late"))
    lane.net.route("api.deepseek.com", blocker)
    monkeypatch.setitem(
        sys.modules,
        "cortex_client",
        types.SimpleNamespace(gate_user_text=lambda q, **k: {"ok": True, "text": q, "classify": {}}),
    )
    monkeypatch.setattr(ai_engine, "retrieve_vault_snippets", lambda *a, **k: "")
    monkeypatch.setattr(ai_engine, "web_search_snippets", lambda *a, **k: "")
    monkeypatch.setattr(
        ai_engine, "route_request", lambda *a, **k: {"complexity": "high", "needs_web": False}
    )
    monkeypatch.setattr(ai_engine, "_standard_llm", lambda p, s="", **k: ("STANDARD ANSWER", "groq-70b"))
    try:
        t0 = time.monotonic()
        out = ai_engine.analyze_image(
            b"", mode="engineering", user_question="Why is jitter bounded?",
            vision_cache="cached notes", depth="deep",
        )
        assert time.monotonic() - t0 < 2.0
        assert "STANDARD ANSWER" in out["analysis"] and "reasoner-skipped" in out["chain_steps"]
    finally:
        blocker.release.set()
        join_reasoner_threads()
    assert thread_errors == []


def test_reasoner_deadline_env_override_and_sanity(lane, monkeypatch):
    assert ai_engine.REASONER_DEADLINE_S == 90
    assert ai_engine._reasoner_deadline({}) == 90.0
    assert ai_engine._reasoner_deadline({"AIRGPT_REASONER_DEADLINE_S": "30"}) == 30.0
    assert ai_engine._reasoner_deadline({"AIRGPT_REASONER_DEADLINE_S": "600"}) == 600.0
    for junk in ("abc", "", "0", "-1", "nan", "inf", "1e999", "0.5", "601", "99999", "1;rm"):
        assert ai_engine._reasoner_deadline({"AIRGPT_REASONER_DEADLINE_S": junk}) == 90.0, junk
    monkeypatch.setenv("AIRGPT_REASONER_DEADLINE_S", "45")
    assert ai_engine._reasoner_deadline({}) == 45.0
    monkeypatch.setenv("AIRGPT_REASONER_DEADLINE_S", "garbage")
    assert ai_engine._reasoner_deadline({}) == 90.0


def test_reasoner_deadline_env_override_is_what_the_call_waits_for(lane, monkeypatch, thread_errors):
    set_ds(lane)
    lane.env["AIRGPT_REASONER_DEADLINE_S"] = "1"
    monkeypatch.setattr(ai_engine, "REASONER_DEADLINE_S", 90)  # the env value must win
    blocker = Blocker(ok("late", "late"))
    lane.net.route("api.deepseek.com", blocker)
    try:
        t0 = time.monotonic()
        with pytest.raises(Exception) as ei:
            ai_engine._reasoning_llm("why?")
        elapsed = time.monotonic() - t0
        assert 0.9 <= elapsed < 2.5
        assert ei.value.info["code"] == "timeout"
    finally:
        blocker.release.set()
        join_reasoner_threads()


def test_call_with_deadline_helper(thread_errors):
    assert ai_engine._call_with_deadline(lambda: 42, 2.0) == 42
    with pytest.raises(ValueError):  # fn's own exception comes through unchanged
        ai_engine._call_with_deadline(lambda: (_ for _ in ()).throw(ValueError("boom")), 2.0)

    gate = threading.Event()

    def late_failure():
        gate.wait(3)
        raise RuntimeError("late failure after the caller left")

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        ai_engine._call_with_deadline(late_failure, 0.2, name="airgpt-reasoner")
    assert time.monotonic() - t0 < 2.0
    gate.set()
    join_reasoner_threads()
    assert not reasoner_threads()
    assert thread_errors == []  # the late exception was swallowed, not printed or raised


def test_followup_reasoner_failure_falls_back_to_the_standard_cascade(lane, monkeypatch):
    set_ds(lane)
    lane.net.route("api.deepseek.com", TimeoutError("timed out"))
    monkeypatch.setitem(
        sys.modules,
        "cortex_client",
        types.SimpleNamespace(gate_user_text=lambda q, **k: {"ok": True, "text": q, "classify": {}}),
    )
    monkeypatch.setattr(ai_engine, "retrieve_vault_snippets", lambda *a, **k: "")
    monkeypatch.setattr(ai_engine, "web_search_snippets", lambda *a, **k: "")
    monkeypatch.setattr(
        ai_engine, "route_request", lambda *a, **k: {"complexity": "high", "needs_web": False}
    )
    monkeypatch.setattr(ai_engine, "_standard_llm", lambda p, s="", **k: ("STANDARD ANSWER", "groq-70b"))
    out = ai_engine.analyze_image(
        b"", mode="engineering", user_question="Why is jitter bounded?",
        vision_cache="cached notes", depth="deep",
    )
    assert "STANDARD ANSWER" in out["analysis"]
    assert out["model"] == "groq-70b"
    assert "reasoner-skipped" in out["chain_steps"]


def test_dual_brain_draft_failure_is_a_named_error_event_not_an_exception(chat):
    set_ds(chat)
    chat.net.route("api.deepseek.com", lambda: http_error(401, {"error": {"message": "Authentication Fails"}}))
    events = run_chat(model_tier="max")  # must not raise
    assert events[-1]["type"] == "error"
    assert "API key invalid or missing" in events[-1]["text"]


# ---------------------------------------------------------------------------------------
# MODEL-03: errors say what failed, name the provider that ran, leak nothing
# ---------------------------------------------------------------------------------------
CLASS_CASES = [
    # (id, how the call fails, expected code, text the user must see)
    ("401", lambda: http_error(401, {"error": {"message": "Authentication Fails"}}), "auth", "API key invalid or missing"),
    ("403", lambda: http_error(403, "forbidden"), "auth", "API key invalid or missing"),
    ("402", lambda: http_error(402, {"error": {"message": "Insufficient Balance"}}), "credit", "out of credit"),
    ("429", lambda: http_error(429, "slow down", {"Retry-After": "7"}), "rate_limit", "rate limited, retry in 7s"),
    ("timeout", lambda: TimeoutError("timed out"), "timeout", "timed out"),
    ("url-timeout", lambda: urllib.error.URLError(socket.timeout("timed out")), "timeout", "timed out"),
    ("500", lambda: http_error(500, {"error": {"message": "internal meltdown"}}), "other", "HTTP 500"),
]


@pytest.mark.parametrize(("exc_factory", "code", "phrase"), [c[1:] for c in CLASS_CASES], ids=[c[0] for c in CLASS_CASES])
def test_classifier_maps_each_failure_to_a_code_and_plain_message(exc_factory, code, phrase):
    info = ai_engine.classify_provider_error(exc_factory())
    assert info["code"] == code
    assert phrase in info["message"]
    assert info["code"] in ai_engine.PROVIDER_ERROR_CODES
    assert "(" not in info["message"] and ")" not in info["message"]  # callers wrap it as label(msg)


def test_classifier_accepts_status_and_body_without_an_exception():
    assert ai_engine.classify_provider_error(status=402)["code"] == "credit"
    assert ai_engine.classify_provider_error(status=401, body=b"{}")["code"] == "auth"
    info = ai_engine.classify_provider_error(status=429, headers={"retry-after": "12"})
    assert (info["code"], info["retry_after"]) == ("rate_limit", 12.0)
    assert "retry in 12s" in info["message"]


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (429, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}, "credit"),
        (400, {"error": {"message": "Your credit balance is too low to access the API"}}, "credit"),
        (400, {"error": {"message": "API key not valid. Please pass a valid API key."}}, "auth"),
        (400, {"error": {"message": "unrelated bad request"}}, "other"),
        (429, "plain old rate limit", "rate_limit"),
        (504, "gateway timeout", "timeout"),
    ],
)
def test_classifier_reads_the_body_when_the_status_alone_is_ambiguous(status, body, code):
    assert ai_engine.classify_provider_error(http_error(status, body))["code"] == code


def test_classifier_survives_unreadable_and_hostile_bodies():
    class Broken(urllib.error.HTTPError):
        def read(self, *a, **k):
            raise OSError("socket closed")

    hdrs = email.message.Message()
    info = ai_engine.classify_provider_error(Broken("https://x.invalid", 500, "boom", hdrs, None))
    assert info["code"] == "other" and info["status"] == 500
    for body in (b"\xff\xfe\x00binary", "<html><body>502 Bad Gateway</body></html>", "{not json", "x" * 100_000):
        got = ai_engine.classify_provider_error(http_error(500, body))
        assert got["code"] == "other"
        assert len(got["message"]) <= 160


def test_retry_after_forms():
    parse = ai_engine.classify_provider_error
    assert parse(status=429, headers={"Retry-After": "2"})["retry_after"] == 2.0
    assert parse(status=429, headers={"x-ratelimit-reset-tokens": "7.66s"})["retry_after"] == pytest.approx(7.66)
    assert parse(status=429, headers={"Retry-After": "garbage"})["retry_after"] is None
    assert parse(status=429)["retry_after"] is None
    assert "retry in" not in parse(status=429)["message"]


@pytest.mark.parametrize(("exc_factory", "code", "phrase"), [c[1:] for c in CLASS_CASES], ids=[c[0] for c in CLASS_CASES])
def test_user_sees_which_failure_and_which_provider(chat, exc_factory, code, phrase):
    set_ds(chat)
    chat.net.route("api.deepseek.com", exc_factory)
    events = run_chat(model_tier="basic")
    assert events[-1]["type"] == "error"
    text = events[-1]["text"]
    assert phrase in text
    assert ai_engine.DEEPSEEK_CHAT_MODEL in text  # the provider that was actually tried
    for never_tried in ("Groq", "Google", "OpenRouter"):
        assert never_tried not in text


def test_all_fail_message_names_only_the_hops_that_ran(chat):
    set_ds(chat)
    chat.env["SEA_LION_API_KEY"] = FAKE_SEA_KEY
    chat.net.route("api.deepseek.com", lambda: http_error(401, "no"))
    chat.net.route("api.sea-lion.ai", lambda: http_error(429, "slow", {"Retry-After": "5"}))
    text = run_chat(model_tier="basic")[-1]["text"]
    assert f"{ai_engine.DEEPSEEK_CHAT_MODEL}: API key invalid or missing" in text
    assert "sea-lion: rate limited, retry in 5s" in text
    for never_tried in ("Groq", "Google", "OpenRouter", "Groq/DeepSeek"):
        assert never_tried not in text


def test_all_fail_with_nothing_configured_says_nothing_could_be_tried(chat):
    text = run_chat(model_tier="basic")[-1]["text"]
    assert "Groq/DeepSeek" not in text
    assert "no provider could be tried" in text
    assert "no key" in text.lower()


def test_exception_carries_the_structured_attempts(lane):
    set_ds(lane)
    lane.env["SEA_LION_API_KEY"] = FAKE_SEA_KEY
    lane.net.route("api.deepseek.com", lambda: http_error(402, "empty"))
    lane.net.route("api.sea-lion.ai", TimeoutError("timed out"))
    with pytest.raises(RuntimeError) as ei:  # AllProvidersFailed stays a RuntimeError
        ai_engine._standard_llm("hi")
    exc = ei.value
    assert [(r["label"], r["code"]) for r in exc.ran] == [
        (ai_engine.DEEPSEEK_CHAT_MODEL, "credit"),
        ("sea-lion", "timeout"),
    ]
    assert str(exc).startswith("No text LLM available (")
    assert not any("deepseek" in s.lower() for s in exc.skipped)


def test_failure_cooldowns_follow_the_class(lane):
    set_ds(lane)
    lane.net.route("api.deepseek.com", lambda: http_error(429, "slow", {"Retry-After": "3"}))
    with pytest.raises(RuntimeError):
        ai_engine._standard_llm("hi")
    left = ai_engine._provider_cooldown[ai_engine.DEEPSEEK_CHAT_MODEL] - time.monotonic()
    assert 0 < left <= 4  # the server said 3 s: not inflated to the 180 s floor

    ai_engine._provider_cooldown.clear()
    lane.net.routes.clear()
    lane.net.route("api.deepseek.com", lambda: http_error(401, "bad key"))
    with pytest.raises(RuntimeError):
        ai_engine._standard_llm("hi")
    left = ai_engine._provider_cooldown[ai_engine.DEEPSEEK_CHAT_MODEL] - time.monotonic()
    assert left > 170  # a bad key does not fix itself: cool long even though the text has no "401"


def test_fallback_note_carries_the_plain_reason(lane):
    set_ds(lane)
    lane.env["SEA_LION_API_KEY"] = FAKE_SEA_KEY
    lane.net.route("api.deepseek.com", lambda: http_error(402, "empty"))
    lane.net.route("api.sea-lion.ai", ok("from the last rung"))
    text, label = ai_engine._standard_llm("hi")
    assert (text, label) == ("from the last rung", "sea-lion")
    skipped = ai_engine.last_degradation()["skipped"]
    assert f"{ai_engine.DEEPSEEK_CHAT_MODEL}(out of credit, top up the account, HTTP 402)" in skipped


# --- hostile Retry-After values: never raise, never a nonsense cooldown -----------------
# (header value, expected retry_after). +inf and absurd values clamp to one hour;
# negative, NaN, HTTP-date and garbage are no hint at all.
RETRY_AFTER_CASES = [
    ("inf", 3600.0), ("+inf", 3600.0), ("1e999", 3600.0), ("9" * 400, 3600.0),
    ("99999999999", 3600.0), ("1h", 3600.0), ("7200", 3600.0),
    ("-inf", None), ("nan", None), ("-5", None),
    ("Wed, 21 Oct 2026 07:28:00 GMT", None), ("garbage", None), ("1.2.3s", None),
    ("..s", None), ("", None), ("2 minutes", None),
    ("0", 0.0), ("-0", 0.0), ("500ms", 0.5), ("2m59.56s", 179.56), ("7.66s", 7.66), ("2", 2.0),
]
RETRY_AFTER_IDS = [repr(v)[:24] for v, _ in RETRY_AFTER_CASES]


@pytest.mark.parametrize(("value", "expected"), RETRY_AFTER_CASES, ids=RETRY_AFTER_IDS)
def test_retry_after_parser_is_total_and_clamped(value, expected):
    got = ai_engine._retry_after_from_headers({"Retry-After": value})
    if expected is None:
        assert got is None
    else:
        assert got == pytest.approx(expected)
        assert 0.0 <= got <= 3600.0
    # Same rule for the rate-limit-reset fallback headers.
    assert ai_engine._retry_after_from_headers({"x-ratelimit-reset-tokens": value}) == got


@pytest.mark.parametrize(("value", "expected"), RETRY_AFTER_CASES, ids=RETRY_AFTER_IDS)
def test_classifier_returns_for_hostile_retry_after(value, expected):
    info = ai_engine.classify_provider_error(http_error(429, "slow down", {"Retry-After": value}))
    assert info["code"] == "rate_limit"
    assert info["retry_after"] == (pytest.approx(expected) if expected is not None else None)
    assert isinstance(info["message"], str) and info["message"]
    if expected == 3600.0:
        assert "retry in 60m" in info["message"]


@pytest.mark.parametrize(
    "value",
    [float("inf"), float("-inf"), float("nan"), -5, 0, 1e999, 10**400, "7", None, "x", 7.2, 119, 121],
    ids=lambda v: repr(v)[:20],
)
def test_fmt_wait_is_total(value):
    assert re.fullmatch(r"\d+[sm]", ai_engine._fmt_wait(value))


@pytest.mark.parametrize(("value", "expected"), RETRY_AFTER_CASES, ids=RETRY_AFTER_IDS)
def test_hostile_retry_after_does_not_abort_the_cascade(lane, value, expected):
    set_ds(lane)
    lane.env["SEA_LION_API_KEY"] = FAKE_SEA_KEY
    lane.net.route("api.deepseek.com", lambda: http_error(429, "slow down", {"Retry-After": value}))
    lane.net.route("api.sea-lion.ai", ok("from the next hop"))
    # Must not raise (an OverflowError out of the classifier used to escape the hop's
    # except block and kill every later hop), and the next hop must answer.
    assert ai_engine._standard_llm("hi") == ("from the next hop", "sea-lion")
    assert lane.net.calls_to("api.sea-lion.ai")
    left = ai_engine._provider_cooldown[ai_engine.DEEPSEEK_CHAT_MODEL] - time.monotonic()
    assert 0.5 < left <= 3600.5  # never zero, never longer than the clamp


def test_a_classifier_bug_cannot_abort_the_cascade(lane, monkeypatch):
    set_ds(lane)
    lane.env["SEA_LION_API_KEY"] = FAKE_SEA_KEY
    lane.net.route("api.deepseek.com", lambda: http_error(500, "boom"))
    lane.net.route("api.sea-lion.ai", ok("from the next hop"))

    def broken(*a, **k):
        raise ValueError("classifier exploded")

    monkeypatch.setattr(ai_engine, "classify_provider_error", broken)
    assert ai_engine._standard_llm("hi") == ("from the next hop", "sea-lion")


# --- a cooling hop keeps its real cause -------------------------------------------------
def test_cooling_hop_keeps_its_real_cause_on_the_next_turn(chat):
    set_ds(chat)
    chat.net.route(
        "api.deepseek.com",
        lambda: http_error(401, {"error": {"message": f"Authentication Fails {FAKE_DS_KEY}"}}),
    )
    first = run_chat(model_tier="basic")[-1]["text"]
    assert "API key invalid or missing" in first
    second = run_chat(model_tier="basic")[-1]["text"]
    assert len(chat.net.calls_to("api.deepseek.com")) == 1  # turn 2 never called it
    # Not "(cooldown)" with the cause lost: the cause, the hop, and the time left.
    assert "API key invalid or missing" in second
    assert f"{ai_engine.DEEPSEEK_CHAT_MODEL}: API key invalid or missing" in second
    assert re.search(r"cooling down for [23]:\d{2}", second), second  # 180 s floor
    assert "(cooldown)" not in second
    assert _leaks(second, [FAKE_DS_KEY]) == []


def test_cooling_cause_sits_beside_a_hop_that_did_run(chat):
    set_ds(chat)
    chat.net.route("api.deepseek.com", lambda: http_error(402, "empty"))
    run_chat(model_tier="basic")  # turn 1: deepseek goes out of credit and cools
    chat.env["SEA_LION_API_KEY"] = FAKE_SEA_KEY
    chat.net.route("api.sea-lion.ai", lambda: http_error(429, "slow", {"Retry-After": "5"}))
    text = run_chat(model_tier="basic")[-1]["text"]
    assert "sea-lion: rate limited, retry in 5s" in text
    assert f"{ai_engine.DEEPSEEK_CHAT_MODEL}: out of credit" in text
    assert "cooling down for" in text


def test_exception_carries_structured_cooling_hops(lane):
    set_ds(lane)
    lane.net.route("api.deepseek.com", lambda: http_error(401, "bad key"))
    with pytest.raises(RuntimeError):
        ai_engine._standard_llm("hi")
    with pytest.raises(RuntimeError) as ei:
        ai_engine._standard_llm("hi")
    (cool,) = ei.value.cooling
    assert (cool["label"], cool["code"]) == (ai_engine.DEEPSEEK_CHAT_MODEL, "auth")
    assert "API key invalid or missing" in cool["message"]
    assert 170 < cool["remaining"] <= 181
    assert not ei.value.ran
    assert not any("cooling" in s for s in ei.value.skipped)  # not double-listed


@pytest.mark.parametrize(
    ("env_key", "host", "label"),
    [
        ("GOOGLE_API_KEY", "generativelanguage.googleapis.com", "google"),
        ("ANTHROPIC_API_KEY", "api.anthropic.com", "anthropic"),
        ("OPENAI_API_KEY", "api.openai.com", "openai"),
    ],
)
def test_cooling_cause_survives_at_every_skip_site(chat, env_key, host, label):
    chat.env[env_key] = "fake-credential-0000-not-real-" + label
    chat.net.route(host, lambda: http_error(402, {"error": {"message": "Insufficient Balance"}}))
    run_chat(model_tier="basic")
    text = run_chat(model_tier="basic")[-1]["text"]
    assert len(chat.net.calls_to(host)) == 1
    assert f"{label}: out of credit" in text
    assert "cooling down for" in text


def test_stored_cooling_cause_is_redacted(lane):
    ai_engine._provider_mark_fail("probe", f"boom {FAKE_DS_KEY} Bearer {FAKE_DS_KEY}", code="other")
    info = ai_engine._provider_cooling_info("probe")
    assert info and info["code"] == "other"
    assert _leaks(info["message"], [FAKE_DS_KEY]) == []
    assert ai_engine._provider_cooling_info("never-failed") is None


def test_countdown_format_is_total():
    assert ai_engine._fmt_countdown(161) == "2:41"
    assert ai_engine._fmt_countdown(0.2) == "0:01"
    for odd in (float("nan"), float("inf"), -3, None, "x"):
        assert re.fullmatch(r"\d+:\d{2}", ai_engine._fmt_countdown(odd))


# --- no key material, anywhere ---------------------------------------------------------
UNKNOWN_SHAPED_KEYS = [
    "sk-or-v1-" + "ab12cd34" * 8,
    "gsk_" + "Zy9XwVu8" * 5,
    "AIza" + "SyD-9tN0example1234567890abcdefg",
    "0123456789abcdef" * 3,
]


def _leaks(blob: str, secrets: list[str]) -> list[str]:
    bad = []
    for sec in secrets:
        # The whole key, and a middle slice (what a naive truncation or `[:120]` leaves).
        for frag in (sec, sec[len(sec) // 2 - 4 : len(sec) // 2 + 6]):
            if frag and frag in blob:
                bad.append(frag)
    return bad


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502])
def test_no_key_material_in_any_message(chat, status):
    set_ds(chat)
    secrets = [FAKE_DS_KEY, *UNKNOWN_SHAPED_KEYS]
    echoed = (
        f"upstream error for api_key={FAKE_DS_KEY} url=https://x.invalid/v1?key={FAKE_DS_KEY} "
        f"Authorization: Bearer {FAKE_DS_KEY} also {' and '.join(UNKNOWN_SHAPED_KEYS)}"
    )
    chat.net.route("api.deepseek.com", lambda: http_error(status, {"error": {"message": echoed}}))
    events = run_chat(model_tier="basic")
    user_text = events[-1]["text"]

    with pytest.raises(RuntimeError) as ei:
        ai_engine._standard_llm("hi")
    exc = ei.value
    blobs = [
        user_text,
        str(exc),
        exc.user_message(),
        json.dumps(exc.ran),
        json.dumps(exc.skipped),
        json.dumps(ai_engine.last_degradation()),
        json.dumps(list(ai_engine._provider_cooldown)),
        json.dumps(chat.notes, default=str),  # what crashlog.note was handed
    ]
    for blob in blobs:
        assert _leaks(blob, secrets) == [], blob
    if status == 500:
        # Not vacuous: the body WAS read and surfaced, just scrubbed.
        assert "upstream error" in user_text and "[redacted]" in user_text


def test_no_key_material_when_the_exception_text_itself_carries_it(chat):
    set_ds(chat)
    chat.net.route(
        "api.deepseek.com",
        RuntimeError(f"connect failed for https://api.deepseek.com/v1?key={FAKE_DS_KEY} Bearer {FAKE_DS_KEY}"),
    )
    text = run_chat(model_tier="basic")[-1]["text"]
    assert _leaks(text, [FAKE_DS_KEY]) == []
    assert "connect failed" in text
    assert _leaks(json.dumps(chat.notes, default=str), [FAKE_DS_KEY]) == []


def test_chat_failure_text_redacts_arbitrary_exceptions():
    text = ai_engine._chat_failure_text(RuntimeError(f"weird {FAKE_DS_KEY} {UNKNOWN_SHAPED_KEYS[0]}"))
    assert text.startswith("Model failed")
    assert _leaks(text, [FAKE_DS_KEY, UNKNOWN_SHAPED_KEYS[0]]) == []


def test_redactor_leaves_ordinary_prose_alone():
    prose = "rate limited, retry in 7s, HTTP 429 from aisingapore/Gemma-SEA-LION-v4-27B-IT"
    assert ai_engine._redact_secrets(prose) == prose


# ---------------------------------------------------------------------------------------
# MODEL-04: cascade order, openvault included
# ---------------------------------------------------------------------------------------
KNOWN = ("openvault", "anthropic", "openai", "groq", "openrouter", "sea-lion", "google", "deepseek")

EXPECTED_ORDER = {
    "chat": ["openvault", "groq", "google", "openrouter", "anthropic", "openai", "deepseek", "sea-lion"],
    "rag": ["openvault", "google", "groq", "openrouter", "deepseek", "anthropic", "openai", "sea-lion"],
    "agent": ["openvault", "groq", "openrouter", "google", "deepseek", "anthropic", "openai", "sea-lion"],
    "multilingual": ["sea-lion", "openvault", "google", "openrouter", "groq", "anthropic", "openai", "deepseek"],
}


@pytest.mark.parametrize("task", sorted(EXPECTED_ORDER))
def test_cascade_order_table_includes_openvault(lane, task):
    order = ai_engine._cloud_provider_order(KNOWN, task=task, prompt="hello")
    assert order == EXPECTED_ORDER[task]
    assert "openvault" in order
    # openvault leads, except where the table deliberately puts SEA-LION's language first.
    assert order.index("openvault") == (1 if task == "multilingual" else 0)


def test_routing_file_that_omits_openvault_still_leads_with_it(lane, monkeypatch):
    monkeypatch.setattr(ai_engine, "_routing_file", lambda: {"tasks": {"chat": ["groq", "google"]}})
    order = ai_engine._cloud_provider_order(KNOWN, task="chat", prompt="hello")
    assert order[:3] == ["openvault", "groq", "google"]
    assert sorted(order) == sorted(KNOWN)  # a configured key is never silently dropped


def test_openvault_is_never_ordered_when_it_is_not_a_known_hop(lane):
    order = ai_engine._cloud_provider_order(tuple(k for k in KNOWN if k != "openvault"), task="chat", prompt="hello")
    assert "openvault" not in order


_HOSTS = {
    "openvault.test": "openvault",
    "api.groq.com": "groq",
    "generativelanguage.googleapis.com": "google",
    "openrouter.ai": "openrouter",
    "api.anthropic.com": "anthropic",
    "api.openai.com": "openai",
    "api.deepseek.com": "deepseek",
    "api.sea-lion.ai": "sea-lion",
}


@pytest.mark.parametrize("task", sorted(EXPECTED_ORDER))
def test_requests_really_go_out_in_table_order(lane, monkeypatch, task):
    """The order the HTTP layer sees, not just what _cloud_provider_order returns."""
    monkeypatch.setattr(ai_engine, "_endpoint_reachable", lambda *a, **k: True)  # openvault "up"
    lane.env.update(
        {
            "DEEPSEEK_API_KEY": FAKE_DS_KEY,
            "GROQ_API_KEY": "gq-FAKE-0000",
            "GOOGLE_API_KEY": "gg-FAKE-0000",
            "OPENROUTER_API_KEY": "or-FAKE-0000",
            "ANTHROPIC_API_KEY": "an-FAKE-0000",
            "OPENAI_API_KEY": "oa-FAKE-0000",
            "SEA_LION_API_KEY": FAKE_SEA_KEY,
        }
    )
    # Every hop is reachable and refuses, so the whole cascade is walked.
    lane.net.route("", lambda: http_error(503, "stubbed outage"))
    with pytest.raises(RuntimeError):
        ai_engine._standard_llm("hello", task=task)
    seen: list[str] = []
    for call in lane.net.calls:
        host = call["url"].split("/")[2]
        who = _HOSTS[host]
        if not seen or seen[-1] != who:
            seen.append(who)
    assert seen == EXPECTED_ORDER[task]


# --- scripts/stress_model_routing.py ---------------------------------------------------
def test_stress_script_knows_about_openvault(lane, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "stress_model_routing", ROOT / "scripts" / "stress_model_routing.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(sys, "argv", ["stress_model_routing.py"])  # dry run: no --live
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "Order assertions: OK" in out
    for task in EXPECTED_ORDER:
        line = next(ln for ln in out.splitlines() if ln.startswith(f"[{task}] cascade:"))
        assert "openvault" in line, line
