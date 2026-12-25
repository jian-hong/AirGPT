"""ClipDrop v5 — ChatGPT-style LAN chat. SQLite + multi-tunnel."""
from __future__ import annotations

import functools
import hashlib
import html as _html
import ipaddress
import io
import json
import mimetypes
import os
import queue
import re
import sqlite3
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Default listen backlog is 5. A burst (25 phones accepting the clickwrap at once)
# fills that queue and the kernel resets the socket before accept(). The handler
# threads do the work; this only holds the handshake.
ThreadingHTTPServer.request_queue_size = 128
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import menu_profile

import db
import model_table
import vault
from bundle.posture import (
    BIND_ALL_WARNING,
    TUNNEL_OPT_IN_WARNING,
    bind_is_loopback,
    resolve_bind_host,
    tunnel_opted_in,
)
from config import APP_NAME, APP_VERSION, BIN_DIR, DATA_DIR, DEMO_MOCK, DEMO_MOCK_HOSTNAME, DEMO_MOCK_LAN_IP, ROOT, ensure_dirs

try:
    import wifi_access
except ImportError:
    wifi_access = None  # type: ignore

try:
    import input_notes
except ImportError:
    input_notes = None  # type: ignore

try:
    import admin_dashboard
except ImportError:
    admin_dashboard = None  # type: ignore

try:
    import license as app_license
except ImportError:
    app_license = None  # type: ignore

try:
    import netie_id
except ImportError:
    netie_id = None  # type: ignore

try:
    import auth as app_auth
except ImportError:
    app_auth = None  # type: ignore

try:
    import ai_engine
except ImportError:
    ai_engine = None  # type: ignore

try:
    import security as _security
except ImportError:
    _security = None  # type: ignore

try:
    import settings as app_settings
except ImportError:
    app_settings = None  # type: ignore

try:
    import audit as app_audit
except ImportError:
    app_audit = None  # type: ignore

try:
    import email_resend
except ImportError:
    email_resend = None  # type: ignore

_latest_capture_session = 0
_server_mode = "general"

HOST = resolve_bind_host()
PORT = 8765
CLIPBOARD_POLL = 0.35
BIN = BIN_DIR

ensure_dirs()
MAX_BYTES = 100 * 1024 * 1024
ALLOWED = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic",
    ".mp4", ".mov", ".webm", ".mkv", ".avi",
    ".pdf", ".txt", ".md", ".doc", ".docx", ".zip",
}

BIN.mkdir(exist_ok=True)
db.init_db()

_lock = threading.Lock()
_last_img_hash = ""
_last_text_hash = ""
_suppress_clipboard_until = 0.0
_seen_ss: dict[str, float] = {}
_tunnel = {"url": "", "provider": "", "status": "off", "error": "", "healthy": False, "started_at": 0,
           # last_provider survives a failed sweep; provider is only ever the one serving.
           "last_provider": ""}
_tunnel_procs: list[subprocess.Popen] = []
_tunnel_lock = threading.Lock()
_tunnel_health_started = False
_health_fails = 0
_sync_version = 0
_sync_cv = threading.Condition()
_firewall_status = ""
AI_AUTO = True
_client_ai_enabled = True
_ai_rate_lock = threading.Lock()
_ai_last_ts = 0.0
AI_RATE_LIMIT_SEC = 60
# Ceiling on skills armed for one send. Each pack costs up to 2000 chars of preamble,
# so an unbounded list is a quiet way to blow the context budget on instructions.
MAX_ARMED_SKILLS = 3
_online_cache: dict = {"ok": True, "ts": 0.0}
_auth_fails: dict[str, list[float]] = {}
_qr_session_token = ""
_network_epoch = 0
NET_STATE_FILE = DATA_DIR / "network.json"
_qr_join_cache: dict[str, tuple[str, str, float]] = {}


def _load_ai_auto() -> bool:
    env = ROOT / "env.local"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("AI_AUTO="):
                return line.split("=", 1)[1].strip().lower() in ("1", "true", "yes")
    return True


def bump_sync() -> None:
    global _sync_version
    with _sync_cv:
        _sync_version += 1
        _sync_cv.notify_all()


def _register_tunnel_proc(proc: subprocess.Popen) -> None:
    with _tunnel_lock:
        _tunnel_procs.append(proc)


def _kill_orphan_cloudflared() -> None:
    """Kill leftover cloudflared processes that still target this app port."""
    try:
        # Windows: taskkill by image; Unix: pkill. Best-effort.
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/IM", "cloudflared.exe"],
                capture_output=True, text=True, timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
        else:
            subprocess.run(["pkill", "-f", f"cloudflared.*{PORT}"], capture_output=True, timeout=8)
    except Exception as e:
        print(f"[tunnel] orphan cleanup skip: {e}")


def _kill_proc_tree(p: subprocess.Popen) -> None:
    """Kill the process AND its children.

    tunnel_localtunnel spawns `npx localtunnel` with shell=True, so the handle we
    hold is the cmd/npx wrapper - terminate() kills the wrapper and leaves the real
    `lt.js` node process alive, still holding a loca.lt URL nobody is tracking. Two
    orphan pairs were observed on one machine. Orphans accumulate every sweep and
    the provider starts refusing new tunnels, which is what "localtunnel totally
    down" actually looks like. Kill the tree, not the handle.
    """
    pid = getattr(p, "pid", None)
    if os.name == "nt" and pid:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True, text=True, timeout=8,
                creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
        except Exception as e:
            print(f"[tunnel] tree kill {pid} skip: {e}")
    elif pid:
        # No tree kill off Windows. The tunnel children are not spawned with
        # start_new_session, so they sit in our own process group and os.killpg
        # would take AirGPT down with them. terminate() below reaps the wrapper
        # only - which is exactly the orphan this function exists to prevent - so
        # say so out loud rather than degrade in silence.
        print(
            f"[tunnel] no tree kill on os.name={os.name}: terminating wrapper {pid} "
            f"only, its children may orphan"
        )
    try:
        p.terminate()
        p.wait(timeout=2)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def _kill_tunnel_procs() -> None:
    with _tunnel_lock:
        for p in _tunnel_procs:
            _kill_proc_tree(p)
        _tunnel_procs.clear()
    _kill_orphan_cloudflared()


def restart_tunnel() -> None:
    global _qr_join_cache
    _qr_join_cache.clear()
    _kill_tunnel_procs()
    _tunnel.update(url="", provider="", status="restarting", error="", healthy=False)
    threading.Thread(target=tunnel_worker, daemon=True).start()


def enable_public_tunnel() -> None:
    """Opt in to a public tunnel and print the warning. Does not print secrets."""
    os.environ["AIRGPT_TUNNEL"] = "1"
    print(TUNNEL_OPT_IN_WARNING)
    if _tunnel_health_started:
        restart_tunnel()
    else:
        _boot_tunnel_threads()


def _boot_tunnel_threads() -> None:
    """Kill leftover cloudflared *then* start the worker. Never the reverse.

    On Windows `_kill_orphan_cloudflared` is `taskkill /IM cloudflared.exe`.
    `main()` used to start `tunnel_worker` and then kill orphans just before
    bind, which murdered the process the worker had just spawned. Observed as
    cloudflared exiting code 1 after 1s with no forwarding URL on a normal
    `python clipdrop.py` boot.
    """
    global _tunnel_health_started
    _kill_orphan_cloudflared()
    threading.Thread(target=tunnel_worker, daemon=True).start()
    if not _tunnel_health_started:
        _tunnel_health_started = True
        threading.Thread(target=tunnel_health_loop, daemon=True).start()


def _image_file_path(msg: dict) -> Path | None:
    rel = msg.get("filepath")
    if not rel:
        return None
    p = db.FILES.parent / rel.replace("/", os.sep)
    if p.is_file():
        return p
    p2 = DATA_DIR / rel
    return p2 if p2.is_file() else None


def _ai_lockdown_block() -> dict | None:
    """Return error payload when emergency cut-off is on."""
    try:
        import access_policy

        return access_policy.lockdown_block()
    except Exception:
        return None


def _ai_allowed() -> bool:
    if not app_license:
        return True
    return bool(app_license.get_status().get("can_use_ai"))


def _s1_remote_open() -> bool:
    """LAN/tunnel may reach chat only after the host has set a passcode (S1 / D10)."""
    if not app_auth:
        return False
    try:
        return bool(app_auth.status().get("passcode_set"))
    except Exception:
        return False


_S1_OPEN_PATHS = frozenset({
    "/api/probe",
    "/api/health",
    "/healthz",
    "/health",
    "/api/auth/status",
    "/wasm_gate.js",
    "/manifest.json",
})


def _s1_path_open(path: str) -> bool:
    return path in _S1_OPEN_PATHS


def _tunnel_allowed() -> bool:
    if not _s1_remote_open():
        return False
    if not app_license:
        return True
    return bool(app_license.get_status().get("can_use_tunnel"))


_bg_inflight: dict[str, threading.Lock] = {}


def _kick_once(name: str, fn) -> None:
    """One daemon at a time per name. Callers never join it."""
    lock = _bg_inflight.setdefault(name, threading.Lock())
    if not lock.acquire(blocking=False):
        return

    def _run() -> None:
        try:
            fn()
        except Exception as e:
            print(f"[{name}] {type(e).__name__}: {e}")
        finally:
            lock.release()

    threading.Thread(target=_run, daemon=True, name=name).start()


def _probe_online() -> None:
    """Fills _online_cache. Never call from /api/info -- it hits the public internet."""
    ok = False
    import urllib.request
    for host in (
        "https://www.google.com/generate_204",
        "https://cloudflare.com/cdn-cgi/trace",
    ):
        try:
            urllib.request.urlopen(host, timeout=1.5)
            ok = True
            break
        except Exception:
            continue
    _online_cache["ok"] = ok
    _online_cache["ts"] = time.time()


def _is_online() -> bool:
    """Internet available. Request-path never waits on Google or Cloudflare.

    A cold cache used to urlopen two public hosts (1.5s each) on every first
    /api/info. Combined with netsh + PowerShell in lan_diagnostics that is the
    12s hang the phone reads as a dead host (HOST-DEMO-03 / R-0011).
    """
    if _tunnel.get("healthy") and _tunnel.get("url"):
        _online_cache.update(ok=True, ts=time.time())
        return True
    now = time.time()
    stale = _online_cache["ts"] == 0 or (now - _online_cache["ts"] >= 20)
    if stale:
        _kick_once("online-probe", _probe_online)
    return bool(_online_cache["ok"])


def _local_model_configured() -> bool:
    """True when a model server on this PC or this network is set up in Settings."""
    if not ai_engine:
        return False
    import ipaddress

    try:
        env = ai_engine.load_env()
    except Exception:
        return False
    for kind in ("ollama", "vllm", "sglang", "colibri"):
        end = ai_engine._local_openai_endpoint(env, kind=kind)
        host = (urlparse(end[0]).hostname or "") if end else ""
        if host == "localhost" or host.endswith(".local"):
            return True
        try:
            if ipaddress.ip_address(host).is_private:
                return True
        except ValueError:
            continue
    return False


def _model_reachable() -> bool:
    """The chat can be answered: by a model here with no internet at all, or by one online."""
    return _is_online() or _local_model_configured()


def _check_ai_rate() -> str | None:
    """Free tier: 1 AI request per minute. Licensed or BYOK users skip."""
    if app_license and app_license.get_status().get("licensed"):
        return None
    # BYOK: any configured LLM key unlocks unlimited local rate
    try:
        if app_settings and app_settings.get_public_settings().get("has_any_key"):
            return None
    except Exception:
        pass
    global _ai_last_ts
    with _ai_rate_lock:
        now = time.time()
        wait = AI_RATE_LIMIT_SEC - (now - _ai_last_ts)
        if _ai_last_ts and wait > 0:
            return f"Free tier: 1 AI request/min. Wait {int(wait) + 1}s or add your API key in Settings."
        _ai_last_ts = now
    return None


def run_analysis(msg_id: int, question: str | None = None, mode: str = "general", session_id: int = 0, depth: str = "normal") -> None:
    blocked = _ai_lockdown_block()
    if blocked:
        err = "Host disabled AI. Your work is saved."
        if question:
            db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=err, kind="text", source="ai", session_id=session_id)
            bump_sync()
        else:
            db.update_ai(msg_id, status="error", analysis=err)
            bump_sync()
        return
    if not _model_reachable():
        err = "No AI model can be reached: there is no internet and no model on this PC. Your notes and files still work."
        if question:
            db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=err, kind="text", source="ai", session_id=session_id)
            bump_sync()
        else:
            db.update_ai(msg_id, status="error", analysis=err)
        return
    if not _ai_allowed():
        err = "Trial expired — unlock AirGPT ($10) or add your own API keys in Settings."
        if question:
            db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=err, kind="text", source="ai", session_id=session_id)
            bump_sync()
        else:
            db.update_ai(msg_id, status="error", analysis=err)
        return
    if not ai_engine:
        db.update_ai(msg_id, status="error", analysis="ai_engine not installed")
        return
    msg = db.get_message(msg_id)
    if not msg or msg["kind"] != "image":
        return
    path = _image_file_path(msg)
    if not path and not (question and msg.get("vision_cache")):
        db.update_ai(msg_id, status="error", analysis="image file missing")
        return
    db.update_ai(msg_id, status="running")
    try:
        data = path.read_bytes() if path else b""
        mime = msg.get("mime") or (mimetypes.guess_type(str(path))[0] if path else "image/png") or "image/png"
        prior = msg.get("ai_analysis") if question else None
        cache = msg.get("vision_cache") or ""

        # Early classify + category before full vision (updates UI border)
        if not question and data:
            fast = ai_engine.classify_image_fast(data, mime)
            cat = fast.get("category", "general")
            if mode != "general":
                cat = mode if mode in ai_engine.MODES else cat
            db.update_ai(msg_id, status="running", ai_category=cat)
            sid = int(msg.get("session_id") or session_id or 0)
            if sid:
                proj = db.get_default_project_for_category(cat)
                db.update_session_meta(sid, category=cat, project_id=proj["id"])

        result = ai_engine.analyze_image(
            data, mime,
            mode=mode,
            user_question=question,
            prior_analysis=prior or None,
            vision_cache=cache or None,
            depth=depth,
        )
        if result.get("error") == "ai_lockdown":
            err = "Host disabled AI. Your work is saved."
            if question:
                db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=err, kind="text", source="ai", session_id=session_id)
            else:
                db.update_ai(msg_id, status="error", analysis=err)
            bump_sync()
            return
        cat = result.get("early_category") or msg.get("ai_category") or "general"
        sid = int(session_id or msg.get("session_id") or 0)
        ai_title = _title_from_ai_text(
            result["analysis"],
            fallback=result.get("early_title") or "",
        )
        if sid and not question:
            db.maybe_set_ai_session_title(sid, ai_title, summary=result["analysis"][:280].replace("\n", " "))
        if question:
            db.add_message(
                device_ip="127.0.0.1", device_name="ClipDrop AI",
                text=result["analysis"], kind="text", source="ai", session_id=session_id,
            )
            if sid:
                db.maybe_set_ai_session_title(sid, ai_title, summary=result["analysis"][:280].replace("\n", " "))
            bump_sync()
        else:
            db.update_ai(
                msg_id, status="done", analysis=result["analysis"], model=result["model"],
                vision_cache=result.get("vision_cache", ""), ai_category=cat,
            )
            bump_sync()
            _file_capture_to_vault(msg, msg_id, result["analysis"], mode=mode, early=result)
        print(f"[ai] msg {msg_id} via {result['model']} mode={mode} depth={depth}")
    except Exception as e:
        err = str(e)[:800]
        if question:
            db.add_message(device_ip="127.0.0.1", device_name="ClipDrop AI", text=f"AI error: {err}", kind="text", source="ai", session_id=session_id)
        else:
            db.update_ai(msg_id, status="error", analysis=err)
        print(f"[ai] error msg {msg_id}: {e}")


def _run_tracked(session_id: int, fn, *args) -> None:
    """Run a background reply and list its chat as "answering" until it ends, however it ends."""
    token = uuid.uuid4().hex
    with _chat_streams_lock:
        _chat_streams[token] = {"abort": threading.Event(), "session_id": int(session_id or 0), "started": time.time()}
    try:
        fn(*args)
    finally:
        with _chat_streams_lock:
            _chat_streams.pop(token, None)


def queue_analysis(msg_id: int, question: str | None = None, mode: str = "general", session_id: int = 0, depth: str = "normal") -> None:
    rate_err = _check_ai_rate()
    if rate_err:
        msg = db.get_message(msg_id)
        sid = int(session_id or (msg or {}).get("session_id") or 0)
        if question:
            db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=rate_err, kind="text", source="ai", session_id=sid)
            bump_sync()
        elif msg:
            db.update_ai(msg_id, status="error", analysis=rate_err)
            bump_sync()
        return
    sid = int(session_id or 0)
    if question and sid:  # a question about a screenshot: the reply is being written meanwhile
        threading.Thread(target=_run_tracked, args=(sid, run_analysis, msg_id, question, mode, session_id, depth), daemon=True).start()
        return
    threading.Thread(target=run_analysis, args=(msg_id, question, mode, session_id, depth), daemon=True).start()


def run_text_chat(question: str, mode: str = "general", session_id: int = 0, restrict_links: bool = False, attachments: list | None = None) -> None:
    if ai_engine:
        ai_engine.set_link_fetch_restricted(restrict_links)
    blocked = _ai_lockdown_block()
    if blocked:
        db.add_message(
            device_ip="127.0.0.1",
            device_name="AirGPT",
            text="Host disabled AI. Your work is saved.",
            kind="text",
            source="ai",
            session_id=session_id,
        )
        bump_sync()
        return
    if not _model_reachable():
        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text="No AI model can be reached: there is no internet and no model on this PC. Manual notes still work.", kind="text", source="ai", session_id=session_id)
        bump_sync()
        return
    if not _ai_allowed():
        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text="Trial expired — unlock AirGPT or add your own API keys in Settings.", kind="text", source="ai", session_id=session_id)
        bump_sync()
        return
    if not ai_engine:
        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text="AI engine not installed.", kind="text", source="ai", session_id=session_id)
        bump_sync()
        return
    try:
        business = bool((app_license.get_status() if app_license else {}).get("business_features"))
        evidence = ai_engine.gather_evidence(question, attachments, session_id=session_id) if attachments else None
        result = ai_engine.chat_text(question, mode=mode, session_id=session_id, business_require=business, attachments=attachments,
                                     **({"evidence": evidence} if evidence is not None else {}))
        if result.get("analysis"):
            result["analysis"] += ai_engine.figures_note(evidence)
        if len(question or "") > ai_engine.QUESTION_LIMIT and result.get("analysis"):
            result["analysis"] = ai_engine.QUESTION_CUT_NOTE + "\n\n" + result["analysis"]
        if result.get("error") == "ai_lockdown":
            db.add_message(
                device_ip="127.0.0.1",
                device_name="AirGPT",
                text="Host disabled AI. Your work is saved.",
                kind="text",
                source="ai",
                session_id=session_id,
            )
            bump_sync()
            return
        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=result["analysis"], kind="text", source="ai", session_id=session_id)
        if session_id:
            db.maybe_set_ai_session_title(
                session_id,
                _title_from_ai_text(result["analysis"], fallback=(question or "")[:60]),
                summary=result["analysis"][:280].replace("\n", " "),
            )
    except Exception as e:
        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=f"AI error: {str(e)[:800]}", kind="text", source="ai", session_id=session_id)
    bump_sync()


def queue_text_chat(question: str, mode: str = "general", session_id: int = 0, restrict_links: bool = False, attachments: list | None = None) -> None:
    rate_err = _check_ai_rate()
    if rate_err:
        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=rate_err, kind="text", source="ai", session_id=session_id)
        bump_sync()
        return
    threading.Thread(target=_run_tracked, args=(session_id, run_text_chat, question, mode, session_id, restrict_links, attachments), daemon=True).start()


# ---- chat_classifier wiring: one-off small-talk → shared Scratch space, no linkage ----
_SCRATCH_TITLE = "Scratch · random chat"
_scratch_ids: set[int] = set()


def _get_or_create_scratch_session() -> int:
    try:
        s = db.first_session_of_type("scratch")  # not list_sessions: an old Scratch chat is past its first page
        if s:
            _scratch_ids.add(int(s["id"]))
            return int(s["id"])
        sess = db.create_session(_SCRATCH_TITLE, capture_type="scratch")
        _scratch_ids.add(int(sess["id"]))
        return int(sess["id"])
    except Exception:
        return 0


def _route_new_chat(text: str) -> int:
    """Scratch session id when small-talk starts a new chat; 0 = route normally.
    Existing sessions are never yanked — only fresh chats reroute."""
    try:
        import chat_classifier
        if chat_classifier.classify(text).space == "scratch":
            return _get_or_create_scratch_session()
    except Exception:
        pass
    return 0


def _is_scratch_session(sid: int) -> bool:
    if not sid:
        return False
    if sid in _scratch_ids:
        return True
    try:
        s = db.get_session(sid)  # by id: the chat may be past the first page of the list
        if s and s.get("capture_type") == "scratch":
            _scratch_ids.add(sid)
            return True
    except Exception:
        pass
    return False


def _attachment_files(ids, allowed_sessions) -> list[dict]:
    """Stored non-image files the client says belong to this question.

    Only files that live in this chat (or the chat it replies to) are read, so a guest
    cannot ask the model to read a file from someone else's chat by guessing an id.
    """
    out: list[dict] = []
    allowed = {int(x) for x in allowed_sessions if x}
    seen: set[int] = set()
    for raw in _clean_attach_ids(ids):
        try:
            if int(raw) in seen:
                continue
            seen.add(int(raw))
            m = db.get_message(int(raw))
        except (TypeError, ValueError, OverflowError):
            continue
        if not m or m.get("kind") != "file" or not m.get("filepath"):
            continue
        if int(m.get("session_id") or 0) not in allowed:
            continue
        path = (db.DATA_DIR / str(m["filepath"])).resolve()
        if db.FILES.resolve() not in path.parents:
            continue
        out.append({"name": m.get("filename") or path.name, "path": path})
    return out


def _earlier_files(session_id: int, used_ids, before_id: int) -> list[dict]:
    """The newest files attached before in this chat, so "and in March?" still has them."""
    used = set(_clean_attach_ids(used_ids, None))
    ids = [int(m["id"]) for m in db.get_messages(session_id=session_id, limit=200)
           if m.get("kind") == "file" and int(m["id"]) not in used and (not before_id or int(m["id"]) < before_id)]
    return _attachment_files(sorted(ids, reverse=True)[:3], (session_id,))


# Running chat streams by id, so the Stop button can reach the one it started.
_chat_streams: dict[str, dict] = {}
_chat_streams_lock = threading.Lock()


def _generating_sessions(only: int | None = None) -> dict[int, float]:
    """Chats with a reply being written right now: {chat id: when it started}.

    Read-only view of _chat_streams (the server's own record of running streams), so a
    chat opened on another tab or device can say "still answering" instead of showing a
    bare question. An entry lives until the reply is saved or the generation fails.
    """
    out: dict[int, float] = {}
    with _chat_streams_lock:
        for run in _chat_streams.values():
            sid = int(run.get("session_id") or 0)
            if sid and (only is None or sid == only):
                out[sid] = min(out.get(sid, run["started"]), run["started"])
    return out


def _last_turn(session_id: int, user_msg_id: int, new_file_ids=(), *, any_turn: bool = False) -> tuple[dict | None, list[dict], str]:
    """A question of a chat and what comes after it, for edit and regenerate.

    An edit may start at any question (`any_turn`): everything after it was written with
    that question before it, so all of it becomes the older version (chat_versions.py).
    Asking again is for the last question only. Returns (question, rows after it, "")
    or (None, [], why-not).

    `new_file_ids` are files this very request attaches to the edited question. The page
    uploads them first, so they sit after the question; they belong to the edit and do
    not make the question "not the last one". Any other row after it still does.
    """
    row = db.get_message(user_msg_id) if (session_id and user_msg_id) else None
    if not row or int(row.get("session_id") or 0) != session_id:
        return None, [], "That message is not in this chat."
    if row.get("source") == "ai" or row.get("kind") != "text":
        return None, [], "Only a question you typed can be changed."
    after = db.get_messages(since_id=user_msg_id, limit=100000, session_id=session_id)
    mine = set(_clean_attach_ids(new_file_ids, None))
    after = [m for m in after if not (m.get("kind") == "file" and int(m.get("id") or 0) in mine)]
    if not any_turn and any(m.get("source") != "ai" or m.get("kind") != "text" for m in after):
        return None, [], "Only your last question can be asked again."
    return row, after, ""


def _clean_attach_ids(ids, cap: int | None = 12) -> list[int]:
    """The attachment ids a request names, as plain ints (at most `cap`), junk dropped."""
    out: list[int] = []
    for raw in (ids if isinstance(ids, list) else [])[:cap]:
        try:
            out.append(int(raw))
        except (TypeError, ValueError, OverflowError):
            pass
    return out


def _left_out_note(left_out, allowed_sessions, sent=()) -> str:
    """The reply's opening line naming files that did not fit in one question (empty if none).
    Only files of this chat (or the chat it replies to) are named, never another chat's."""
    allowed = {int(x) for x in allowed_sessions if x}
    names = []
    seen = {int(x) for x in sent}  # a file asked for twice, once within the cap, did go
    for fid in left_out:
        if fid in seen:
            continue
        seen.add(fid)
        try:
            fm = db.get_message(int(fid)) or {}
        except (TypeError, ValueError, OverflowError):
            continue  # a junk id is ignored, as _attachment_files does
        if fm.get("kind") != "file" or int(fm.get("session_id") or 0) not in allowed:
            continue
        names.append(str(fm.get("filename") or ("file " + str(fid))))
    if not names:
        return ""
    return "Only 12 files can go with one question. These were left out: " + ", ".join(names) + ".\n\n"


def _turn_file_ids(session_id: int, user_msg_id: int) -> list[int]:
    """Ids of the files that were sent with a question. A question saved with its
    attachment ids gets exactly those back. Only a question saved before that was
    recorded (no stored value) falls back to the file rows directly before it, back
    to the previous turn. _attachment_files still checks every one of them."""
    row = db.get_message(user_msg_id)
    if row and row.get("attachment_ids") is not None:
        try:
            return _clean_attach_ids(json.loads(row["attachment_ids"]), None)  # the left-out tail too
        except (TypeError, ValueError):
            return []
    out: list[int] = []
    for m in reversed(db.get_messages_before(session_id, user_msg_id, 12)):
        if m.get("kind") != "file":
            break
        out.append(int(m["id"]))
    return out[::-1]


def _forget_turn_memory(session_id: int, question: str) -> None:
    """A question that was edited away or answered again must not come back as a
    remembered "Q ... A ..." note in the next prompt, with the answer the person
    just threw out. Drops this chat's saved gist of that question."""
    q = (question or "").strip()
    if not (session_id and q):
        return
    try:
        import memory_index as mi

        for m in mi.list_memories(session_id=session_id, kind="memory", limit=200):
            if (int(m.get("session_id") or 0) == session_id and m.get("source") == "chat_turn"
                    and f"Q: {q[:280]}" in str(m.get("body") or "")):
                mi.delete_memory(int(m["id"]))
    except Exception as e:
        print(f"[chat] could not forget the old turn's memory note: {e!r}")


# How many of a chat's latest messages are handed over as history. The character
# budget in ai_engine (HISTORY_BUDGET_CHARS) is what actually trims them.
CHAT_HISTORY_FETCH = 60


def _build_chat_history(
    session_id: int,
    context_ids: list,
    reply_snippet: str,
    *,
    exclude_msg_id: int = 0,
    before_id: int = 0,
    counts: dict | None = None,
) -> list[dict]:
    """Earlier turns for the model. `before_id` is the question being asked: it and
    anything after it is not history. `counts["older"]` gets the number of messages
    left unread because the chat is longer than CHAT_HISTORY_FETCH."""
    history: list[dict] = []
    if reply_snippet:
        history.append({"role": "assistant", "content": f"[Replying to]: {reply_snippet[:500]}"})
    for cid in context_ids[:10]:
        try:
            m = db.get_message(int(cid))
        except (TypeError, ValueError):
            continue
        if not m:
            continue
        role = "assistant" if m.get("source") == "ai" else "user"
        content = (m.get("ai_analysis") or m.get("text") or "").strip()
        if content:
            history.append({"role": role, "content": content[:2000]})
    if session_id and not _is_scratch_session(session_id):  # Scratch = no linkage
        if before_id:
            rows = db.get_messages_before(session_id, before_id, CHAT_HISTORY_FETCH)
        else:
            rows = db.get_messages(session_id=session_id, limit=CHAT_HISTORY_FETCH)
        if counts is not None:
            counts["older"] = max(0, db.count_session_messages(session_id, before_id) - len(rows))
        for m in rows:
            if exclude_msg_id and int(m.get("id") or 0) == exclude_msg_id:
                continue
            role = "assistant" if m.get("source") == "ai" else "user"
            content = (m.get("text") or "").strip()
            if content:
                history.append({"role": role, "content": content[:2000]})
    return history


def _cortex_prompt_trace(
    question: str,
    history: list[dict] | None,
    loop_prompt: str,
    *,
    mode: str,
    tier: str,
    web_search: bool,
    chat_block: str = "",
    attach_block: str = "",
    history_older: int = 0,
) -> dict:
    """What AirGPT handed to the Cortex agent loop for this turn.

    Cortex builds the final model request on its side. Its system prompt and tool
    schemas never come back here, so the trace names that gap instead of guessing.
    """
    import prompt_trace as _pt

    trace = _pt.new("cortex", mode=mode, tier=tier)
    usable = [
        m for m in (history or [])
        if isinstance(m, dict) and str(m.get("content") or "").strip()
    ]
    sent = [  # same slice the loop prompt is built from, a few lines below
        m for m in (history or [])[-8:]
        if isinstance(m, dict) and str(m.get("content") or "").strip()
    ]
    body = loop_prompt[len(chat_block):] if chat_block and loop_prompt.startswith(chat_block) else loop_prompt
    if attach_block and body.endswith(attach_block):
        body = body[: -len(attach_block)]
    prior = body[: max(0, len(body) - len(question))] if sent else ""
    cut = sum(1 for m in sent if len(str(m.get("content") or "").strip()) > 500)
    available = len(usable) + max(0, int(history_older or 0))
    note = f"{len(sent)} of {available} earlier messages sent, each cut to 500 characters."
    if cut:
        note += " 1 was longer and lost its tail." if cut == 1 else f" {cut} were longer and lost their tails."
    _pt.add(trace, "history", "Chat history", prior, note=note)
    trace["history"] = {
        "available": available,
        "sent": len(sent),
        "dropped": available - len(sent),
        "compressed": cut,
    }
    _pt.add(trace, "question", "Your message", question)
    _pt.add(trace, "attachments", "Files, knowledge space and web results", attach_block)
    _pt.add(trace, "chat_instructions", "Chat instructions", chat_block)
    if web_search:
        trace["notes"].append("AirGPT ran the web_search itself. Tool requested from Cortex: web_fetch, to open the pages found.")
    trace["notes"].append(
        "Sent to the Cortex agent loop (up to 6 steps). Cortex adds its own system "
        "prompt and tool definitions on its side. AirGPT cannot see those, so they "
        "are not counted here."
    )
    trace["opaque"] = True
    return _pt.finalize(trace)


def _chat_stream_events(
    question: str,
    mode: str,
    history: list[dict] | None,
    abort: threading.Event,
    *,
    ask: str = "",
    session_id: int = 0,
    web_search: bool = False,
    web_query: str = "",
    space_id: int = 0,
    attachments: list[dict] | None = None,
    earlier: list[dict] | None = None,
    **kw,
):
    """One chat turn: gather what it may lean on, answer, then say what was used.

    Files, the chosen knowledge space and the web are read once here, whichever engine
    answers. `ask` is what the person typed (`question` may carry skill packs). The words
    of a web search are sent to the page before the search runs.
    """
    ask = ask or question or ""
    evidence = None
    if ai_engine and not abort.is_set() and not _ai_lockdown_block() and (attachments or earlier or space_id or web_search):
        if web_search:
            import web_ask

            web_query = web_ask.exact(web_query) or web_ask.clean_query(ask)
            yield {"type": "web_query", "query": web_query, "session_id": session_id}
        if attachments or space_id:
            yield {"type": "thinking", "text": "Reading your files…", "session_id": session_id}
        evidence = ai_engine.gather_evidence(
            ask, attachments, earlier=earlier, session_id=session_id, space_id=space_id,
            force_web=web_search, web_query=web_query,
            previous=next((str(m.get("content") or "") for m in reversed(history or []) if m.get("role") == "user"), ""),
        )
    try:
        import agent_tools

        agent_tools.set_chat_space(space_id)
    except Exception as e:
        print(f"[chat-space] {str(e)[:120]}")
    extras = ai_engine.reply_extras(evidence) if ai_engine else None
    if extras:
        yield {"type": "extras", "extras": extras, "session_id": session_id}
    note = ai_engine.figures_note(evidence) if ai_engine else ""
    wrote = False
    for ev in _chat_answer_events(question, mode, history, abort, session_id=session_id, web_search=web_search,
                                  attachments=attachments, evidence=evidence, **kw):
        kind = ev.get("type")
        wrote = wrote or kind == "token"
        if kind == "error" and note and not wrote:
            # No model answered, but the figure itself needs none.
            text = "No AI model could answer, so here is the figure on its own." + note
            yield {"type": "token", "text": text, "session_id": session_id}
            yield {"type": "done", "analysis": text, "model": "worked out by code", "session_id": session_id, "extras": extras}
            return
        if kind == "done":
            if note and ev.get("analysis"):
                yield {"type": "token", "text": note, "session_id": session_id}
                ev = {**ev, "analysis": str(ev["analysis"]) + note}
            if extras:
                ev = {**ev, "extras": extras}
        yield ev


def _chat_answer_events(
    question: str,
    mode: str,
    history: list[dict] | None,
    abort: threading.Event,
    *,
    session_id: int = 0,
    model_tier: str = "high",
    thinking: bool = True,
    web_search: bool = False,
    attachments: list[dict] | None = None,
    history_older: int = 0,
    evidence: dict | None = None,
):
    """Yield stream events; respects abort flag between chunks."""
    if abort.is_set():
        return
    blocked = _ai_lockdown_block()
    if blocked:
        yield {
            "type": "error",
            "error": blocked["error"],
            "by": blocked.get("by") or "host",
            "text": "Host disabled AI. Your work is saved.",
            "ok": False,
        }
        return
    import agent_tools as _atools
    if _atools.is_pomodoro_ask(question or ""):
        yield {"type": "thinking", "text": "Scaffolding pomodoro…", "session_id": session_id}
        sc = _atools.scaffold_from_ask(question or "")
        yield {
            "type": "tool",
            "name": "app_scaffold",
            "result": sc,
            "session_id": session_id,
        }
        if sc.get("ok") and sc.get("url"):
            analysis = f"Live app at {sc.get('url')}"
            yield {"type": "token", "text": analysis, "session_id": session_id}
            yield {
                "type": "done",
                "analysis": analysis,
                "model": "app_scaffold",
                "session_id": session_id,
                "stop_reason": "quality",
                "quality_passed": True,
                "runner": "app_scaffold",
            }
            return
        yield {
            "type": "thinking",
            "text": f"Scaffold skipped: {sc.get('error') or 'failed'}",
            "session_id": session_id,
        }
    # F20b / DR-0002: every chat turn is Cortex AGENT_TASK. web_search only
    # adds tools. A ChatGPT-looking composer that skips the loop unless a toggle
    # is on is the same R-0011 as a Saved control that changes nothing.
    try:
        import cortex_client

        yield {"type": "thinking", "text": "Checking Cortex…", "session_id": session_id}
        loop_prompt = question or ""
        if history:
            prior = []
            for m in history[-8:]:
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or "user")
                content = str(m.get("content") or "").strip()[:500]
                if content:
                    prior.append(f"{role}: {content}")
            if prior:
                loop_prompt = "Prior turns:\n" + "\n".join(prior) + "\n\nUser:\n" + loop_prompt
        attach_block = ""
        if evidence:
            attach_block = "".join("\n" + evidence[k] for k in ("attach_block", "space_block", "web_block") if evidence.get(k))
            loop_prompt += attach_block
        chat_block = ""
        if session_id:
            try:
                import chat_prefs

                chat_block = chat_prefs.block(chat_prefs.get(session_id))
            except Exception as e:
                print(f"[chat-prefs] not loaded: {str(e)[:120]}")
        if chat_block:
            loop_prompt = chat_block.lstrip("\n") + "\n" + loop_prompt
            chat_block = chat_block.lstrip("\n") + "\n"
        loop_kw: dict = {
            "session_id": f"chat-{session_id}",
            "max_steps": 6,
            "timeout": 180.0,
        }
        if web_search:
            # AirGPT has searched already, with words the person was shown. Cortex may open
            # the pages that were found, but it does not write a search of its own.
            loop_kw["tools"] = ["web_fetch"]
        cortex = cortex_client.engine_agent_loop(loop_prompt, **loop_kw)
    except Exception as e:
        cortex = {"ok": False, "error": str(e)[:200]}
    if isinstance(cortex, dict) and cortex.get("ok") and (cortex.get("content") or "").strip():
        try:
            yield {"type": "prompt_trace", "trace": _cortex_prompt_trace(
                question or "", history, loop_prompt, mode=mode, tier=model_tier, web_search=web_search,
                chat_block=chat_block, attach_block=attach_block, history_older=history_older,
            )}
        except Exception as e:
            # The answer is in hand. Without a record the panel says "no prompt
            # record for this reply", which is true; losing the answer is not ok.
            print(f"[prompt-trace] cortex record failed: {str(e)[:120]}")
        for t in ((cortex.get("telemetry") or {}).get("tools") or []):
            if not isinstance(t, dict):
                continue
            yield {
                "type": "tool",
                "name": str(t.get("tool") or "tool"),
                "result": {"ok": t.get("ok"), "summary": t.get("summary")},
                "session_id": session_id,
            }
        analysis = str(cortex.get("content") or "")
        yield {"type": "token", "text": analysis, "session_id": session_id}
        yield {
            "type": "done",
            "analysis": analysis,
            "model": "cortex-agent",
            "session_id": session_id,
            "stop_reason": cortex.get("stop_reason"),
            "quality_passed": cortex.get("quality_passed"),
            "runner": "agent_task",
        }
        return
    why = ""
    if isinstance(cortex, dict):
        why = str(cortex.get("error") or cortex.get("stop_reason") or "")[:180]
    # The raw reason is for the log; the person sees what really happens next.
    print(f"[cortex] quality loop skipped: {why or 'no answer'}")
    unreachable = isinstance(cortex, dict) and (
        cortex.get("reason") in ("wrong_surface", "cortex_down") or "offline" in why.lower()
    )
    yield {
        "type": "thinking",
        "text": ("Cortex is not running, so your model is answering directly." if unreachable
                 else "Cortex could not finish this one, so your model is answering directly."),
        "session_id": session_id,
    }
    if not _model_reachable():
        yield {"type": "error", "text": "No AI model can be reached: there is no internet and no model on this PC. Manual notes still work."}
        return
    if not _ai_allowed():
        yield {"type": "error", "text": "Trial expired — unlock AirGPT or add your own API keys in Settings."}
        return
    if not ai_engine:
        yield {"type": "error", "text": "AI engine not installed."}
        return
    try:
        business = bool((app_license.get_status() if app_license else {}).get("business_features"))
        for ev in ai_engine.chat_text_stream(
            question,
            mode=mode,
            history=history,
            session_id=session_id,
            business_require=business,
            model_tier=model_tier,
            thinking=thinking,
            force_web=web_search,
            attachments=attachments,
            history_older=history_older,
            **({"evidence": evidence} if evidence is not None else {}),
        ):
            if abort.is_set():
                return
            yield ev
    except Exception as e:
        yield {"type": "error", "text": str(e)[:800]}


def _skill_tools(path: str) -> list[str]:
    """Tools a skill pack actually names in its text.

    Packs carry no front matter, so there is nothing to declare a tools list. Rather
    than invent one, report the canonical tool names the pack mentions — an empty list
    is an honest answer for a prose-only pack.
    """
    if not path:
        return []
    try:
        import agent_tools

        names = sorted(agent_tools.TOOLS.keys())
    except Exception:
        return []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return []
    return [n for n in names if n in text][:8]


def _file_capture_to_vault(msg: dict, msg_id: int, analysis: str, mode: str = "general", early: dict | None = None) -> None:
    """Categorize capture into fixed project category."""
    sid = int(msg.get("session_id") or 0)
    if not sid:
        return
    meta = vault.parse_vault_metadata(analysis)
    early = early or {}
    cat = db.MODE_TO_CATEGORY.get(mode, "general")
    if mode == "general":
        cat = early.get("early_category") or meta.get("category", "general")
        if cat not in db.MODE_TO_CATEGORY:
            cat = "general"
    proj = db.get_default_project_for_category(cat)
    title = meta.get("session_title") or early.get("early_title") or msg.get("filename") or f"Capture {msg_id}"
    related = meta.get("related_to") or ""
    vpath = vault.write_session_note(
        project_slug=proj["slug"],
        project_name=proj["name"],
        session_id=sid,
        title=title,
        analysis=analysis,
        image_rel=msg.get("filepath") or "",
        source=msg.get("source") or "capture",
        related=related,
    )
    summary = analysis[:280].replace("\n", " ")
    db.update_session_meta(
        sid, title=title, project_id=proj["id"], summary=summary,
        related_to=related, vault_path=vpath, category=cat,
    )
    print(f"[vault] [{cat}] {title}")
    try:
        import cortex_client
        cortex_client.append_ledger(
            "airgpt",
            "vault.saved",
            {"session_id": sid, "vault_path": vpath, "category": cat, "title": title},
        )
    except Exception:
        pass


def post_capture_image(
    device_ip: str, device_name: str, file_data: bytes, filename: str, source: str,
    *, with_ai: bool | None = None,
) -> dict | None:
    """Route captures:
    - clipboard (no AI) → today's Images daily chat
    - screenshot → today's AI Screenshot Chat (with analysis)
    - AI photo → dedicated chat; title set from first AI reply
    """
    global _latest_capture_session
    use_ai = AI_AUTO and _client_ai_enabled and bool(ai_engine) if with_ai is None else bool(with_ai)

    if source == "clipboard" and not use_ai:
        session = db.get_or_create_daily_image_session()
        _latest_capture_session = session["id"]
        return post_message(
            device_ip, device_name, file_data=file_data, filename=filename,
            source=source, session_id=session["id"], auto_analyze=False,
        )

    # Screenshots → one daily AI Screenshot Chat; global hash so clipboard/folder never double-post
    if source == "screenshot":
        session = db.get_or_create_daily_screenshot_session()
        db.update_session_meta(session["id"], category=db.MODE_TO_CATEGORY.get(_server_mode, "general"))
        _latest_capture_session = session["id"]
        msg = post_message(
            device_ip, device_name, file_data=file_data, filename=filename,
            source=source, session_id=session["id"], auto_analyze=False,
            allow_duplicate=False,  # one image hash → one chat publish
        )
        if msg and use_ai and ai_engine:
            queue_analysis(msg["id"], mode=_server_mode, session_id=session["id"])
        return msg

    # AI photo / other → own chat space (only keep session if message lands)
    session = db.create_capture_session(source)
    db.update_session_meta(session["id"], category=db.MODE_TO_CATEGORY.get(_server_mode, "general"))
    _latest_capture_session = session["id"]
    msg = post_message(
        device_ip, device_name, file_data=file_data, filename=filename,
        source=source, session_id=session["id"], auto_analyze=False,
    )
    if not msg:
        try:
            db.delete_session(session["id"])
        except Exception:
            pass
        if _latest_capture_session == session["id"]:
            _latest_capture_session = 0
        return None
    if use_ai and ai_engine:
        queue_analysis(msg["id"], mode=_server_mode, session_id=session["id"])
    return msg


def _title_from_ai_text(text: str, fallback: str = "") -> str:
    """Prefer SESSION_TITLE / early heading; else first meaningful line."""
    if not text:
        return fallback
    m = re.search(r"SESSION_TITLE:\s*(.+)", text)
    if m:
        return m.group(1).strip()[:80]
    m = re.search(r"\*\*Category:\*\*[^\n]*\n+", text)
    body = text[m.end():] if m else text
    for line in body.splitlines():
        line = line.strip().lstrip("#").strip()
        if not line or line.startswith("---") or line.startswith("**Chain"):
            continue
        if line.startswith("**") and line.endswith("**"):
            line = line.strip("*").strip()
        if len(line) >= 8:
            return line[:80]
    return fallback or "AI chat"


SCREENSHOT_DIRS = [
    Path.home() / "Pictures" / "Screenshots",
    Path.home() / "OneDrive" / "Pictures" / "Screenshots",
]


def hostname() -> str:
    if DEMO_MOCK:
        return DEMO_MOCK_HOSTNAME
    return socket.gethostname()


def local_ips() -> list[str]:
    if DEMO_MOCK:
        return [DEMO_MOCK_LAN_IP]
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    return ips


def _is_local_host(ip: str) -> bool:
    """Host PC may open http://192.168.x.x:8765 — same machine, full access."""
    if ip in ("127.0.0.1", "::1"):
        return True
    try:
        return ip in local_ips()
    except Exception:
        return False


def _ai_lockdown_payload() -> dict:
    """Emergency AI cut-off state for /api/info and /api/wait."""
    try:
        import access_policy

        return access_policy.get_ai_lockdown()
    except Exception:
        return {"on": False}


def _app_state_payload(q) -> dict:
    """Live App Card shared state delta for /api/wait (no websocket)."""
    try:
        import apps_hub

        since = 0
        try:
            since = int((q.get("app_epoch") or ["0"])[0])
        except Exception:
            since = 0
        return apps_hub.app_state_poll(since)
    except Exception:
        return {"epoch": 0, "updates": []}


# Host-only API surfaces (SECURITY_HARDENING #1/#5/#7). These can read/write host
# files, run commands, expose the audit trail, or execute agents — never allowed
# to remote peers (LAN/tunnel), even with a valid chat token or in the default
# no-passcode state. The host machine (127.0.0.1 or its own LAN IP) always passes
# via _is_local_host(); remote OpenIDE would need a distinct capability token (a
# later phase), not the guest chat token.
_HOST_ONLY_PREFIXES: tuple[str, ...] = (
    "/api/fs/",         # workspace read/write/patch/tree/find/checkpoint
    "/api/terminal/",   # command execution
    "/api/workspace",   # bind/open workspace root (covers /api/workspace[/open])
    "/api/git/",        # repo status/diff/checkout/branches
    "/api/agents/",     # agent listing + run (code-execution surface)
    "/api/crew",        # helpers, approvals and schedules on Netie Crew (crew_link.py)
    "/api/suite",       # takes the list of Netie apps for the switcher (suite_bar.py)
    "/api/cortex/",     # agent-brain queue/settings/runs/recipes/isolation
    "/api/workflows",   # background phased subagent fan-out (runs tools)
    "/api/invoke/",     # create/update rules & skills (workspace write)
    "/api/openide/",    # IDE backend/ready/last-run/scaffold
    "/api/openvault/",  # OpenVault mesh handshake / connect-pack (E:\OpenVault)
    "/api/openforge/",  # chip design pipeline
    "/api/rag",         # RAG Agent knowledge spaces / ingest / answer (host-only)
    "/api/github",      # GitHub OAuth device flow + status (token write)
    "/api/engine",      # engine plan/apply + bakeoff (changes how this PC serves models)
    "/api/desktop",     # computer-use observe/plan/click/type (host PC only)
    "/api/admin",       # admin dashboard data (covers /api/admin[/*])
    "/api/audit",       # audit trail (covers /api/audit[/*])
    # S1-02 / F92a: a joined guest holds a valid token but must not reach these.
    # _auth_ok returns True for every /api/netie/*, so this prefix is the only guard.
    # "/api/netie" (no trailing slash) also covers /api/netie/account.
    "/api/netie",       # Netie account read / relink / logout
    "/api/input-notes", # keystroke-note recorder start/stop/append and the saved notes
    "/api/restart-tunnel",  # drops the tunnel for every phone
    "/api/bundle",      # local service token and first-run setup (host only)
    "/api/optimizers/", # pip install of optional packages
    "/api/space/",      # launch Netie Space on this PC (host only)
    "/api/agents",      # exact path too: "/api/agents/" alone left list + create open
    "/api/export",      # whole-PC backup and history export (host only)
    "/api/import",      # restore: replaces the data folder
    "/api/push/",       # caller-classified waiting/finished titles (host only)
)

# A machine-level write that only the host may do, while a read stays open (the page
# shows the licence state on every device). /api/legal/accept records the host's
# clickwrap; a guest holding a token must not write it. GET stays open.
_HOST_ONLY_WRITES: tuple[str, ...] = (
    "/api/license",     # activate / set the account email
    "/api/legal/accept",
)

# Routes whose READ stays open to a token holder (the plan chip polls GET /api/license)
# but whose WRITE is host-only. A prefix cannot say that, so it is method-aware.
# /api/legal/accept (LEGAL-02) records the HOST's acceptance of the Terms: a guest
# holding a token must not be able to write it. GET /api/legal/status stays open.
_HOST_ONLY_WRITE_PATHS: frozenset[str] = frozenset({"/api/license", "/api/legal/accept"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_host_only_path(path: str, method: str = "GET") -> bool:
    if any(path == p or path.startswith(p) for p in _HOST_ONLY_PREFIXES):
        return True
    return method not in ("GET", "HEAD") and path in _HOST_ONLY_WRITES


# Uploaded files a browser may show in place. Everything else is sent as a download.
_INLINE_MIME = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "application/pdf", "text/plain",
})


# Office documents iOS Safari previews natively when a tab opens them inline.
_OFFICE_MIME = {
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
_INLINE_EXT_MIME = {**_OFFICE_MIME, ".pdf": "application/pdf"}
_RANGE_CHUNK = 64 * 1024
_RANGE_DIGITS = 18  # anything longer is clamped; keeps int() cheap and arithmetic bounded


def _parse_range(header: str | None, size: int):
    """Resolve an HTTP Range header against a file of `size` bytes.

    Returns None when the whole file should be sent with 200 (no header, another unit,
    several ranges, or a malformed spec, all of which RFC 9110 lets a server ignore),
    "unsatisfiable" for a 416, or (start, end) inclusive for a 206.
    """
    if not header:
        return None
    unit, _, spec = header.strip().partition("=")
    if unit.strip().lower() != "bytes" or not spec.strip() or "," in spec:
        return None
    m = re.fullmatch(r"\s*(\d*)\s*-\s*(\d*)\s*", spec)
    if not m or (not m.group(1) and not m.group(2)):
        return None
    a, b = m.groups()
    cap = 10 ** _RANGE_DIGITS
    num = lambda t: min(int(t[:_RANGE_DIGITS + 1] or 0), cap) if len(t) <= _RANGE_DIGITS else cap
    if not a:  # suffix: the last N bytes
        n = num(b)
        if n == 0 or size == 0:
            return "unsatisfiable"
        return (max(size - n, 0), size - 1)
    start = num(a)
    end = num(b) if b else size - 1
    if b and end < start:
        return None
    if start >= size:
        return "unsatisfiable"
    return (start, min(end, size - 1))


def _data_response_plan(name: str):
    """(content type, extra headers) for a stored file served by GET /data/.

    Images, audio, video, PDF, plain text and the Office types may show in place.
    Anything a browser would run (html, svg, xml, js, ...) is a download, never a page.
    """
    ext = os.path.splitext(name)[1].lower()
    mime = _INLINE_EXT_MIME.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "file"
    star = ""
    if ascii_name != name:
        star = "; filename*=UTF-8''" + quote(name, safe="")
    inline = mime in _INLINE_MIME or mime in _OFFICE_MIME.values() or mime.startswith(("audio/", "video/"))
    base = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
    if inline:
        if mime.startswith(("audio/", "video/", "image/")):
            return mime, base
        return mime, {**base, "Content-Disposition": f'inline; filename="{ascii_name}"{star}'}
    return "application/octet-stream", {**base, "Content-Disposition": f'attachment; filename="{ascii_name}"{star}'}


def _resolve_space_exe(env=None) -> Path | None:
    """NetieSpace.exe: NETIE_SPACE_EXE, then %LOCALAPPDATA%, then %ProgramFiles%."""
    env = os.environ if env is None else env
    cands = []
    if env.get("NETIE_SPACE_EXE"):
        cands.append(Path(env["NETIE_SPACE_EXE"]))
    if env.get("LOCALAPPDATA"):
        cands.append(Path(env["LOCALAPPDATA"]) / "NetieSpace" / "NetieSpace.exe")
    if env.get("ProgramFiles"):
        cands.append(Path(env["ProgramFiles"]) / "Netie Space" / "NetieSpace.exe")
    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def _open_in_space(rel: str):
    """Launch Netie Space preview for a stored file. Returns (status, body)."""
    rel = unquote(str(rel or "")).replace("\\", "/").lstrip("/")
    if not rel or ".." in rel.split("/") or "\0" in rel:
        return 400, {"error": "bad path"}
    root = DATA_DIR.resolve()
    try:
        target = (root / rel).resolve()
        target.relative_to(root)
    except (ValueError, OSError):
        return 400, {"error": "bad path"}
    if not target.is_file():
        return 404, {"error": "missing"}
    exe = _resolve_space_exe()
    if exe is None:
        return 503, {"error": "Netie Space is not installed on this PC (set NETIE_SPACE_EXE)"}
    flags = (0x00000008 | 0x00000200) if os.name == "nt" else 0
    try:
        subprocess.Popen(
            [str(exe), "--preview", str(target)], shell=False, close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError as e:
        return 502, {"error": "could not start Netie Space: " + str(e)[:120]}
    return 200, {"ok": True}


def _data_file_chats(rel: str) -> set[int]:
    """Chats whose messages point at this stored file (data-folder relative, forward slashes)."""
    with db._lock, db._connect() as conn:
        rows = conn.execute("SELECT session_id FROM messages WHERE filepath=? OR thumb=?", (rel, rel)).fetchall()
    return {int(r[0] or 0) for r in rows}


# A share guest (a token that carries a chat scope) is default-deny: it reaches the page
# shell, the status calls the page needs, and its own chat, and nothing else. Whether a
# given call is the guest's own chat (and whether it may write) is checked where the
# chat id is known; this list only decides which routes are in play at all.
_GUEST_GET: frozenset = frozenset({
    "/", "/index.html", "/manifest.json", "/wasm_gate.js",
    "/api/probe", "/api/health", "/healthz", "/health",
    "/api/info", "/api/wait", "/api/history", "/api/sessions", "/api/search", "/api/vault",
    "/api/messages", "/api/sessions/export", "/api/chat/prefs", "/api/chat/prompt-trace",
    "/api/snippets", "/api/update", "/api/ai/config",
})
_GUEST_POST: frozenset = frozenset({
    "/api/establish", "/api/messages", "/api/chat/stream", "/api/chat/project-suggest",
    "/api/chat/prefs", "/api/presence/typing", "/api/chat/cancel",
    "/api/snippets", "/api/snippets/delete",
})
_GUEST_PREFIXES: tuple[str, ...] = ("/ui/", "/OpenIDE/ui/", "/data/", "/api/auth/")


def _is_host_only_write(method: str, path: str) -> bool:
    return (method or "").upper() in _WRITE_METHODS and path in _HOST_ONLY_WRITE_PATHS


# /data/ is the upload store the UI links to (files/<day>/<id>.<ext>, thumbs/<id>.jpg;
# see save_file). It is also where every credential, join code, passcode hash, licence,
# audit trail and SQLite file lives, one level up or in a sibling folder. A guest gets
# the two upload folders and nothing else; the host keeps the whole tree.
_GUEST_DATA_DIRS = frozenset({"files", "thumbs"})


def _guest_may_read_data(real: Path, data_root: Path) -> bool:
    """Decide on the resolved path, never on the spelling the caller used.

    Resolving first means case (FILES), a trailing dot, an 8.3 short name or a junction
    cannot turn a root-level state file into something that looks like an upload. A
    root-level file has fewer than two parts, so it is refused whatever it is called.
    """
    try:
        parts = real.relative_to(data_root).parts
    except (ValueError, OSError):
        return False
    return len(parts) >= 2 and parts[0].lower() in _GUEST_DATA_DIRS


# HOST-DEMO-02 / F8a: non-local clients must complete POST /api/establish before
# /api/ai/* and the chat POST paths the phone uses. Local host keeps today's path.
# A leftover token (issued, never bound) is refused until it is bound here.
AIRGPT_SECURITY_VERSION = "1"
SESSION_NONCE_HEADER = "X-AirGPT-Session-Nonce"
SECURITY_VERSION_HEADER = "X-AirGPT-Security-Version"
_ESTABLISH_CHAT_POSTS = frozenset({
    "/api/chat/stream",
    "/api/chat/project-suggest",
    "/api/messages",
})
_establish: dict[str, dict] = {}
_establish_token: dict[str, str] = {}


def _needs_establish(method: str, path: str) -> bool:
    if path.startswith("/api/ai"):
        return True
    if method == "POST" and (path in _ESTABLISH_CHAT_POSTS or path.startswith("/api/chat/")):
        return True
    return False


def _is_tunnel_host(host: str) -> bool:
    h = (host or "").split(":")[0].lower()
    return any(x in h for x in (
        "trycloudflare.com", "lhr.life", "loca.lt", "serveo.net", "localhost.run",
    ))


# Stands in for a tunnel peer we cannot name. Deliberately not IP-shaped: it must
# never satisfy _is_local_host(), and it should be obvious in an audit row that the
# peer was unidentified rather than at some address we invented.
TUNNEL_PEER = "tunnel-peer"


def _host_name(host_header: str) -> str:
    """Hostname part of a Host header: lower case, no port, no [] around IPv6."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        return h[1:].split("]")[0]
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def _is_trusted_host(host_header: str) -> bool:
    """True when the Host header names this machine. Anything else is a remote caller.

    A browser lets any web page send requests to 127.0.0.1, and DNS rebinding lets a
    page choose the Host header, so the socket address alone must never mean "host".
    A missing Host (HTTP/1.0 tools) cannot come from a browser and is allowed.
    Extra names go in AIRGPT_TRUSTED_HOSTS (comma separated).
    """
    name = _host_name(host_header)
    if not name or name in ("localhost", "127.0.0.1", "::1"):
        return True
    names = {n.strip().lower() for n in os.environ.get("AIRGPT_TRUSTED_HOSTS", "").split(",") if n.strip()}
    try:
        me = socket.gethostname().lower()
        names.update((me, me + ".local"))
        names.update(local_ips())
        if wifi_access:
            names.add((urlparse(wifi_access.mdns_url()).hostname or "").lower())
    except Exception:
        pass
    return name in names


def _is_host_request(headers, direct_ip: str) -> bool:
    """True only for the host machine itself, never for anything off a tunnel.

    The host-only gate used to be `not _is_local_host(ip)` over an ip that could be
    supplied by the caller. Two independent things had to hold for that to be safe,
    and neither is checked here, so this asks the question directly instead: a
    request carrying a tunnel Host header came from outside this machine, whatever
    any header claims.
    """
    if not _is_trusted_host(headers.get("Host", "")):
        return False
    return _is_local_host(_forwarded_client_ip(headers, direct_ip) or direct_ip)


def _per_network(ip: str) -> str:
    """An IPv6 caller usually holds a whole /64 and can pick a new address per request,
    so count guesses per /64. IPv4 and markers such as TUNNEL_PEER pass unchanged."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ip


def _forwarded_client_ip(headers, direct_ip: str) -> str | None:
    """Real remote client when cloudflared (or similar) proxies on loopback."""
    if not _is_local_host(direct_ip):
        return None
    if _is_trusted_host(headers.get("Host", "")):
        return None
    cf = (headers.get("CF-Connecting-IP") or "").strip()
    xff = (headers.get("X-Forwarded-For") or "").strip()
    cand = cf or (xff.split(",")[0].strip() if xff else "")
    # These headers are client-supplied. Only a provider that overwrites them makes
    # them trustworthy, and we cannot tell from here which provider is in front of
    # us: cloudflared sets CF-Connecting-IP, localtunnel sets X-Forwarded-For and
    # touches nothing Cloudflare-shaped, and serveo/localhost.run are raw ssh
    # forwards that set neither. So a caller could send CF-Connecting-IP: 127.0.0.1
    # and _is_local_host() would hand a remote peer every _HOST_ONLY_PREFIXES entry,
    # /api/terminal/ and /api/fs/ included. Verified against a live loca.lt tunnel:
    # GET /api/audit returned 403 bare and 200 with that one header.
    # A request that arrived over a tunnel is remote by definition, so a forwarded
    # value claiming to be this machine is always a lie. Refuse it, and fall back to
    # a marker that is deliberately not an address so nothing downstream can mistake
    # it for one.
    # The value is shown in the admin page and the peer list, so it must be a real
    # address and nothing else (no markup, no quotes).
    # ip_address() accepts an IPv6 scope ("fe80::1%<anything>") and IPv4-mapped IPv6, so
    # drop the scope and unwrap the mapped form before the value is stored or compared.
    try:
        addr = ipaddress.ip_address(cand.split("%")[0])
    except ValueError:
        return TUNNEL_PEER
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    cand = str(addr)
    if not _is_local_host(cand):
        return cand
    return TUNNEL_PEER


_net_profile_cache: dict = {"ts": 0.0, "value": "Unknown"}


def network_profile() -> str:
    """Cached — PowerShell Get-NetConnectionProfile is ~1–6s and was polled every 3s."""
    now = time.time()
    if now - float(_net_profile_cache["ts"]) < 45.0:
        return str(_net_profile_cache["value"] or "Unknown")
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-NetConnectionProfile | Where-Object {$_.IPv4Connectivity -ne 'Disconnected'} "
             "| Select-Object -First 1).NetworkCategory"],
            capture_output=True, text=True, timeout=3,
        )
        val = (r.stdout or "").strip() or "Unknown"
    except Exception:
        val = "Unknown"
    _net_profile_cache["ts"] = now
    _net_profile_cache["value"] = val
    return val


def make_qr_png(text: str) -> bytes:
    import qrcode
    from qrcode.constants import ERROR_CORRECT_H
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_H, box_size=9, border=4)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0b0f14", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_lan_diag_cache: dict = {"ts": 0.0, "value": None}


def _lan_fallback() -> dict:
    ips = local_ips()
    return {
        "ips": ips,
        "lan_url": f"http://{ips[0]}:{PORT}" if ips else None,
        "network_profile": "Unknown",
        "firewall": _firewall_status or "unknown",
        "listening": f"{HOST}:{PORT}",
        "lan_likely_blocked": False,
        "hint": "LAN diagnostics pending -- retry or run enable-lan.bat",
        "pending": True,
    }


def _compute_lan_diagnostics() -> dict:
    """PowerShell + netsh. Background only -- never the /api/info thread."""
    ips = local_ips()
    profile = network_profile()
    fw = refresh_firewall_status()
    blocked = profile == "Public" and fw != "ok"
    if fw == "ok" and profile == "Private":
        hint = "Same WiFi: scan LAN QR below. Phone must be on the same network as this PC."
    elif fw == "ok" and profile == "Public":
        hint = "Firewall OK but WiFi is Public -- run allow_firewall.ps1 as Admin to switch to Private, then scan LAN QR."
    elif profile == "Public":
        hint = f"LAN blocked. On Windows, run allow_firewall.ps1 as Admin (sets Private + opens port {PORT}). Or use Tunnel QR."
    else:
        hint = f"On Windows, run allow_firewall.ps1 as Admin to open port {PORT}. Then scan LAN QR on phone."
    out = {
        "ips": ips,
        "lan_url": f"http://{ips[0]}:{PORT}" if ips else None,
        "network_profile": profile,
        "firewall": fw,
        "listening": f"{HOST}:{PORT}",
        "lan_likely_blocked": blocked,
        "hint": hint,
    }
    _lan_diag_cache["ts"] = time.time()
    _lan_diag_cache["value"] = dict(out)
    return out


def lan_diagnostics(*, wait: bool = False) -> dict:
    """LAN snapshot for /api/info. Default is cache-or-fallback, never netsh.

    wait=True is for enable-lan / lag tests that need the computed row.
    """
    now = time.time()
    cached = _lan_diag_cache.get("value")
    if cached and now - float(_lan_diag_cache["ts"]) < 30.0:
        return dict(cached)
    if wait:
        return dict(_compute_lan_diagnostics())
    _kick_once("lan-diag", _compute_lan_diagnostics)
    if cached:
        return dict(cached)
    return _lan_fallback()


def device_name_from_ua(ua: str, ip: str) -> str:
    if "iPad" in ua:
        return "iPad"
    if "iPhone" in ua:
        return "iPhone"
    if "Android" in ua:
        return "Android"
    if ip in ("127.0.0.1", "::1"):
        return hostname()
    return hostname() if "Windows" in ua else "Guest"


def save_file(data: bytes, filename: str) -> tuple[str, str, str | None, str]:
    ext = Path(filename).suffix.lower() or ".bin"
    day = datetime.now().strftime("%Y-%m-%d")
    fid = f"{uuid.uuid4().hex[:10]}{ext}"
    rel = f"files/{day}/{fid}"
    dest = db.FILES / day
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / fid
    path.write_bytes(data)
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    thumb = None
    img_exts = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic", ".heif"}
    if ext in img_exts:
        try:
            from PIL import Image
            tname = f"{Path(fid).stem}.jpg"
            with Image.open(path) as im:
                im.thumbnail((480, 480))
                if im.mode in ("RGBA", "P"):
                    im = im.convert("RGB")
                im.save(db.THUMBS / tname, "JPEG", quality=85)
            thumb = f"thumbs/{tname}"
        except Exception:
            pass
    kind = "video" if ext in {".mp4", ".mov", ".webm", ".mkv", ".avi"} else "image" if ext in img_exts else "file"
    return rel.replace("\\", "/"), mime, thumb, kind


def _normalize_image_bytes(raw: bytes) -> bytes:
    """Stable PNG bytes for storage (clipboard DIB can vary slightly)."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        buf = io.BytesIO()
        # Keep ICC out of stored PNG so encode paths stay close; identity
        # dedupe uses _image_content_hash (pixels), not these bytes.
        im_rgb = im.convert("RGB")
        im_rgb.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        return raw


def _image_content_hash(raw: bytes) -> str:
    """SHA-256 over RGB pixels (size + bytes). Ignores ICC/PNG encoding noise."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        return hashlib.sha256(f"{w}x{h}:".encode() + im.tobytes()).hexdigest()
    except Exception:
        return hashlib.sha256(raw or b"").hexdigest()


def _looks_like_screenshot(img_bytes: bytes) -> bool:
    """Heuristic: Win+Shift+S / snips are usually larger than icons or small memes."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes))
        w, h = im.size
        return w >= 640 and h >= 360
    except Exception:
        return len(img_bytes or b"") > 80_000


def post_message(device_ip: str, device_name: str, text: str = "", file_data: bytes | None = None,
                 filename: str | None = None, source: str = "chat", session_id: int = 0,
                 auto_analyze: bool = True, auto_clipboard: bool = False,
                 allow_duplicate: bool = False) -> dict | None:
    if file_data:
        is_img = (filename or "").lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif"))
        is_img = is_img or file_data.startswith(b"\x89PNG") or file_data.startswith(b"\xff\xd8")
        if is_img:
            file_data = _normalize_image_bytes(file_data)
            h = _image_content_hash(file_data)
        else:
            h = hashlib.sha256(file_data).hexdigest()
        hash_preclaimed = False
        # A file or screenshot attached in a chat is checked against that chat only:
        # the same document in a second chat is normal use, not a duplicate. The
        # global first-publisher-wins check stays for clipboard / drop capture.
        if source == "chat" and session_id:
            allow_duplicate = True
        if allow_duplicate and session_id:
            if db.hash_seen_in_session(h, session_id):
                return None
        else:
            # Claim before save_file so losers never write orphan media
            if not db.claim_hash(h):
                return None
            hash_preclaimed = True
        rel, mime, thumb, kind = save_file(file_data, filename or "file.bin")
        msg = db.add_message(
            device_ip=device_ip, device_name=device_name, text=text,
            kind=kind, filename=filename, filepath=rel, thumb=thumb, mime=mime,
            size=len(file_data), source=source, content_hash=h, session_id=session_id,
            allow_duplicate=allow_duplicate, hash_preclaimed=hash_preclaimed,
        )
        if msg:
            bump_sync()
            _autosave_snapshot()
        if msg and kind == "image" and AI_AUTO and _client_ai_enabled and ai_engine and auto_analyze and source in ("chat", "drop"):
            queue_analysis(msg["id"], session_id=session_id)
        if msg and auto_clipboard:
            copied = copy_message_to_clipboard(msg)
            if copied:
                print(f"[clip] auto-copied {copied} from {device_name} to Windows clipboard")
        return msg
    if text.strip():
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if source == "clipboard" and db.hash_seen(h):
            return None
        msg = db.add_message(
            device_ip=device_ip, device_name=device_name, text=text, kind="text",
            # Typed chat text is never a duplicate ("yes please" twice is two messages).
            source=source, content_hash=None if source == "chat" else h, session_id=session_id,
        )
        if msg:
            bump_sync()
            _autosave_snapshot()
        return msg
    raise ValueError("empty message")


def _autosave_snapshot() -> None:
    """Silent autosave after each message — Windows safe path beside app data."""
    try:
        dest = DATA_DIR / "autosave"
        dest.mkdir(parents=True, exist_ok=True)
        md = db.build_day_summary_markdown()
        (dest / "latest.md").write_text(md, encoding="utf-8")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        (dest / f"snapshot_{ts}.md").write_text(md, encoding="utf-8")
        # Keep last 20 snapshots
        snaps = sorted(dest.glob("snapshot_*.md"), reverse=True)
        for old in snaps[20:]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


WAITLIST_FILE = DATA_DIR / "waitlist.json"


def _add_waitlist(email: str, reason: str, tier: str = "pro") -> dict:
    entries: list = []
    if WAITLIST_FILE.is_file():
        try:
            entries = json.loads(WAITLIST_FILE.read_text(encoding="utf-8"))
        except Exception:
            entries = []
    email = (email or "").strip()[:120]
    if not email or "@" not in email:
        return {"ok": False, "error": "Valid email required"}
    if any(e.get("email") == email for e in entries):
        return {"ok": True, "message": "Already on waitlist"}
    entries.append({
        "email": email, "reason": (reason or "")[:500], "tier": tier,
        "ts": time.time(),
    })
    WAITLIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    WAITLIST_FILE.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    if app_audit:
        app_audit.log("waitlist", detail=f"{email}: {reason[:80]}")
    if email_resend:
        sent = email_resend.send_waitlist(email, reason)
        if sent.get("ok"):
            return {"ok": True, "message": sent.get("message", "Added to waitlist")}
        return {"ok": True, "message": f"Saved locally ({sent.get('error', 'email pending')})"}
    return {"ok": True, "message": "Added to waitlist — we'll email you at launch"}


# What a backup never contains, and why. Login, passcode and share files would hand
# whoever holds the zip the keys to every paired phone; env.local holds the API keys.
_BACKUP_SECRET_FILES: dict[str, str] = {
    "auth_tokens.json": "login tokens of paired phones",
    "token_meta.json": "login tokens of paired phones",
    "token_session_acl.json": "login tokens of share guests",
    "workspace.json": "the passcode (hashed)",
    "workspace.json.bad": "the passcode (hashed)",
    "session_shares.json": "share links",
    "project_shares.json": "share links",
    "join_codes.json": "join codes",
    "license.json": "the licence key",
}
_BACKUP_ENV_REASON = "your API keys (env.local)"
# Files that decide who may reach this PC or where approvals are asked. A backup can be handed
# round or doctored, so a restore never replaces these (a backup made here still carries them).
# Chosen over an allow-list of folders: the data folder holds many kinds of user content
# (chats, files, apps, skills, memory...) and a list of names would silently drop new ones.
_RESTORE_CONTROL_PREFIXES = ("access_policy", "openvault", "cortex_settings", "network", "admin_state",
                             "host_routines", "audit", "env.", ".env")
_WIN_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10)), "COM\u00b9", "COM\u00b2", "COM\u00b3", "LPT\u00b9", "LPT\u00b2", "LPT\u00b3"}


def _alias_reason(rel: str) -> str:
    """Why a path inside the data folder could land on a different file on Windows ('' if fine)."""
    low = rel.lower()
    if re.search(r"%(2e|2f|5c|00)", low):
        return "a name with an escaped slash or dot"
    for seg in rel.split("/"):
        if seg != seg.rstrip(" .") or not seg.strip(" ."):
            return "a name Windows reads as a different file (ends in a dot or space)"
        if any(ord(c) < 32 or c in '<>"|?*' for c in seg):
            return "a name Windows does not allow"
        if re.search(r"~[0-9]+(\.|$)", seg):
            return "a short Windows name that can point at another file"
        if seg.split(".")[0].rstrip(" ").upper() in _WIN_DEVICES:
            return "a reserved Windows device name"
    return ""


def _backup_left_out() -> list[dict]:
    out = [{"file": n, "why": w} for n, w in _BACKUP_SECRET_FILES.items()]
    out.append({"file": "env.local", "why": _BACKUP_ENV_REASON})
    return out


def _is_safety_zip(p: Path) -> bool:
    return p.name.startswith("pre-restore-") and p.suffix == ".zip"


def _zip_data_folder(zf, *, for_backup: bool) -> list[str]:
    """Add the data folder to zf as data/... Returns the names added.
    A backup leaves out secrets and safety copies; a safety copy keeps everything."""
    added: list[str] = []
    data_dir = DATA_DIR
    if not data_dir.is_dir():
        return added
    for p in data_dir.rglob("*"):
        if not p.is_file() or _is_safety_zip(p) or p.name.endswith((".tmp", ".restoring")):
            continue
        rel = p.relative_to(data_dir)
        if for_backup and len(rel.parts) == 1 and p.name in _BACKUP_SECRET_FILES:
            continue
        name = (Path("data") / rel).as_posix()
        zf.write(p, name)
        added.append(name)
    return added


def _export_package() -> bytes:
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        added = _zip_data_folder(zf, for_backup=True)
        zf.writestr("MANIFEST.json", json.dumps({
            "app": "AirGPT backup",
            "created": datetime.now().isoformat(timespec="seconds"),
            "files": len(added),
            "left_out": _backup_left_out(),
            "note": "Login tokens, the passcode, share links, the licence key and API keys are "
                    "never put in a backup. Set them up again on the new PC.",
        }, indent=2))
    return buf.getvalue()


# Known databases, by path inside the data folder. A restore checks each one against what the app
# itself builds: the app's own start-up code (CREATE TABLE and ALTER TABLE) is run on a copy in a
# temporary folder, so there is no hand-kept list of columns to drift.
_RESTORE_DB_PATHS = ("clipdrop.db", "agents.db", "rag/rag.db", "memory/index.db")
_SCHEMA_PROBE = r"""
import json, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import importlib
out = {"errors": {}, "schema": {}}
# Some modules build their tables when first imported, so a bad database can fail at import.
for rel, mod, fn, attr in (("clipdrop.db", "db", "init_db", "DB_PATH"), ("agents.db", "agent_store", "init", "DB_PATH"),
                           ("rag/rag.db", "rag.store", "init", "DB_PATH"), ("memory/index.db", "memory_index", "init", "DB_PATH")):
    m = None
    try:
        m = importlib.import_module(mod)
        getattr(m, fn)(**({"force": True} if mod == "rag.store" else {}))
    except Exception as e:
        out["errors"][rel] = str(e)
    if m is None:
        continue
    try:
        con = sqlite3.connect(str(getattr(m, attr)))
        out["schema"][rel] = {t: [c[1] for c in con.execute(f'PRAGMA table_info("{t}")')]
                              for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        con.close()
    except Exception as e:
        out["errors"].setdefault(rel, str(e))
print(json.dumps(out))
"""
_schema_reference: dict = {}


def _probe_schema(seed: Path | None, rel: str) -> dict:
    """Run the app's own start-up on a temporary data folder (holding a copy of `seed` at `rel`)."""
    import sys, tempfile
    with tempfile.TemporaryDirectory() as td:
        if seed is not None:
            dest = Path(td) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(seed, dest)
        env = dict(os.environ, AIRGPT_DATA_DIR=td, AIRGPT_NO_BROWSER="1")
        r = subprocess.run([sys.executable, "-c", _SCHEMA_PROBE, str(Path(__file__).resolve().parent)],
                           capture_output=True, text=True, timeout=120, env=env)
        if r.returncode != 0:
            raise RuntimeError(r.stderr[-300:])
        return json.loads(r.stdout.strip().splitlines()[-1])


# One backup may not unpack to more than this: the larger of 1 GiB and four times the data folder.
_RESTORE_MIN_CAP = 1 << 30
_RESTORE_CAP_FACTOR = 4
_RESTORE_MAX_PATH = 4096
_RESTORE_MAX_SEGMENT = 255


def _db_refusal(path: Path, rel: str) -> str:
    """'' when the database file is sound and fits what the app needs, else a short reason.
    Missing tables are fine (the app creates them at start). A known table that is present must
    end up with every column the app gives it, once the app's own upgrade steps have run."""
    try:
        with open(path, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return "it is not a database file"
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return "it is damaged"
            have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
    except Exception:
        return "it is not a working database"
    key = next((k for k in _RESTORE_DB_PATHS if k == rel.lower()), None)
    if key is None:
        return ""
    try:
        if "ref" not in _schema_reference:
            _schema_reference["ref"] = _probe_schema(None, key)["schema"]
        ref = _schema_reference["ref"].get(key, {})
        known = [t for t in have if t in ref]
        if not known:
            return "it has none of the tables this app uses"
        got = _probe_schema(path, key)
    except Exception:
        return "it could not be checked against this app"
    if key in got["errors"]:
        return "its tables do not have the columns this app needs"
    bad = [t for t in known if not set(ref[t]) <= set(got["schema"].get(key, {}).get(t, []))]
    if bad:
        return "its table " + ", ".join(sorted(bad)) + " does not have the columns this app needs"
    return ""


def _restore_package(blob: bytes) -> tuple[int, dict]:
    """Restore a backup zip into DATA_DIR. Returns (http status, answer).
    Plans first (nothing written), saves the current data as pre-restore-<time>.zip,
    writes every file to a temporary name, then renames them into place."""
    import zipfile
    data_root = DATA_DIR.resolve()
    skipped: list[dict] = []
    plan: list[tuple[str, Path]] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        return 400, {"error": "That file is not a backup zip."}
    with zf:
        for name in zf.namelist():
            norm = name.replace("\\", "/")
            if norm.endswith("/") or norm == "MANIFEST.json":
                continue
            if any(seg in ("", ".", "..") for seg in norm.split("/")) or norm.startswith("/") or ":" in norm:
                skipped.append({"file": name, "why": "unsafe path"})
                continue
            if len(norm) > _RESTORE_MAX_PATH or any(len(seg) > _RESTORE_MAX_SEGMENT for seg in norm.split("/")):
                return 400, {"error": "This backup has a file name that is too long to restore. Nothing was changed."}
            if norm == "env.local":
                skipped.append({"file": name, "why": "API keys are never restored from a backup; yours here stay as they are"})
                continue
            if not norm.startswith("data/"):
                skipped.append({"file": name, "why": "not part of the data folder"})
                continue
            rel = norm[len("data/"):]
            target = DATA_DIR / rel
            try:
                target.resolve().relative_to(data_root)
            except (ValueError, OSError):
                skipped.append({"file": name, "why": "outside the data folder"})
                continue
            why = _alias_reason(rel)
            if why:
                skipped.append({"file": name, "why": why})
                continue
            secret = next((k for k in _BACKUP_SECRET_FILES if k.lower() == rel.rstrip(" .").lower()), None)  # Windows drops trailing dots and spaces
            if "/" not in rel and secret:
                skipped.append({"file": name, "why": f"{_BACKUP_SECRET_FILES[secret]} stay as they are on this PC"})
                continue
            if "/" not in rel and rel.casefold().startswith(_RESTORE_CONTROL_PREFIXES):
                skipped.append({"file": name, "why": "it controls who can reach this PC, so it stays as it is here"})
                continue
            if _is_safety_zip(target):
                skipped.append({"file": name, "why": "an earlier safety copy"})
                continue
            plan.append((name, target))
        if not plan:
            return 400, {"error": "That backup has no data to restore.", "skipped": skipped}
        # A file and a folder with one name cannot both be restored, here or against what is on disk.
        names = {t.relative_to(DATA_DIR).as_posix().lower() for _, t in plan}
        for _, t in plan:
            r = t.relative_to(DATA_DIR)
            clash = any("/".join(r.parts[:i]).lower() in names for i in range(1, len(r.parts))) \
                or (t.is_dir() and not t.is_symlink()) \
                or any(a.is_file() for a in t.parents if a != DATA_DIR and DATA_DIR in a.parents)
            if clash:
                return 400, {"error": f"This backup cannot be restored: \"{r.as_posix()}\" is a file in one place and a folder in another. Nothing was changed.", "skipped": skipped}
        # Room first: the safety copy plus the restored files must fit on the disk.
        need = sum(zf.getinfo(n).file_size for n, _ in plan)
        have_now = 0
        try:
            have_now = sum(f.stat().st_size for f in DATA_DIR.rglob("*") if f.is_file())
        except OSError:
            pass
        cap = max(_RESTORE_MIN_CAP, _RESTORE_CAP_FACTOR * have_now)
        if need > cap:
            return 400, {"error": "This backup unpacks to far more data than this PC holds, so it was not restored. Nothing was changed.", "skipped": skipped}
        try:
            need += have_now
            free = shutil.disk_usage(DATA_DIR if DATA_DIR.is_dir() else DATA_DIR.parent).free
            if need > free:
                return 400, {"error": "There is not enough free space on this PC to restore that backup safely. Nothing was changed.", "skipped": skipped}
        except OSError:
            pass
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        safety = DATA_DIR / f"pre-restore-{stamp}.zip"
        n = 1
        while safety.exists():  # two restores in one second must not overwrite the first copy
            n += 1
            safety = DATA_DIR / f"pre-restore-{stamp}-{n}.zip"
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(safety, "w", zipfile.ZIP_DEFLATED) as sz:
                _zip_data_folder(sz, for_backup=False)
        except Exception as e:
            try:
                safety.unlink()
            except OSError:
                pass
            return 500, {"error": f"Could not save a copy of your current data first, so nothing was changed ({e})."}
        tmps: list[tuple[Path, Path]] = []
        made_dirs: list[Path] = []
        swapped: list[tuple[str, Path, bool]] = []
        written = 0

        def _undo_stage():
            for tmp, _ in tmps:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            for d in reversed(made_dirs):
                try:
                    d.rmdir()
                except OSError:
                    pass
        try:
            for name, target in plan:
                missing = [a for a in reversed(target.parents) if a != DATA_DIR and DATA_DIR in a.parents and not a.exists()]
                target.parent.mkdir(parents=True, exist_ok=True)
                made_dirs.extend(missing)
                tmp = target.with_name(target.name + ".restoring")
                tmps.append((tmp, target))
                # Count what is really written: a zip can state a small size and unpack to a huge one.
                with zf.open(name) as src, open(tmp, "wb") as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > cap:
                            _undo_stage()
                            return 400, {"error": "This backup unpacks to far more data than this PC holds, so it was not restored. Nothing was changed. "
                                                  f"Your data was also saved to {safety}.", "safety_copy": str(safety), "skipped": skipped}
                        dst.write(chunk)
                if target.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                    why = _db_refusal(tmp, target.relative_to(DATA_DIR).as_posix())
                    if why:
                        _undo_stage()
                        return 400, {"error": f"\"{name}\" in this backup is not a usable database ({why}), so nothing was changed. "
                                              f"Your data was also saved to {safety}.", "safety_copy": str(safety), "skipped": skipped}
        except Exception as e:
            _undo_stage()
            return 500, {"error": f"Restore stopped before changing anything ({e}). Your data was also saved to {safety}.", "safety_copy": str(safety)}
        try:
            with db._lock:
                for (tmp, target), (name, _) in zip(tmps, plan):
                    existed = target.is_file()
                    if app_auth:
                        app_auth._swap(tmp, target)
                    else:
                        os.replace(tmp, target)
                    swapped.append((name, target, existed))
        except Exception as e:
            # Put every file already swapped back from the safety copy, remove what was new.
            back_ok = True
            try:
                with zipfile.ZipFile(safety) as sz:
                    for name, target, existed in swapped:
                        try:
                            if existed:
                                tmp = target.with_name(target.name + ".restoring")
                                with sz.open("data/" + target.relative_to(DATA_DIR).as_posix()) as src, open(tmp, "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                (app_auth._swap if app_auth else os.replace)(tmp, target)
                            else:
                                target.unlink()
                        except Exception:
                            back_ok = False
            except Exception:
                back_ok = False
            _undo_stage()
            return 500, {"error": (f"The restore failed part way ({e}). " + ("Everything was put back as it was. " if back_ok else
                         "Some files could not be put back, so open the safety copy to recover them. ") + f"Your data from before is saved in {safety}."),
                         "safety_copy": str(safety)}
    # An older backup may lack tables or columns the app adds at start-up. The app is already running, so
    # run those steps now on the restored files (otherwise chats answer 500 until the next restart).
    upgrade_note = ""
    try:
        db.init_db()
        import agent_store, memory_index
        agent_store.init()
        memory_index.init()
    except Exception as e:
        print(f"[restore] upgrade after restore failed: {e}")
        upgrade_note = "Restart the app so it can finish updating the restored data. "
    return 200, {
        "ok": True,
        "restored": len(tmps),
        "skipped": skipped,
        "safety_copy": str(safety),
        "message": (
            f"Restored {len(tmps)} files. Chats made after this backup were replaced. " + upgrade_note
            + (f"Skipped {len(skipped)} (see the list). " if skipped else "")
            + f"Your data from before was saved to {safety}."
        ),
    }


# The Windows clipboard is a single global lock held per-thread. The 0.35s
# poller and the HTTP handler threads must never race for it, and nothing slow
# may run while it is held: a stuck holder breaks Ctrl+C for every app on the
# machine (observed: OpenClipboard 0/20, GetOpenClipboardWindow NULL, capture
# dead for 48 minutes).
_CLIPBOARD_LOCK = threading.Lock()
_clip_open_fail_logged = 0.0


def _open_clipboard(win32clipboard, *, attempts: int = 3) -> bool:
    """Open with bounded retry. Never silently swallow a persistent failure."""
    global _clip_open_fail_logged
    last = None
    for i in range(attempts):
        try:
            win32clipboard.OpenClipboard(None)
            return True
        except Exception as e:  # another app owns it for a moment
            last = e
            time.sleep(0.05 * (i + 1))
    now = time.time()
    if now - _clip_open_fail_logged > 60:
        _clip_open_fail_logged = now
        print(f"[clipboard] cannot open (holder busy or stuck): {last}")
    return False


def read_clipboard():
    try:
        import win32clipboard
        import win32con
        from PIL import Image
    except ImportError:
        return "", None, None

    kind = None
    payload = None
    text = None
    # Phase 1: hold the OS lock only long enough to copy bytes out.
    with _CLIPBOARD_LOCK:
        if not _open_clipboard(win32clipboard):
            return "", None, None
        try:
            for fmt_name in ("PNG", "JFIF"):
                fmt = win32clipboard.RegisterClipboardFormat(fmt_name)
                if win32clipboard.IsClipboardFormatAvailable(fmt):
                    raw = win32clipboard.GetClipboardData(fmt)
                    if raw and len(raw) > 80:
                        kind, payload = "encoded", bytes(raw)
                        break
            if kind is None and win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_DIB):
                kind = "dib"
                payload = bytes(win32clipboard.GetClipboardData(win32clipboard.CF_DIB))
            if kind is None and win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                t = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                if t and str(t).strip():
                    kind, text = "text", str(t)
        except Exception:
            pass
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

    # Phase 2: decode / re-encode with the OS lock released.
    if kind == "encoded":
        return "image", payload, None
    if kind == "dib" and payload:
        try:
            _, _, _, _, _, off = struct.unpack("<LLLLLL", payload[:24])
            bmp = (
                b"BM"
                + struct.pack("<I", len(payload) + 14)
                + b"\0\0\0\0"
                + struct.pack("<I", 14 + off)
                + payload
            )
            img = Image.open(io.BytesIO(bmp))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="PNG", optimize=True)
            return "image", buf.getvalue(), None
        except Exception:
            return "", None, None
    if kind == "text":
        return "text", None, text
    return "", None, None


CLIPBOARD_SNIP_DEFER_SEC = 1.2


def suppress_clipboard_watch(seconds: float = 5.0) -> None:
    global _suppress_clipboard_until
    _suppress_clipboard_until = time.time() + seconds


def write_clipboard_text(text: str) -> bool:
    global _last_text_hash
    try:
        import win32clipboard
        import win32con
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        suppress_clipboard_watch(5.0)
        with _CLIPBOARD_LOCK:
            if not _open_clipboard(win32clipboard):
                return False
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            finally:
                # Without this, a SetClipboardData failure leaks the global
                # clipboard lock for the life of the process.
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass
        _last_text_hash = h
        # Reserve hash so watcher does not re-ingest our own write
        db.claim_hash(h)
        return True
    except Exception as e:
        print(f"[clipboard] write text: {e}")
        return False


def write_clipboard_image(data: bytes) -> bool:
    global _last_img_hash
    try:
        import win32clipboard
        from PIL import Image
        if not data:
            return False
        data = _normalize_image_bytes(data)
        h = _image_content_hash(data)
        im = Image.open(io.BytesIO(data))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "BMP")
        dib = buf.getvalue()[14:]
        buf.close()
        suppress_clipboard_watch(5.0)
        _last_img_hash = h
        # Claim before SetClipboardData so a racing watcher cannot publish a replica
        db.claim_hash(h)
        with _CLIPBOARD_LOCK:
            if not _open_clipboard(win32clipboard):
                return False
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib)
            finally:
                # Without this, a SetClipboardData failure leaks the global
                # clipboard lock for the life of the process.
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass
        return True
    except Exception as e:
        print(f"[clipboard] write image: {e}")
        return False


def copy_message_to_clipboard(msg: dict | None) -> str:
    if not msg:
        return ""
    if msg.get("kind") == "text" and msg.get("text"):
        return "text" if write_clipboard_text(msg["text"]) else ""
    if msg.get("kind") == "image":
        p = _image_file_path(msg)
        if p:
            return "image" if write_clipboard_image(p.read_bytes()) else ""
    if msg.get("text"):
        return "text" if write_clipboard_text(msg["text"]) else ""
    return ""


def clipboard_loop():
    global _last_img_hash, _last_text_hash
    while True:
        try:
            if time.time() < _suppress_clipboard_until:
                time.sleep(0.25)
                continue
            kind, img, text = read_clipboard()
            if kind == "image" and img:
                img = _normalize_image_bytes(img)
                h = _image_content_hash(img)
                if h == _last_img_hash or db.hash_seen(h):
                    _last_img_hash = h
                else:
                    as_shot = bool(
                        _client_ai_enabled and AI_AUTO and ai_engine and _looks_like_screenshot(img)
                    )
                    if as_shot:
                        # Prefer Screenshots folder watcher; only publish if folder never claims
                        time.sleep(CLIPBOARD_SNIP_DEFER_SEC)
                        if time.time() < _suppress_clipboard_until or h == _last_img_hash or db.hash_seen(h):
                            _last_img_hash = h
                        else:
                            _last_img_hash = h
                            r = post_capture_image(
                                "127.0.0.1", hostname(), img,
                                f"snip_{datetime.now():%H%M%S}.png", "screenshot",
                                with_ai=True,
                            )
                            if r:
                                print("[clip] clipboard snip → AI Screenshot Chat")
                            else:
                                print("[clip] clipboard snip skipped (folder/claim won)")
                    else:
                        _last_img_hash = h
                        r = post_capture_image(
                            "127.0.0.1", hostname(), img,
                            f"clipboard_{datetime.now():%H%M%S}.png", "clipboard",
                            with_ai=False,  # plain clipboard image → daily Images chat
                        )
                        if r:
                            print("[clip] new clipboard image → daily image chat")
            elif kind == "text" and text:
                h = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if h == _last_text_hash or db.hash_seen(h):
                    pass
                else:
                    _last_text_hash = h
                    daily = db.get_or_create_daily_text_session()
                    r = post_message(
                        "127.0.0.1", hostname(), text=text, source="clipboard",
                        session_id=daily["id"],
                    )
                    if r:
                        print("[clip] new clipboard text → daily text chat")
        except Exception as e:
            print(f"[clipboard] {e}")
        time.sleep(CLIPBOARD_POLL)


def screenshot_loop():
    global _last_img_hash
    while True:
        try:
            now = time.time()
            for folder in SCREENSHOT_DIRS:
                if not folder.is_dir():
                    continue
                for f in list(folder.glob("*.png")) + list(folder.glob("*.jpg")):
                    mtime = f.stat().st_mtime
                    if now - mtime > 120:
                        continue
                    key = str(f)
                    if _seen_ss.get(key) == mtime:
                        continue
                    # Normalize before post so clipboard/screenshot share the same bytes / hash
                    try:
                        data = _normalize_image_bytes(f.read_bytes())
                    except OSError:
                        continue  # file still writing — retry next poll
                    h = _image_content_hash(data)
                    _seen_ss[key] = mtime
                    if h == _last_img_hash or db.hash_seen(h):
                        _last_img_hash = h
                        continue
                    r = post_capture_image("127.0.0.1", hostname(), data, f.name, "screenshot")
                    if r:
                        _last_img_hash = h
                        suppress_clipboard_watch(5.0)
                        print(f"[clip] screenshot → AI Screenshot Chat: {f.name}")
                    else:
                        _last_img_hash = h
                        print(f"[clip] screenshot skipped (hash already published): {f.name}")
        except Exception as e:
            print(f"[screenshot] {e}")
        time.sleep(2)


def _parse_multipart(body: bytes, ctype: str) -> dict:
    m = re.search(r"boundary=(.+)", ctype)
    if not m:
        return {}
    b = m.group(1).strip().encode().strip(b'"')
    out = {}
    for part in body.split(b"--" + b):
        if not part or part in (b"--\r\n", b"--"):
            continue
        chunk = part[2:] if part.startswith(b"\r\n") else part
        sep = chunk.find(b"\r\n\r\n")
        if sep < 0:
            continue
        hdr = chunk[:sep].decode("utf-8", errors="replace")
        data = chunk[sep + 4:]
        if data.endswith(b"\r\n"):
            data = data[:-2]
        nm = re.search(r'name="([^"]+)"', hdr)
        fm = re.search(r'filename="([^"]*)"', hdr)
        if not nm:
            continue
        field = nm.group(1)
        if fm is not None or "filename=" in hdr.lower():
            fname = fm.group(1) if fm else ""
            if not fname:
                ct_m = re.search(r"Content-Type:\s*([^\r\n;]+)", hdr, re.I)
                mime = (ct_m.group(1).strip() if ct_m else "") or "application/octet-stream"
                ext = mimetypes.guess_extension(mime) or ".bin"
                if ext == ".jpe":
                    ext = ".jpg"
                fname = f"upload{ext}"
            out[field] = {"filename": fname, "data": data}
        else:
            out[field] = data.decode("utf-8", errors="replace")
    return out


_FIREWALL_RULE_NAMES = (
    "AirGPT LAN Inbound 8765",
    "ClipDrop LAN Port 8765",
    "ClipDrop 8765",
)


def firewall_rule_exists() -> bool:
    try:
        for name in _FIREWALL_RULE_NAMES:
            r = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
                capture_output=True, text=True, timeout=6,
            )
            if r.returncode == 0 and "8765" in (r.stdout or ""):
                return True
    except Exception:
        pass
    return False


def try_private_network() -> bool:
    """Set active WiFi/Ethernet to Private so Windows allows LAN inbound."""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "$p = Get-NetConnectionProfile | Where-Object {"
             " $_.IPv4Connectivity -eq 'Internet' -or $_.IPv4Connectivity -eq 'LocalNetwork' }; "
             "foreach ($n in $p) { if ($n.NetworkCategory -ne 'Private') { "
             " Set-NetConnectionProfile -InterfaceIndex $n.InterfaceIndex -NetworkCategory Private } }"],
            capture_output=True, text=True, timeout=12,
        )
        return r.returncode == 0
    except Exception:
        return False


def try_firewall() -> str:
    if firewall_rule_exists():
        try_private_network()
        return "ok"
    rules = [
        ("AirGPT LAN Inbound 8765", "in"),
        ("AirGPT LAN Outbound 8765", "out"),
        ("ClipDrop LAN Port 8765", "in"),
        ("ClipDrop 8765", "in"),
    ]
    added = 0
    try:
        for name, direction in rules:
            r = subprocess.run(
                ["netsh", "advfirewall", "firewall", "add", "rule", f"name={name}",
                 f"dir={direction}", "action=allow", "protocol=TCP", f"localport={PORT}",
                 "profile=private,public,domain"],
                capture_output=True, text=True, timeout=8,
            )
            if r.returncode == 0:
                added += 1
        if added or firewall_rule_exists():
            try_private_network()
            return "ok"
        return "run allow_firewall.ps1 as Admin"
    except Exception as e:
        return str(e)[:60]


def refresh_firewall_status() -> str:
    global _firewall_status
    if firewall_rule_exists():
        _firewall_status = "ok"
    return _firewall_status


_cortex_info_cache: dict = {"ts": 0.0, "quick": None, "full": None}


_asset_cache: dict[str, tuple[float, int, bytes, str]] = {}
_asset_gzip: dict[str, bytes] = {}


def _cached_asset(p: Path) -> tuple[bytes, str]:
    """File bytes + a content ETag, re-read only when mtime or size changes."""
    key = str(p)
    st = p.stat()
    hit = _asset_cache.get(key)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2], hit[3]
    body = p.read_bytes()
    etag = '"%s"' % hashlib.sha256(body).hexdigest()[:20]
    _asset_cache[key] = (st.st_mtime, st.st_size, body, etag)
    _asset_gzip.pop(etag, None)
    return body, etag


def _maybe_gzip(body: bytes, accept: str) -> tuple[bytes, str]:
    """Gzip when the client accepts it and it is worth the CPU."""
    if "gzip" not in (accept or "").lower() or len(body) < 1024:
        return body, ""
    etag = '"%s"' % hashlib.sha256(body).hexdigest()[:20]
    cached = _asset_gzip.get(etag)
    if cached is None:
        import gzip as _gzip

        cached = _gzip.compress(body, 6)
        # Only worth serving if it actually got smaller.
        if len(cached) >= len(body):
            cached = b""
        _asset_gzip[etag] = cached
    return (cached, "gzip") if cached else (body, "")


def _with_deadline(fn, default, timeout: float = 2.0):
    """Run fn in a worker; return default if it exceeds timeout (never block /api/info).

    The `with ThreadPoolExecutor(...)` form did not honour the timeout at all: leaving
    the block calls shutdown(wait=True), which waits for the very task the timeout
    just gave up on. `/api/info` blocked for the full duration of whatever it wrapped
    no matter what deadline was passed - the docstring above was describing behaviour
    the code did not have.
    """
    import concurrent.futures

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn).result(timeout=timeout)
    except Exception:
        return default
    finally:
        # wait=False is the whole point: abandon the straggler, do not join it.
        pool.shutdown(wait=False)


# What /api/hosting answers while a cold backend fan-out is still in flight. Say
# "checking", never "offline": a slow probe is not a dead backend, and the poll
# 8s later gets the real verdict off hosting.py's warmed cache.
_HOSTING_PENDING: dict = {
    "ok": True,
    "pending": True,
    "ollama": {"ok": False, "status": "checking"},
    "vllm": {"ok": False, "status": "checking"},
    "sglang": {"ok": False, "status": "checking"},
    "colibri": {"ok": False, "status": "checking"},
    "collaboration": {"note": "Checking backend health…"},
}


def _cortex_info_compute(*, quick: bool = False) -> dict:
    """Hits the Cortex sidecar. Background only -- never the /api/info thread."""
    key = "quick" if quick else "full"
    try:
        import cortex_client
        info = dict(cortex_client.health() or {})
        if not quick:
            try:
                info["audit_sample"] = cortex_client.audit_tail(8)
            except Exception:
                info.setdefault("audit_sample", [])
            try:
                info["ledger_verify"] = cortex_client.verify_ledger()
            except Exception:
                info.setdefault("ledger_verify", {"ok": False})
        else:
            info.setdefault("audit_sample", [])
            info.setdefault("ledger_verify", {"ok": False})
        if info.get("ok") and not info.get("status"):
            info["status"] = "live"
        _cortex_info_cache["ts"] = time.time()
        _cortex_info_cache[key] = dict(info)
        return info
    except Exception:
        info = {"ok": False, "status": "unavailable", "audit_sample": [], "ledger_verify": {"ok": False}}
        _cortex_info_cache["ts"] = time.time()
        _cortex_info_cache[key] = dict(info)
        return info


def _cortex_info(*, quick: bool = False) -> dict:
    """Cached Cortex snapshot. A hung :8011 must not stall /api/info."""
    now = time.time()
    key = "quick" if quick else "full"
    cached = _cortex_info_cache.get(key)
    ttl = 8.0 if quick else 15.0
    if cached and now - float(_cortex_info_cache["ts"]) < ttl:
        return dict(cached)
    _kick_once("cortex-info", lambda: _cortex_info_compute(quick=quick))
    if cached:
        return dict(cached)
    return {
        "ok": False,
        "status": "checking",
        "audit_sample": [],
        "ledger_verify": {"ok": False},
        "pending": True,
    }


# --- HOST-DEMO-03 tunnel wall-clock budgets -------------------------------------
# Nothing here bounded time. _probe_tunnel_url ran 24 attempts x (6s urlopen + 2s
# sleep) = up to ~192s for one doomed candidate; the four read windows alone totalled
# ~172s per pass and tunnel_worker made two passes. "No provider is reachable" took
# roughly six minutes to say, which the founder reads as a hang, not as an answer
# (R-0011). Everything below is sized so a sweep either succeeds or reports.
#
# Per-provider slice for reading stdout until a forwarding URL appears. Sized from
# what each provider actually costs to start: npx has to cold-start localtunnel out
# of the registry, so it gets the widest slice; the two ssh providers print their
# banner within a couple of seconds or never; cloudflared answers in single digits
# unless it is rate-limited, in which case it says so immediately. R-0005: these are
# the slow-but-still-working ceiling, not the typical case - a provider that is going
# to work is comfortably inside its slice.
TUNNEL_PROVIDER_BUDGET = {
    "cloudflared": 30.0,
    "localhost.run": 20.0,
    "localtunnel": 25.0,
    "serveo.net": 20.0,
}
# Wall clock for the whole sweep, probes included. 90s fits one honest pass over all
# four providers (30+20+25+20 = 95, the tail clamped by whatever is left).
TUNNEL_SWEEP_BUDGET = 90.0
# Below this there is no honest attempt left to make. Say "not tried" rather than
# starting a provider we are about to cut off mid-handshake.
TUNNEL_MIN_SLICE = 8.0
# Breather between providers so a rate-limiter sees a gap, skipped once the budget
# is thin - it is dead time, and dead time is the thing being bounded.
TUNNEL_PROVIDER_GAP = 2.0
# Reachability budget for a URL that has just been printed. The probe leaves this PC,
# reaches the provider edge and comes back in. trycloudflare often answers HTTP 530
# until the edge registers the origin (~10-30s), so this is registration headroom,
# not a hang. Gate: tests/test_tunnel_bounded_report.py caps this at 30s.
TUNNEL_PROBE_BUDGET = 30.0

# Per-provider outcomes of the current/last sweep, published on /api/info.
_tunnel_attempts: list[dict] = []
# Monotonic wall-clock deadline of the sweep in flight; 0.0 when none is.
_tunnel_deadline: dict = {"at": 0.0}


def _probe_budget() -> float:
    """Probe budget for a URL that just appeared, clamped by the sweep's wall clock.

    Never returns zero: handing a working tunnel a 0s probe would reject it, and a
    control that refuses working work is a failure, not a win (R-0005).
    """
    at = float(_tunnel_deadline.get("at") or 0.0)
    if not at:
        return TUNNEL_PROBE_BUDGET
    return max(4.0, min(TUNNEL_PROBE_BUDGET, at - time.monotonic()))


def _attempt(provider: str, ok: bool, reason: str, url: str = "", started: float = 0.0) -> dict:
    """One provider's outcome, in the shape /api/info publishes."""
    return {
        "provider": provider,
        "ok": ok,
        "reason": reason,
        "url": url,
        "elapsed_s": round(time.monotonic() - started, 1) if started else 0.0,
    }


def _record_attempt(res: dict, attempt: int = 1) -> dict:
    res["attempt"] = attempt
    with _tunnel_lock:
        _tunnel_attempts.append(res)
    return res


def _no_url_reason(proc: subprocess.Popen, started: float) -> str:
    """Why a read window closed without a forwarding URL - exit vs. silence."""
    waited = time.monotonic() - started
    code = proc.poll()
    if code is not None:
        return f"process exited (code {code}) after {waited:.0f}s without printing a forwarding URL"
    return f"no forwarding URL printed in {waited:.0f}s"


def _probe_get_json(url: str, timeout: float) -> dict:
    """GET `url` as JSON. Prefer IPv4 when system getaddrinfo(AF_UNSPEC) 11001s.

    Observed on this host: nslookup A-records for *.trycloudflare.com succeed
    while urllib urlopen raises URLError Errno 11001 getaddrinfo failed, so a
    printed forwarding URL never passed /api/probe (HOST-DEMO-03).
    """
    import ssl
    import urllib.error
    import urllib.request
    from urllib.parse import urlparse

    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except (OSError, urllib.error.URLError) as e:
        msg = str(e)
        if "11001" not in msg and "getaddrinfo" not in msg.lower():
            raise
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    ip = infos[0][4][0]
    sock = socket.create_connection((ip, port), timeout=timeout)
    try:
        if parsed.scheme == "https":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        raw = b""
        while True:
            chunk = sock.recv(8192)
            if not chunk:
                break
            raw += chunk
    finally:
        try:
            sock.close()
        except OSError:
            pass
    header, _, body = raw.partition(b"\r\n\r\n")
    status_line = header.split(b"\r\n", 1)[0].decode("ascii", "replace")
    parts = status_line.split(" ", 2)
    code = int(parts[1]) if len(parts) > 1 else 0
    if code != 200:
        raise OSError(f"HTTP Error {code}: {status_line[:80]}")
    return json.loads(body)


def _probe_tunnel_url(url: str, attempts: int = 8, delay: float = 1.5,
                      timeout: float = 5.0, budget: float = TUNNEL_PROBE_BUDGET) -> tuple[bool, str]:
    """Does `url` route back to us? Returns (ok, reason) - the reason goes on the wire."""
    deadline = time.monotonic() + max(1.0, budget)
    why = "no probe attempt fitted in the budget"
    tried = 0
    while tried < attempts and time.monotonic() < deadline:
        tried += 1
        try:
            data = _probe_get_json(f"{url.rstrip('/')}/api/probe", timeout)
            if data.get("ok") is True:
                return True, "ok"
            why = "answered /api/probe without ok:true"
        except Exception as e:
            why = f"{type(e).__name__}: {str(e)[:90]}"
        wait = 3.0 if ("HTTP Error 530" in why or "getaddrinfo" in why or "11001" in why) else delay
        if time.monotonic() + wait >= deadline:
            break
        time.sleep(wait)
    return False, f"{why} ({tried} probe attempts, {budget:.0f}s budget)"


def _tunnel_provider_label() -> str:
    p = str(_tunnel.get("provider") or "").strip()
    if p:
        return p
    url = str(_tunnel.get("url") or "")
    if "trycloudflare.com" in url:
        return "cloudflared"
    if "loca.lt" in url:
        return "localtunnel"
    if "lhr.life" in url or "localhost.run" in url:
        return "localhost.run"
    if "serveo.net" in url:
        return "serveo.net"
    return ""


def _set_tunnel(url: str, provider: str, *, probe_budget: float = TUNNEL_PROBE_BUDGET) -> tuple[bool, str]:
    """Adopt `url` if it probes clean. Returns (ok, reason); the reason is reported,
    not just printed - a rejection the founder cannot see is the R-0011 shape."""
    ok, why = _probe_tunnel_url(url, budget=probe_budget)
    if not ok:
        reason = f"{url} did not pass /api/probe - {why}"
        _tunnel.update(url="", provider="", status=f"{provider} unreachable", error=reason, healthy=False)
        bump_sync()
        print(f"[tunnel] rejected {provider}: {reason}")
        return False, reason
    _tunnel.update(url=url, provider=provider, status="ready", error="", healthy=True, started_at=time.time())
    _qr_join_cache.clear()
    bump_sync()
    # Never let the console codec unwind a successful adopt. cp1252 print of
    # "ready -> UI sync" used to raise UnicodeEncodeError after _tunnel was
    # already ready; the worker then recorded a failure and killed cloudflared.
    try:
        print(f"[tunnel] ready -> UI sync: {url}")
    except UnicodeEncodeError:
        print("[tunnel] ready UI sync")
    return True, "ok"


def tunnel_health_loop():
    global _health_fails
    import urllib.request

    # Backoff for the "no tunnel at all" case. tunnel_worker sweeps its four providers
    # twice and then sets status=failed and stops forever, and the health check below
    # only runs when a URL exists — so a tunnel that failed to come up stayed dead
    # until somebody noticed and pressed Restart Tunnel. Cloudflare rate-limits quick
    # tunnels, so retry slowly rather than hammering: 1m, 2m, 4m … capped at 15m.
    retry_at = 0.0
    retry_delay = 60.0
    RETRY_MAX = 900.0

    while True:
        url = _tunnel.get("url")
        if not url:
            status = str(_tunnel.get("status") or "")
            # "_set_tunnel" stamps "{provider} unreachable" on a failed probe
            # while tunnel_worker is still walking the rest of the sweep.
            # Treating that as idle stacked a second worker and killed the
            # next provider's ssh/npx mid-handshake (localhost.run then
            # RemoteDisconnected). Only an actual finished sweep is idle.
            idle = status in ("", "failed")
            if idle and time.monotonic() >= retry_at:
                retry_at = time.monotonic() + retry_delay
                print(f"[tunnel] down - retrying (next attempt in {retry_delay / 60:.0f}m if this fails)")
                retry_delay = min(retry_delay * 2, RETRY_MAX)
                restart_tunnel()
            time.sleep(15)
            continue
        retry_delay = 60.0  # a live URL resets the ramp
        retry_at = 0.0
        healthy = False
        if url:
            try:
                healthy = _probe_get_json(f"{url.rstrip('/')}/api/probe", 6).get("ok") is True
            except Exception:
                healthy = False
        _tunnel["healthy"] = healthy
        if url and not healthy:
            _health_fails += 1
            if _tunnel.get("status") == "ready":
                _tunnel["status"] = "degraded"
            if _health_fails >= 3:
                print("[tunnel] unhealthy - auto-restarting tunnel")
                _health_fails = 0
                restart_tunnel()
        elif url and healthy:
            _health_fails = 0
            _tunnel["status"] = "ready"
        time.sleep(15)


# Subdomains a provider prints in its startup banner that are not the forwarding
# URL. localhost.run announces its admin console (https://admin.localhost.run)
# several lines before the real *.lhr.life tunnel, and _read_tunnel_url used to
# return the first line matching any pattern - so the console link won every
# time, got probed, failed, and killed the ssh session before the actual URL was
# ever printed. localhost.run could therefore never succeed on any network.
# Reject the class (banner/console hostnames) rather than the one host, so the
# same shape of bug cannot land again on serveo or localtunnel.
_BANNER_LABELS = frozenset({
    "admin", "dashboard", "console", "www", "docs", "status",
    "auth", "login", "billing", "support",
})


def _is_banner_url(url: str) -> bool:
    host = re.sub(r"^https?://", "", url or "").split("/")[0].split(":")[0].lower()
    return host.split(".")[0] in _BANNER_LABELS


def _read_tunnel_url(proc: subprocess.Popen, patterns: list[str], timeout_lines: int = 120,
                     budget: float | None = None) -> str | None:
    """Read stdout for a forwarding URL. `budget` clamps the read window to whatever
    the sweep has left, so one provider cannot eat the whole wall clock."""
    _register_tunnel_proc(proc)
    lines: queue.Queue[str] = queue.Queue()

    def _reader() -> None:
        try:
            if proc.stdout:
                for line in proc.stdout:
                    lines.put(line)
        except Exception:
            pass

    threading.Thread(target=_reader, daemon=True).start()
    window = max(8.0, timeout_lines * 0.4)
    if budget is not None:
        window = max(1.0, min(window, budget))
    deadline = time.time() + window
    while time.time() < deadline:
        try:
            line = lines.get(timeout=0.4)
        except queue.Empty:
            if proc.poll() is not None:
                return None
            continue
        for pat in patterns:
            m = re.search(pat, line)
            if not m:
                continue
            cand = m.group(1)
            if _is_banner_url(cand):
                # Banner text, not a tunnel. Keep reading - the real URL is still
                # to come on a later line. Never return it and never give up here.
                print(f"[tunnel] ignoring banner URL {cand}")
                continue
            return cand
    return None


def tunnel_cloudflared(budget: float | None = None) -> dict:
    started = time.monotonic()
    exe = BIN / "cloudflared.exe"
    if not exe.is_file():
        try:
            import urllib.request
            print("[tunnel] downloading cloudflared...")
            urllib.request.urlretrieve(
                "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe", exe)
        except Exception as e:
            print(f"[tunnel] cloudflared download failed: {e}")
            return _attempt("cloudflared", False,
                            f"cloudflared.exe absent and download failed: {str(e)[:120]}", started=started)
    try:
        proc = subprocess.Popen(
            [str(exe), "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        url = _read_tunnel_url(proc, [r"(https://[a-z0-9-]+\.trycloudflare\.com)"],
                               timeout_lines=180, budget=budget)
        if url:
            _qr_join_cache.clear()
            ok, why = _set_tunnel(url, "cloudflared", probe_budget=_probe_budget())
            if ok:
                print(f"[tunnel] cloudflared: {url}")
                return _attempt("cloudflared", True, "ready", url, started)
            _kill_tunnel_procs()
            return _attempt("cloudflared", False, why, url, started)
        reason = _no_url_reason(proc, started)
        _kill_tunnel_procs()
        return _attempt("cloudflared", False, reason, started=started)
    except Exception as e:
        print(f"[tunnel] cloudflared: {e}")
        return _attempt("cloudflared", False, f"{type(e).__name__}: {str(e)[:120]}", started=started)


def tunnel_localhost_run(budget: float | None = None) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ServerAliveInterval=60",
             "-R", f"80:localhost:{PORT}", "nokey@localhost.run"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        url = _read_tunnel_url(proc, [
            r"(https://[a-zA-Z0-9.-]+\.lhr\.life)",
            r"(https://\S+\.localhost\.run)",
        ], timeout_lines=80, budget=budget)
        if url:
            ok, why = _set_tunnel(url, "localhost.run", probe_budget=_probe_budget())
            if ok:
                print(f"[tunnel] localhost.run: {url}")
                return _attempt("localhost.run", True, "ready", url, started)
            _kill_tunnel_procs()
            return _attempt("localhost.run", False, why, url, started)
        reason = _no_url_reason(proc, started)
        _kill_tunnel_procs()
        return _attempt("localhost.run", False, reason, started=started)
    except Exception as e:
        print(f"[tunnel] localhost.run: {e}")
        return _attempt("localhost.run", False, f"{type(e).__name__}: {str(e)[:120]}", started=started)


def tunnel_localtunnel(budget: float | None = None) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            ["npx", "--yes", "localtunnel", "--port", str(PORT)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, shell=True,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        url = _read_tunnel_url(proc, [r"(https://[a-z0-9-]+\.loca\.lt)"],
                               timeout_lines=90, budget=budget)
        if url:
            ok, why = _set_tunnel(url, "localtunnel", probe_budget=_probe_budget())
            if ok:
                print(f"[tunnel] localtunnel: {url}")
                return _attempt("localtunnel", True, "ready", url, started)
            _kill_tunnel_procs()
            return _attempt("localtunnel", False, why, url, started)
        reason = _no_url_reason(proc, started)
        _kill_tunnel_procs()
        return _attempt("localtunnel", False, reason, started=started)
    except Exception as e:
        print(f"[tunnel] localtunnel: {e}")
        return _attempt("localtunnel", False, f"{type(e).__name__}: {str(e)[:120]}", started=started)


def tunnel_serveo(budget: float | None = None) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ServerAliveInterval=30",
             "-R", f"80:localhost:{PORT}", "serveo.net"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        url = _read_tunnel_url(proc, [
            r"(https://[a-z0-9-]+\.serveo\.net)",
            r"(https://\S+\.serveousercontent\.com)",
        ], timeout_lines=80, budget=budget)
        if url:
            ok, why = _set_tunnel(url, "serveo.net", probe_budget=_probe_budget())
            if ok:
                print(f"[tunnel] serveo: {url}")
                return _attempt("serveo.net", True, "ready", url, started)
            _kill_tunnel_procs()
            return _attempt("serveo.net", False, why, url, started)
        reason = _no_url_reason(proc, started)
        _kill_tunnel_procs()
        return _attempt("serveo.net", False, reason, started=started)
    except Exception as e:
        print(f"[tunnel] serveo: {e}")
        return _attempt("serveo.net", False, f"{type(e).__name__}: {str(e)[:120]}", started=started)


def tunnel_worker():
    """Sweep the providers inside TUNNEL_SWEEP_BUDGET and report every outcome.

    Two things used to be missing. There was no wall clock at all - read deadlines
    alone ran ~172s per pass over two passes - and the terminal state was one
    hardcoded sentence, so the per-provider reasons that the code already knew were
    print()ed and thrown away. The phone got "All tunnels failed" and nothing else.
    Every attempt now lands in _tunnel_attempts, which /api/info publishes.
    """
    global _health_fails
    _health_fails = 0
    if not _s1_remote_open():
        _tunnel.update(
            url="", provider="", status="locked",
            error="set a host passcode before tunnel", healthy=False,
        )
        print("[tunnel] S1 locked — set a host passcode before LAN/tunnel")
        bump_sync()
        return
    with _tunnel_lock:
        _tunnel_attempts.clear()
    _tunnel.update(url="", provider="", status="starting", error="", healthy=False, last_provider="")
    deadline = time.monotonic() + TUNNEL_SWEEP_BUDGET
    _tunnel_deadline["at"] = deadline
    bump_sync()
    providers = [
        (tunnel_cloudflared, "cloudflared"),
        (tunnel_localhost_run, "localhost.run"),
        (tunnel_localtunnel, "localtunnel"),
        (tunnel_serveo, "serveo.net"),
    ]
    try:
        for attempt in range(2):
            exhausted = False
            for fn, name in providers:
                remaining = deadline - time.monotonic()
                if remaining < TUNNEL_MIN_SLICE:
                    exhausted = True
                    if attempt == 0:
                        # Named, not silently skipped: "which providers were tried"
                        # has to include the ones we ran out of clock for.
                        _record_attempt(_attempt(
                            name, False,
                            f"not tried - {TUNNEL_SWEEP_BUDGET:.0f}s sweep budget spent on earlier providers"),
                            attempt + 1)
                    continue
                _tunnel.update(
                    status=f"trying {name}" + (f" (retry {attempt + 1})" if attempt else ""),
                    last_provider=name,
                )
                bump_sync()
                print(f"[tunnel] {_tunnel['status']}")
                res = _record_attempt(
                    fn(budget=min(TUNNEL_PROVIDER_BUDGET.get(name, 20.0), remaining)), attempt + 1)
                if res.get("ok"):
                    return
                print(f"[tunnel] {name} failed: {res.get('reason')}")
                if TUNNEL_PROVIDER_GAP and deadline - time.monotonic() >= TUNNEL_MIN_SLICE:
                    time.sleep(TUNNEL_PROVIDER_GAP)
            if exhausted or deadline - time.monotonic() < TUNNEL_MIN_SLICE:
                break
    finally:
        _tunnel_deadline["at"] = 0.0
    with _tunnel_lock:
        # One line per provider - its last word, not one line per attempt.
        last: dict[str, str] = {}
        for a in _tunnel_attempts:
            last[a["provider"]] = a["reason"]
    summary = "; ".join(f"{p}: {why}" for p, why in last.items())
    _tunnel.update(
        url="", provider="",
        status="failed",
        error=(f"No tunnel provider reachable within {TUNNEL_SWEEP_BUDGET:.0f}s — {summary}"
               " · Use LAN/hotspot or press Restart Tunnel.")[:900],
        healthy=False,
    )
    bump_sync()


def _rag_rebuild_paths(srcs: list) -> list:
    """Paths to re-ingest for a full rebuild. Live original, then Docs original
    (#34), then the extracted .txt blob so a rebuild never silently drops sources."""
    from rag import ingest as rag_ingest

    return rag_ingest.rebuild_source_paths(srcs)


def _rag_sheet_rows(blob: str, start: int, end: int) -> tuple[str, int, int] | None:
    """(sheet, first data row, last data row) for a span of a table's extracted text.

    A workbook is stored as ``## Sheet: Name`` then the column row, then one line per
    row, so the span's lines can be counted. Rows count below the header, the same
    way the answer's "98 of 400 rows" does. None when the span is not in a sheet."""
    last = None
    for m in re.finditer(r"^## (.*)$", blob, re.M):
        if m.start() > start:
            break
        last = m
    if not last or not last.group(1).startswith("Sheet:"):
        return None
    nl = blob.find("\n", last.end() + 1)  # end of the column row
    first_data = nl + 1 if nl >= 0 else len(blob)
    if end <= first_data:
        return None
    first = blob.count("\n", first_data, max(start, first_data)) + 1
    last_row = blob.count("\n", first_data, max(end - 1, first_data)) + 1
    return last.group(1)[len("Sheet:"):].strip(), first, max(first, last_row)


def _rag_passage(chunk_id: int, around: int = 3) -> dict | None:
    """One cited passage with a few lines before and after, for the answer's viewer.

    Read-only. Everything comes from the space's own rows and its stored text copy;
    nothing the client sends is used as a path."""
    from rag import reveal as rag_reveal
    from rag import store as rag_store

    ch = rag_store.get_chunk(int(chunk_id))
    if not ch:
        return None
    src = rag_store.get_source(int(ch.get("source_id") or 0)) or {}
    # The model is shown the surrounding (parent) passage of a hit, so that is what opens;
    # showing only the narrow matching piece could miss the lines the answer used.
    par = rag_store.get_chunk(int(ch.get("parent_id") or 0)) if ch.get("parent_id") else None
    if par and int(par.get("source_id") or 0) == int(ch.get("source_id") or 0):
        ch = par
    meta = src.get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    start, end = int(ch.get("span_start") or 0), int(ch.get("span_end") or 0)
    before = after = ""
    sheet = rows = None
    blob = ""
    try:
        bp = Path(str(meta.get("blob") or ""))
        if bp.is_file():
            blob = bp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        blob = ""
    if blob and 0 <= start < end <= len(blob):
        n = max(0, min(int(around), 8))
        if n:
            # The window is cut mid-line at its far edge, so that edge says so with an ellipsis.
            lo, hi = max(0, start - 800), min(len(blob), end + 800)
            b_lines = blob[lo:start].rstrip("\n").split("\n")
            before = "\n".join(b_lines[-n:])
            if lo > 0 and len(b_lines) <= n:
                before = "…" + before
            a_lines = blob[end:hi].lstrip("\n").split("\n")
            after = "\n".join(a_lines[:n])
            if hi < len(blob) and len(a_lines) <= n:
                after += "…"
            # A passage that ends mid-line continues on the first line shown after it.
            if end < len(blob) and blob[end - 1] != "\n" and blob[end] != "\n":
                after = "…" + after
            # A span that begins mid-line continues the last line shown before it.
            if before and start and blob[start - 1] != "\n":
                before += "\u2026"
        sr = _rag_sheet_rows(blob, start, end)
        if sr:
            sheet, rows = sr[0], {"first": sr[1], "last": sr[2]}
    heading = str(ch.get("heading") or "")
    page = int(ch.get("page") or 0)
    pm = re.match(r"^Page (\d+)\b", heading)
    if not page and pm:
        page = int(pm.group(1))
    spath = str(src.get("path") or "")
    is_url = bool(re.match(r"https?://", spath)) or str(src.get("title") or "").startswith("url_")
    target = None if is_url else rag_reveal.resolve_source_path(src)[0]
    return {
        "chunk_id": int(ch["id"]),
        "source_id": int(src.get("id") or 0),
        "file": str(src.get("title") or Path(spath.replace("\\", "/")).name or "source"),
        "heading": heading,
        "page": page or None,
        "sheet": sheet,
        "rows": rows,
        "text": str(ch.get("text") or "")[:6000],
        "before": before,
        "after": after,
        "can_open": bool(target),
    }


def _rag_resolved(raw) -> Path | None:
    """Absolute path with symlinks followed and `..` collapsed, or None."""
    try:
        return Path(str(raw)).resolve()
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def _rag_space_storage_dirs(space_id: int) -> list[Path]:
    """Directories the space itself owns: the Docs/ byte-faithful originals and
    the extracted .txt blobs. Both are written by ingest, never by a client."""
    from rag import store as rag_store

    base = Path(rag_store.BLOB_DIR) / str(int(space_id))
    return [base / "Docs", base / "sources"]


def _rag_registered_source_paths(srcs: list) -> set[Path]:
    """Every filesystem location the space's own registered sources name, resolved.

    A source can carry four: the live original (``path``), the recorded original
    (``meta.original_path``), the Docs/ audit copy (``meta.docs_path``) and the
    extracted .txt blob (``meta.blob``) — the same set rag.ingest.rebuild_source_paths
    picks a rebuild path out of.
    """
    out: set[Path] = set()
    for s in srcs or []:
        meta = s.get("meta") if isinstance(s.get("meta"), dict) else {}
        for raw in (
            s.get("path"),
            meta.get("original_path"),
            meta.get("docs_path"),
            meta.get("blob"),
        ):
            if not raw:
                continue
            p = _rag_resolved(raw)
            if p is not None:
                out.add(p)
    return out


def _rag_check_build_paths(space_id: int, srcs: list, requested) -> tuple[list[str], str]:
    """Validate a client-supplied ``paths`` override for a space rebuild.

    The override exists so a caller can rebuild a SUBSET of a space's own sources.
    Unvalidated it *replaced* them with any filesystem path, which was then ingested
    and its text became retrievable answer material. Today ``/api/rag`` sits in
    _HOST_ONLY_PREFIXES, so reaching this needs host-level access — it is not a
    remote hole as shipped. It becomes one the moment level-based access grants let
    a client through to ``/api/rag`` (DR-0003), which is why the check lands before
    those grants, not after.

    Compare RESOLVED absolute paths, never strings: a `..` segment and a symlink
    planted inside the space's own Docs/ both still point outside once resolved,
    and either would walk straight past a prefix match on the raw text.

    Returns ``(paths, "")`` when every entry is the space's own, or ``([], reason)``
    — and the caller must then refuse the whole build. Dropping the bad entries and
    building the rest would report success for a build that quietly indexed
    something else, which is the R-0011 defect class.
    """
    if not isinstance(requested, (list, tuple)):
        return [], f"paths must be a list of registered source paths, got {type(requested).__name__}"
    allowed = _rag_registered_source_paths(srcs)
    own_dirs = [d for d in (_rag_resolved(x) for x in _rag_space_storage_dirs(space_id)) if d]
    out: list[str] = []
    for raw in requested:
        text = str(raw)
        p = _rag_resolved(text)
        if p is None:
            return [], f"rejected unreadable path: {text[:200]}"
        # Exact registered source, or genuinely inside the space's own storage.
        # The bare storage directory is not accepted: recursing it would re-open
        # the symlink route this check exists to close. Omit `paths` for a full
        # rebuild instead.
        if p in allowed or any(d in p.parents for d in own_dirs):
            out.append(str(p))
            continue
        detail = f"rejected path: {text[:200]}"
        if str(p) != text:
            detail += f" (resolves to {str(p)[:200]})"
        return [], (
            detail
            + f" — not a registered source of space {int(space_id)}. "            "paths may only name this space's own sources; omit paths to rebuild all."
        )
    return out, ""


def _explicit_consent(data, key: str = "yes") -> tuple[bool, str]:
    """Read a consent flag out of untyped JSON. Only a real boolean `true` is yes.

    `bool("false")` is True in Python, so a JSON *string* "false" — a user saying
    no in as many words — read as consent. Observed over real HTTP (#18):    confirm-identity yes="false" returned status 'confirmed', confirm-amend
    yes="false" returned status 'written' and the salary cell went 50000.0 ->
    54000.0. An unconfirmed amend landed on an explicit no.

    Strings, numbers, null and a missing key are none of them a yes. Ambiguity
    fails CLOSED — it is reported as a refusal, so the pending gate records a
    rejection and nothing is written. Deliberately not raised as an error: an
    error would leave the gate still open, and a malformed consent must not be
    retryable into a write.
    Returns (consent, why); a non-empty `why` names what was sent instead so the
    refusal states its cause rather than looking like an ordinary no.
    """
    if not isinstance(data, dict):
        return False, f"request body must be a JSON object; got {type(data).__name__}. Read as NO."
    if key not in data:
        return False, ""
    v = data[key]
    if v is True:
        return True, ""
    if v is False:
        return False, ""
    # `1 is True` is False in CPython, so an int 1 lands here too — as it must.
    return False, (
        f"{key!r} must be a JSON boolean, not {type(v).__name__} {v!r}. "
        "Read as NO — nothing was written."
    )


class _HttpError(Exception):
    """Raised anywhere under a handler to answer with this status and plain message."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# Largest legitimate body: one file upload (MAX_BYTES, 100 MB) base64-wrapped or inside
# a multipart form, and the zip restore. Everything else is a few KB of JSON.
MAX_BODY = int(os.environ.get("AIRGPT_MAX_BODY_MB", "200") or 200) * 1024 * 1024


_BAD_ID_SENTENCE = "That id is not valid."
_ROUTE_FAIL_SENTENCE = "That did not work. Try again."


def _route_int(raw, *, lo: int = 0, hi: int = 2**62) -> int | None:
    """A whole number from a URL or body, or None. Strings, negatives and huge values are None."""
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


# ---------------------------------------------------------------------------
# LEGAL-01 / LEGAL-02 (EPIC-D12): the in-app legal surface.
#
# Honest limit (LEGAL-02): this gates the UI and records consent. It does NOT stop a
# local HTTP client. A script, a test or curl on the host machine keeps using the API
# whether or not the dialog was accepted, and the server never refuses a request
# because the consent record is missing. The record means "the person at this host's UI
# ticked 18+ and Accept for legal version X at time T"; it is kept local under data/ and
# holds no date of birth, name or email.
# ---------------------------------------------------------------------------
def _resolve_legal_dir(env=None) -> Path:
    raw = ((os.environ if env is None else env).get("AIRGPT_LEGAL_DIR") or "").strip()
    return Path(raw).expanduser() if raw else ROOT / "legal"


# terms.md / privacy.md / contact.md / VERSION live here. Overridable so tests (and any
# build that keeps the text elsewhere) can point at a temp folder.
LEGAL_DIR = _resolve_legal_dir()
# Only these three names are routable. The URL is matched against this table verbatim:
# nothing is decoded, joined or resolved from what the caller typed.
_LEGAL_DOCS = {"terms": "Terms of Use", "privacy": "Privacy notice", "contact": "Contact"}
_LEGAL_MAX_BYTES = 256 * 1024
_LEGAL_NO_VERSION = "unversioned"  # no legal/VERSION: consent can still be recorded
_LEGAL_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)


# NUL, zero-width / direction marks, bidi embeddings and isolates, and a stray BOM. None of
# them belongs in a legal text and the bidi ones can make escaped text read differently from
# what is stored. Removed from every file read, before it is rendered or compared.
_LEGAL_STRIP = re.compile("[\x00\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def _legal_read(filename: str, limit: int) -> str | None:
    """One file from LEGAL_DIR, or None. `filename` is always one of our own constants.

    A symlink (or anything that resolves outside the legal directory, such as a link
    farther up the path or a junction) is refused, so a planted legal/terms.md pointing at
    data/auth_tokens.json cannot be served through the public /legal/ routes.
    """
    try:
        base = LEGAL_DIR.resolve()
        p = LEGAL_DIR / filename
        if p.is_symlink():
            return None
        real = p.resolve()
        real.relative_to(base)  # ValueError when it is not inside the legal directory
        if not real.is_file() or real.stat().st_size > limit:
            return None
        return _LEGAL_STRIP.sub("", real.read_bytes().decode("utf-8-sig", errors="replace"))
    except (OSError, ValueError):
        return None


def _legal_version() -> str:
    """Current legal/VERSION: its first non-blank line that is not a '#' comment."""
    for line in (_legal_read("VERSION", 4096) or "").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line[:64]
    return _LEGAL_NO_VERSION


# Escaped markdown renderer. The rule that keeps it safe: every character that came from
# the source goes through html.escape() BEFORE any markup is added, and the only tags
# ever emitted are the fixed ones below. There is no raw-HTML passthrough, no attribute
# taken from the source other than a link's href, and an href is only emitted when it
# starts with http:// or https:// (javascript:, data:, vbscript:, relative ... are
# rendered as the link's plain text).
# Every quantifier that can meet attacker-shaped text is bounded, and a link label cannot
# contain '[', so '[' repeated 40000 times fails each start in O(1) instead of rescanning
# the rest of the line from every one of them (that was ~50 s for 40000 characters).
_MD_INLINE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    r"|\[(?P<label>[^\[\]\n]{1,200})\]"
    r"\((?P<url>(?:[^()\s]|\([^()\s]{0,500}\)){0,2000})\)"  # url: one paren level
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|\*(?P<em>[^\s*](?:[^*\n]*[^\s*])?)\*"  # *italic*, but not "2 * 3 * 4"
)
_MD_INLINE_NOLINK = re.compile(
    r"`(?P<code>[^`\n]+)`|\*\*(?P<bold>.+?)\*\*|\*(?P<em>[^\s*](?:[^*\n]*[^\s*])?)\*"
)
# The optional closing '###' is stripped in _md_heading_text, not in the pattern: a lazy
# group followed by "[ \t]*#*[ \t]*$" is quadratic on a heading line full of spaces.
_MD_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)$")
_MD_RULE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_MD_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+(.*)$")
_MD_NUMBER = re.compile(r"^[ \t]*\d{1,9}[.)][ \t]+(.*)$")
_MD_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_MD_SEP_CELL = re.compile(r"^:?-+:?$")


def _md_inline(text: str, links: bool = True) -> str:
    out: list[str] = []
    pos = 0
    for m in (_MD_INLINE if links else _MD_INLINE_NOLINK).finditer(text):
        out.append(_html.escape(text[pos:m.start()]))
        pos = m.end()
        if m.group("code") is not None:
            out.append("<code>" + _html.escape(m.group("code")) + "</code>")
        elif m.group("bold") is not None:
            out.append("<strong>" + _md_inline(m.group("bold"), links) + "</strong>")
        elif m.group("em") is not None:
            out.append("<em>" + _md_inline(m.group("em"), links) + "</em>")
        else:
            label = _md_inline(m.group("label"), False)
            url = m.group("url")
            if url.lower().startswith(("http://", "https://")):
                out.append(
                    '<a href="' + _html.escape(url, quote=True)
                    + '" target="_blank" rel="noopener noreferrer">' + label + "</a>"
                )
            else:
                out.append(label)
    out.append(_html.escape(text[pos:]))
    return "".join(out)


def _md_heading_text(raw: str) -> str:
    text = raw.rstrip()
    bare = text.rstrip("#")
    if bare != text and (not bare or bare[-1] in " \t"):  # "## Title ##" but not "C#"
        text = bare.rstrip()
    return text


def _md_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _md_table_at(lines: list[str], i: int) -> bool:
    return (
        i + 1 < len(lines) and "|" in lines[i] and "|" in lines[i + 1]
        and all(_MD_SEP_CELL.match(c) for c in _md_cells(lines[i + 1]))
    )


def _md_block_start(lines: list[str], i: int) -> bool:
    s = lines[i]
    return bool(
        _MD_HEADING.match(s) or _MD_RULE.match(s) or _MD_BULLET.match(s)
        or _MD_NUMBER.match(s) or _MD_QUOTE.match(s) or _md_table_at(lines, i)
    )


def _md_render(src: str, depth: int = 0) -> str:
    lines = src.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        m = _MD_HEADING.match(line)
        if m:
            lvl = len(m.group(1))
            out.append(f"<h{lvl}>{_md_inline(_md_heading_text(m.group(2)))}</h{lvl}>")
            i += 1
            continue
        if _MD_RULE.match(line):
            out.append("<hr>")
            i += 1
            continue
        if _md_table_at(lines, i):
            head = _md_cells(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_md_cells(lines[i]))
                i += 1
            out.append(
                '<div class="tbl"><table><thead><tr>'
                + "".join(f"<th>{_md_inline(c)}</th>" for c in head)
                + "</tr></thead><tbody>"
                + "".join(
                    "<tr>" + "".join(f"<td>{_md_inline(c)}</td>" for c in r) + "</tr>"
                    for r in rows
                )
                + "</tbody></table></div>"
            )
            continue
        if _MD_QUOTE.match(line):
            inner: list[str] = []
            while i < n and _MD_QUOTE.match(lines[i]):
                inner.append(_MD_QUOTE.match(lines[i]).group(1))
                i += 1
            # Depth cap: a line of 1000 '>' must not become 1000 nested calls.
            body = _md_render("\n".join(inner), depth + 1) if depth < 3 else (
                "<p>" + _md_inline(" ".join(inner)) + "</p>"
            )
            out.append("<blockquote>" + body + "</blockquote>")
            continue
        pat = _MD_BULLET if _MD_BULLET.match(line) else (_MD_NUMBER if _MD_NUMBER.match(line) else None)
        if pat is not None:
            items: list[str] = []
            while i < n:
                mm = pat.match(lines[i])
                if mm and not _MD_RULE.match(lines[i]):
                    items.append(mm.group(1).strip())
                elif lines[i].strip() and not _md_block_start(lines, i):
                    items[-1] += " " + lines[i].strip()  # wrapped continuation of the item
                else:
                    break
                i += 1
            tag = "ul" if pat is _MD_BULLET else "ol"
            out.append(f"<{tag}>" + "".join(f"<li>{_md_inline(t)}</li>" for t in items) + f"</{tag}>")
            continue
        para = [line.strip()]
        i += 1
        while i < n and lines[i].strip() and not _md_block_start(lines, i):
            para.append(lines[i].strip())
            i += 1
        out.append("<p>" + _md_inline(" ".join(para)) + "</p>")
    return "\n".join(out)


_LEGAL_CSS = (
    ":root{color-scheme:light dark;--bg:#fff;--fg:#1a1a1a;--muted:#555;--line:#d6d6d6;--link:#0b57d0;--code:#efefef}"
    "@media (prefers-color-scheme:dark){:root{--bg:#121212;--fg:#ececec;--muted:#a3a3a3;--line:#383838;--link:#8ab4f8;--code:#242424}}"
    "body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.6 system-ui,-apple-system,'Segoe UI',sans-serif}"
    "main{max-width:760px;margin:0 auto;padding:20px 16px 56px}"
    "h1,h2,h3,h4,h5,h6{line-height:1.25;margin:1.4em 0 .5em}h1{font-size:1.6rem}h2{font-size:1.3rem}h3{font-size:1.1rem}"
    "a{color:var(--link)}a:focus-visible{outline:2px solid var(--link);outline-offset:2px;border-radius:2px}"
    "p,ul,ol,blockquote{margin:.7em 0}li{margin:.25em 0}"
    "blockquote{padding:.1em 1em;border-left:3px solid var(--line);color:var(--muted)}"
    "code{background:var(--code);padding:.1em .35em;border-radius:4px;font-size:.92em}"
    "hr{border:0;border-top:1px solid var(--line);margin:1.6em 0}"
    ".tbl{overflow-x:auto}table{border-collapse:collapse;width:100%}"
    "th,td{border:1px solid var(--line);padding:.4em .6em;text-align:left;vertical-align:top}"
    ".back,.ver{margin:.3em 0;color:var(--muted);font-size:.9rem}"
    "nav.docs{margin-top:2.4em;padding-top:1em;border-top:1px solid var(--line);font-size:.92rem}"
    "nav.docs a{margin-right:1.1em}"
)


def _legal_page(title: str, body_html: str, version: str) -> bytes:
    nav = "".join(
        f'<a href="/legal/{k}">{_html.escape(v)}</a>' for k, v in _LEGAL_DOCS.items()
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{_html.escape(title)} - AirGPT</title><style>{_LEGAL_CSS}</style></head>"
        '<body><main><p class="back"><a href="/">&larr; Back to AirGPT</a></p>'
        f'<p class="ver">Legal document version <strong>{_html.escape(version)}</strong></p>'
        f"{body_html}"
        f'<nav class="docs" aria-label="Legal documents">{nav}</nav></main></body></html>'
    ).encode("utf-8")


def _legal_consent_path() -> Path:
    return DATA_DIR / "legal_consent.json"


# One lock for the consent file. On Windows os.replace() fails with PermissionError when the
# target is open or being replaced by another thread, so two concurrent accepts (or an accept
# racing a status read) used to surface as intermittent 500s. Reads and writes in this
# process now take turns; the retry in _legal_consent_write covers an outside process
# (an indexer, a virus scanner) holding the file for a moment.
_LEGAL_CONSENT_LOCK = threading.RLock()
_LEGAL_REPLACE_TRIES = 5
_LEGAL_REPLACE_WAIT = 0.02


def _legal_consent_read() -> dict:
    """The stored acceptance, or {} when there is none we can trust.

    A missing, unreadable, corrupt or hand-edited file is "not accepted" - the dialog
    shows again - never an error and never a free pass.
    """
    try:
        with _LEGAL_CONSENT_LOCK:
            for attempt in range(3):
                try:
                    raw = _legal_consent_path().read_text(encoding="utf-8")
                    break
                except PermissionError:  # an outside process has it open for a moment
                    if attempt == 2:
                        raise
                    time.sleep(_LEGAL_REPLACE_WAIT)
        rec = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(rec, dict) or rec.get("age_attested") is not True:
        return {}
    version, at = rec.get("version"), rec.get("accepted_at")
    if not isinstance(version, str) or not version or not isinstance(at, str):
        return {}
    return {"version": version, "accepted_at": at}


def _legal_consent_write(version: str) -> dict:
    """Write the record atomically: temp file in the same folder, fsync, os.replace.

    A crash or a full disk leaves the previous record (or none), never half of one.
    Exactly three keys; no date of birth, name, email or IP.
    """
    rec = {
        "version": version,
        "accepted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "age_attested": True,
    }
    final = _legal_consent_path()
    with _LEGAL_CONSENT_LOCK:
        final.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(final.parent), prefix=".legal_consent.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rec, f)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(_LEGAL_REPLACE_TRIES):
                try:
                    os.replace(tmp, final)
                    break
                except PermissionError:
                    if attempt == _LEGAL_REPLACE_TRIES - 1:
                        raise
                    time.sleep(_LEGAL_REPLACE_WAIT)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return rec


def _legal_status(is_host: bool) -> dict:
    """`accepted` is true only when the stored version equals the current legal/VERSION."""
    version = _legal_version()
    rec = _legal_consent_read()
    return {
        "version": version,
        "accepted": bool(rec) and rec["version"] == version,
        "accepted_version": rec.get("version"),
        "accepted_at": rec.get("accepted_at"),
        "is_host": bool(is_host),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ClipDrop/5"
    # A client that connects and sends nothing must not pin a thread forever. This
    # limits each socket read or write, not a whole request, so slow long replies
    # (chat streams, /api/wait) and big uploads that keep moving are unaffected.
    timeout = 120

    # Keep-alive safety. Early error returns (429 rate limit, 403 share ACL, 503 no
    # engine) reply before anyone reads the POST body. On HTTP/1.1 those bytes stay in
    # the socket, so the *next* request on that connection parses mid-JSON garbage as a
    # request line — every following call on that socket dies and the UI looks like the
    # backend crashed. Track whether the body was consumed and drain it before replying.
    _DRAIN_MAX = 4 * 1024 * 1024

    # A phone walking out of WiFi range, a closed tab, or a tunnel reconnect all abort
    # the socket mid-request. That is normal operation, not a fault, but socketserver
    # prints a full traceback for each one — which buried real errors in the console and
    # made a healthy server look like it was crashing. Swallow only the disconnect
    # family; everything else still propagates.
    _BENIGN_DISCONNECTS = (
        ConnectionAbortedError,   # WinError 10053 — host software aborted the connection
        ConnectionResetError,     # WinError 10054 — peer vanished
        BrokenPipeError,
        TimeoutError,             # socket timeout on an idle keep-alive
    )

    def handle_one_request(self):
        self._body_consumed = False
        self._hdr_sent = False
        self._last_body = None
        self._ctype = ""
        try:
            super().handle_one_request()
        except self._BENIGN_DISCONNECTS as e:
            self.close_connection = True
            if os.environ.get("AIRGPT_DEBUG_SOCKETS"):
                print(f"[http] client disconnected: {type(e).__name__}")

    def _drain_request_body(self) -> None:
        if getattr(self, "_body_consumed", True):
            return
        self._body_consumed = True
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return
        if n > self._DRAIN_MAX:
            # Huge upload rejected early — cheaper to drop the socket than read it all
            self.close_connection = True
            return
        try:
            left = n
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
        except (OSError, ValueError):
            self.close_connection = True

    def log_message(self, fmt, *args):
        if args and str(args[0]).startswith("GET /api"):
            return
        # A session token or one-time join token in the address must not reach the log.
        line = re.sub(r"([?&](?:token|qr)=)[^&\s\"]+", r"\1***", fmt % args)
        print(f"[{self.client_address[0]}] {line}")

    def _request_token(self, allow_query: bool = False) -> str:
        tok = self.headers.get("X-AirGPT-Token") or ""
        if not tok:
            auth_h = self.headers.get("Authorization", "")
            if auth_h.lower().startswith("bearer "):
                tok = auth_h[7:].strip()
        if not tok and allow_query:
            tok = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return tok

    def _chat_tools_guard(self, sid: int, write: bool):
        """None when allowed, else (status, message). Share guests only reach their own chat."""
        if _is_host_request(self.headers, self.client_address[0]):
            return None
        scoped = None
        if app_auth and hasattr(app_auth, "token_session_acl"):
            scoped = app_auth.token_session_acl(self._request_token())
        if scoped:
            if int(scoped["session_id"]) != int(sid):
                return 404, "Chat not found."
            if write and scoped.get("acl") == "view":
                return 403, "This share is view-only."
        return None

    def _guest_scope(self, allow_query: bool = False):
        """The chat scope of a share guest, or None (host, or a joined device's own token)."""
        if _is_host_request(self.headers, self.client_address[0]):
            return None
        if app_auth and hasattr(app_auth, "token_session_acl"):
            return app_auth.token_session_acl(self._request_token(allow_query)) or None
        return None

    def _guest_chat_refusal(self, path: str, scoped: dict):
        """None when this guest call stays inside its own chat, else (status, message)."""
        sid = int(scoped["session_id"])
        cmd = self.command
        if cmd == "POST" and path in ("/api/messages", "/api/chat/stream", "/api/chat/project-suggest", "/api/presence/typing"):
            body, ctype = self._body(), self.headers.get("Content-Type", "")
            try:
                if "multipart" in ctype:
                    data = _parse_multipart(body, ctype)
                else:
                    data = json.loads(body.decode("utf-8") or "{}")
                if not isinstance(data, dict):
                    return 400, "The request was not valid."
                asked = int(data.get("session_id") or 0)
                parent = int(data.get("parent_session_id") or 0)
                msg_ids = [int(data.get("reply_to_id") or 0)] + [int(x) for x in (data.get("context_ids") or [])]  # all of them: the handler reads the first 10
            except (ValueError, TypeError, AttributeError):
                return 400, "The request was not valid."
            bad = self._chat_tools_guard(asked, write=path != "/api/presence/typing")
            if bad or parent not in (0, sid):
                return bad or (404, "Chat not found.")
            for mid in msg_ids:
                row = db.get_message(mid) if mid else None
                if row and int(row.get("session_id") or 0) != sid:
                    return 404, "Chat not found."
        elif cmd == "PATCH":
            return self._chat_tools_guard(int(path.rstrip("/").rsplit("/", 1)[-1]), write=True)
        elif cmd == "DELETE":
            row = db.get_message(int(path.rsplit("/", 1)[-1]))
            return self._chat_tools_guard(int((row or {}).get("session_id") or 0), write=True)
        return None

    def _gate(self, path: str) -> bool:
        """The one gate every method runs, in this order: passcode set (S1), token,
        host-only paths, handshake, then the share-guest scope. False after a refusal."""
        if not self._s1_ok(path):
            return False
        if not self._auth_ok(path):
            self._json(401, {"error": "auth required", "auth": True})
            return False
        if (_is_host_only_path(path, self.command) or _is_host_only_write(self.command, path)) and not _is_host_request(self.headers, self.client_address[0]):
            self._json(403, {"error": "host only"})
            return False
        if not self._establish_ok(path):
            return False
        scoped = self._guest_scope(allow_query=path.startswith("/data/"))
        if not scoped:
            return True
        cmd = self.command
        if cmd in ("GET", "HEAD"):
            ok = path in _GUEST_GET or path.startswith(_GUEST_PREFIXES)
        elif cmd == "POST":
            ok = path in _GUEST_POST or path.startswith("/api/auth/")
        elif cmd == "PATCH":
            ok = re.fullmatch(r"/api/sessions/\d+", path.rstrip("/")) is not None
        elif cmd == "DELETE":
            ok = re.fullmatch(r"/api/messages/\d+", path) is not None
        else:
            ok = False
        bad = self._guest_chat_refusal(path, scoped) if ok else (403, "A shared link can only open its own chat.")
        if bad:
            if app_audit:
                app_audit.log("guest_refused", ip=self._client_ip(), detail=f"{cmd} {path}", ok=False)
            self._json(bad[0], {"ok": False, "error": bad[1]})
            return False
        return True

    def _client_ip(self) -> str:
        direct = self.client_address[0]
        return _forwarded_client_ip(self.headers, direct) or direct

    def _join_url(self, base_url: str, requester_ip: str) -> tuple[str, str]:
        if not base_url:
            return "", ""
        if not app_auth:
            return base_url, ""
        if not app_auth.status().get("needs_auth"):
            return base_url, ""
        # A join link is a credential: only the host machine is handed one. Any other
        # caller (a joined phone, a share guest) gets the bare address and no token,
        # whatever is cached for the host.
        if not _is_host_request(self.headers, self.client_address[0]):
            return base_url, ""
        key = base_url.rstrip("/")
        cached = _qr_join_cache.get(key)
        if cached and cached[2] > time.time():
            return cached[0], cached[1]
        qt = app_auth.issue_qr_token(
            self._request_token(),
            host_verified=_is_local_host(requester_ip),
        )
        if not qt:
            return base_url, ""
        join_url = key + "/?qr=" + qt
        _qr_join_cache[key] = (join_url, qt, time.time() + 540)
        return join_url, qt

    def _s1_ok(self, path: str) -> bool:
        """False if a refusal was already sent. Local host always passes.

        S1: a phone on LAN/tunnel must not reach chat, establish, or the app
        shell until this machine has a passcode. Probe/health/auth-status stay
        open so the phone can say why it is locked.
        """
        if _is_host_request(self.headers, self.client_address[0]):
            return True
        if _s1_remote_open():
            return True
        if _s1_path_open(path):
            return True
        ip = self._client_ip()
        if app_audit:
            app_audit.log("s1_passcode_required", ip=ip, detail=path, ok=False)
        if "text/html" in (self.headers.get("Accept") or "") and self.command == "GET":
            # A person opening the link in a browser sees why, not raw JSON.
            page = (
                "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                "<meta name=color-scheme content='light dark'>"
                "<title>AirGPT is locked</title>"
                "<body style='font:18px/1.5 system-ui,sans-serif;max-width:30em;margin:12vh auto;padding:0 20px'>"
                "<h1>This computer is not ready for your phone yet</h1>"
                "<p>On the computer that runs AirGPT, open Settings, then Profile, and set a passcode.</p>"
                "<p>Then come back here and reload this page.</p></body>"
            ).encode()
            self._send(403, page, "text/html; charset=utf-8")
            return False
        self._json(403, {
            "ok": False,
            "error": "set a host passcode before LAN or tunnel access",
            "code": "s1_passcode_required",
            "s1": True,
        })
        return False

    def _auth_ok(self, path: str) -> bool:
        if path in ("/", "/index.html", "/admin", "/admin.html", "/wasm_gate.js", "/manifest.json", "/api/probe", "/api/health", "/healthz", "/health", "/api/auth/status", "/api/establish") or path.startswith("/api/qr") or path.startswith("/OpenIDE/ui/") or path.startswith("/ui/"):
            return True
        # LEGAL-01: the Terms, Privacy and Contact pages are public to read (a person
        # must be able to read what they are agreeing to before they hold a token).
        # Read-only on purpose, and _serve_legal answers every /legal/ path itself.
        if path.startswith("/legal/") and self.command in ("GET", "HEAD"):
            return True
        # S1-02: _auth_ok stays open for /api/netie/* so the host-only prefix is the
        # only guard. A tokenless guest is told "host only", not "auth required".
        if path.startswith("/api/auth/") or path.startswith("/api/netie/"):
            return True
        direct = self.client_address[0]
        if _is_local_host(direct) and not _forwarded_client_ip(self.headers, direct):
            return True
        ip = self._client_ip()
        if not app_auth:
            return True
        st = app_auth.status()
        # needs_auth is also True when no passcode exists so _join_url mints a
        # QR token (#27 / #40). That is not an HTTP session gate: establish
        # *creates* the session, and a missing passcode is not passcode_required.
        if not st.get("passcode_required"):
            return True
        # Rate-limit brute force from LAN/WiFi attackers
        now = time.time()
        fails = _auth_fails.get(ip, [])
        fails = [t for t in fails if now - t < 300]
        _auth_fails[ip] = fails
        if len(fails) >= 20:
            if app_audit:
                app_audit.log("auth_blocked", ip=ip, detail=path, ok=False)
            return False
        tok = self._request_token(allow_query=path.startswith("/data/"))
        ok = app_auth.verify_token(tok)
        if not ok:
            _auth_fails[ip].append(now)
            if app_audit:
                app_audit.log("auth_fail", ip=ip, detail=path, ok=False)
            if email_resend and len(_auth_fails[ip]) == 10:
                email_resend.send_security_alert(
                    f"10 failed auth from {ip}",
                    f"Path: {path}\nTime: {datetime.now().isoformat()}\nPossible WiFi/port attack.",
                )
        return ok

    def _refuse_establish(self, path: str, code: str, error: str):
        ip = self._client_ip()
        if app_audit:
            app_audit.log(code, ip=ip, detail=path, ok=False)
        return self._json(403, {
            "ok": False,
            "error": error,
            "code": code,
            "establish": True,
        })

    def _establish_ok(self, path: str) -> bool:
        """False if a refusal was already sent. Local host always passes."""
        if path == "/api/establish":
            return True
        if _is_host_request(self.headers, self.client_address[0]):
            return True
        if not _needs_establish(self.command, path):
            return True
        tok = (self._request_token() or "").strip()
        nonce = (self.headers.get(SESSION_NONCE_HEADER) or "").strip()
        if tok and tok not in _establish_token:
            self._refuse_establish(
                path,
                "establish_unbound",
                "token is not bound to a handshake — POST /api/establish",
            )
            return False
        if tok and nonce and _establish_token.get(tok) != nonce:
            self._refuse_establish(
                path,
                "establish_mismatch",
                "session nonce does not match this token",
            )
            return False
        rec = _establish.get(nonce) if nonce else None
        if not rec:
            self._refuse_establish(
                path,
                "establish_required",
                "establish required — POST /api/establish",
            )
            return False
        bound_tok = rec.get("token") or ""
        if bound_tok and bound_tok != tok:
            self._refuse_establish(
                path,
                "establish_mismatch",
                "session nonce does not match this token",
            )
            return False
        return True

    def _handle_establish(self):
        ip = self._client_ip()
        tok = (self._request_token() or "").strip()
        nonce = secrets.token_urlsafe(24)
        if tok:
            old = _establish_token.get(tok)
            if old:
                _establish.pop(old, None)
            _establish_token[tok] = nonce
        _establish[nonce] = {"token": tok, "ip": ip, "ts": time.time()}
        if app_audit:
            app_audit.log("establish", ip=ip, detail="ok", ok=True)
        return self._json(200, {
            "ok": True,
            "session_nonce": nonce,
            "security_version": AIRGPT_SECURITY_VERSION,
        })

    def _guess_key(self, ip: str) -> str:
        """Who a passcode guess is counted against, in a form the guesser cannot change.

        Over a tunnel the client address comes from a forwarded header. Only
        cloudflared on a trycloudflare.com name is known to overwrite that header; any
        other tunnel passes the caller's own value through, so rotating it gave every
        guess a fresh count (a 4-character passcode fell to 40 tries). Those callers
        share one count. A device on the LAN is counted by its socket address.
        """
        direct = self.client_address[0]
        host = self.headers.get("Host", "")
        if not _is_local_host(direct) or _is_trusted_host(host):
            return _per_network(ip)
        if _host_name(host).endswith(".trycloudflare.com") and (self.headers.get("CF-Connecting-IP") or "").strip():
            return _per_network(ip)
        return TUNNEL_PEER

    def _passcode_rate_limited(self, ip: str) -> bool:
        """Throttle passcode/join-code guessing. Local host is exempt.

        Reuses the _auth_fails window so credential-guessing across token and
        passcode surfaces is counted together. Returns True when blocked.
        """
        if _is_local_host(ip):
            return False
        key = self._guess_key(ip)
        now = time.time()
        fails = [t for t in _auth_fails.get(key, []) if now - t < 300]
        _auth_fails[key] = fails
        return len(fails) >= 20

    def _note_passcode_fail(self, ip: str) -> None:
        if _is_local_host(ip):
            return
        _auth_fails.setdefault(self._guess_key(ip), []).append(time.time())

    def send_header(self, keyword, value):
        if keyword.lower() == "content-type":
            self._ctype = str(value)
        super().send_header(keyword, value)

    def end_headers(self):
        self._hdr_sent = True
        super().send_header("X-Content-Type-Options", "nosniff")
        if getattr(self, "_ctype", "").startswith("text/html"):
            super().send_header("X-Frame-Options", "SAMEORIGIN")
            super().send_header("Content-Security-Policy", "frame-ancestors 'self'")
        super().end_headers()

    def _origin_ok(self) -> bool:
        """No Origin (curl, native apps, navigations) or the page's own origin."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        o = origin.strip().lower().rstrip("/")
        if not o or o == "null":
            return False
        if urlparse(o).netloc and urlparse(o).netloc == (self.headers.get("Host") or "").strip().lower():
            return True
        extra = os.environ.get("AIRGPT_ALLOWED_ORIGINS", "")
        return o in {x.strip().lower().rstrip("/") for x in extra.split(",") if x.strip()}

    def _origin_gate(self) -> bool:
        """False after answering 403 to a request that came from another web page."""
        path = urlparse(self.path).path
        if self._origin_ok():
            # A plain cross-site GET (an <img>, a link, a no-cors fetch) carries no Origin
            # header, but the browser still says where it came from. Such a page cannot
            # read the answer, yet the request itself would run as the host.
            site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if self.headers.get("Origin") is not None or site not in ("cross-site", "same-site") or not path.startswith("/api/"):
                return True
        if self.command == "OPTIONS" or path.startswith(("/api/", "/data/")):
            self._json(403, {"ok": False, "error": "Blocked: this request came from another website."})
            return False
        return True

    def _cors(self):
        origin = self.headers.get("Origin")
        if origin and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-AirGPT-Token, Authorization, X-AirGPT-Session-Nonce",
        )
        self.send_header("Access-Control-Expose-Headers", SECURITY_VERSION_HEADER)

    def _send(self, code, body: bytes, ctype, headers: dict | None = None):
        try:
            self._drain_request_body()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.send_header(SECURITY_VERSION_HEADER, AIRGPT_SECURITY_VERSION)
            self._cors()
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def _send_file(self, p: Path, ctype: str, extra: dict):
        """Stream a stored file, honouring a single Range. Never reads it whole into memory."""
        try:
            f = p.open("rb")
        except OSError:
            return self._json(404, {"error": "missing"})
        with f:
            size = os.fstat(f.fileno()).st_size
            rng = None if self.headers.get("If-Range") else _parse_range(self.headers.get("Range"), size)
            hdrs = dict(extra)
            hdrs["Accept-Ranges"] = "bytes"
            if rng == "unsatisfiable":
                hdrs["Content-Range"] = f"bytes */{size}"
                return self._send(416, b"", ctype, hdrs)
            code, start, length = 200, 0, size
            if rng:
                start, end = rng
                length = end - start + 1
                code = 206
                hdrs["Content-Range"] = f"bytes {start}-{end}/{size}"
            try:
                self._drain_request_body()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(length))
                self.send_header(SECURITY_VERSION_HEADER, AIRGPT_SECURITY_VERSION)
                self._cors()
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(_RANGE_CHUNK, left))
                    if not chunk:
                        self.close_connection = True  # file shrank mid-stream: framing is broken
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return

    def _json(self, code, data):
        body = json.dumps(data).encode()
        headers: dict = {}
        # A long chat is half a megabyte of text; send it squeezed when the client allows.
        # Only whole JSON bodies pass through here. Streams (SSE) write their own chunks
        # and are never compressed.
        if len(body) >= 1024 and "gzip" in (self.headers.get("Accept-Encoding", "") or "").lower():
            import gzip as _gzip

            packed = _gzip.compress(body, 5)
            if len(packed) < len(body):
                body, headers = packed, {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        self._send(code, body, "application/json; charset=utf-8", headers)

    def _send_static(self, asset: Path, mime: str) -> None:
        """A script or stylesheet from disk: ETag and Last-Modified so an unchanged file
        answers 304 once the 60 s cache window ends, and gzip when the client accepts it."""
        from email.utils import formatdate, parsedate_to_datetime

        body, etag = _cached_asset(asset)
        mtime = int(asset.stat().st_mtime)
        lastmod = formatdate(mtime, usegmt=True)
        inm = self.headers.get("If-None-Match")
        ims = self.headers.get("If-Modified-Since")
        fresh = False
        if inm:
            fresh = etag in [t.strip().removeprefix("W/") for t in inm.split(",")] or inm.strip() == "*"
        elif ims:
            try:
                fresh = mtime <= parsedate_to_datetime(ims).timestamp()
            except (TypeError, ValueError):
                fresh = False
        if fresh:
            self.send_response(304)
        else:
            squeeze = mime.startswith(("text/", "application/javascript", "application/json", "image/svg"))
            payload, encoding = _maybe_gzip(body, self.headers.get("Accept-Encoding", "") if squeeze else "")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            if encoding:
                self.send_header("Content-Encoding", encoding)
        self.send_header("Cache-Control", "public, max-age=60")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", lastmod)
        self.send_header("Vary", "Accept-Encoding")
        self._cors()
        self.end_headers()
        if not fresh:
            self.wfile.write(payload)

    def _serve_legal(self, path: str) -> None:
        """GET /legal/terms | /legal/privacy | /legal/contact (public, read-only).

        Always answers: nothing under /legal/ falls through to another route, because
        _auth_ok let the request in without a token.
        """
        name = path[len("/legal/"):]
        version = _legal_version()
        label = _LEGAL_DOCS.get(name)
        code, page = 404, None
        if label:
            text = _legal_read(f"{name}.md", _LEGAL_MAX_BYTES)
            if text is not None:
                body = _md_render(text) if text.strip() else "<p>This page is empty.</p>"
                code, page = 200, _legal_page(label, body, version)
            else:
                msg = f"The {_html.escape(label)} document is not available on this AirGPT host."
                page = _legal_page(f"{label} unavailable", f"<h1>Not available</h1><p>{msg}</p>", version)
        else:
            page = _legal_page("Not found", "<h1>Not found</h1><p>There is no such page.</p>", version)
        try:
            self._drain_request_body()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header(SECURITY_VERSION_HEADER, AIRGPT_SECURITY_VERSION)
            self._cors()
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", _LEGAL_CSP)
            self.end_headers()
            self.wfile.write(page)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def _handle_legal_accept(self) -> None:
        """POST /api/legal/accept (host-only, enforced by the gate before this runs).

        Body must be JSON with `age_ok: true`. Records the CURRENT legal/VERSION, the
        time and the self-attested 18+ line, and nothing else.
        """
        try:
            body = json.loads(self._body().decode("utf-8") or "{}")
        except (ValueError, RecursionError):
            return self._json(400, {"ok": False, "error": "invalid json"})
        ok, why = _explicit_consent(body, "age_ok")
        if not ok:
            return self._json(400, {"ok": False, "error": "age_ok must be true", "detail": why[:200]})
        try:
            _legal_consent_write(_legal_version())
        except OSError:
            return self._json(500, {"ok": False, "error": "could not record acceptance"})
        return self._json(200, {"ok": True, **_legal_status(True)})

    def _sse_begin(self) -> None:
        self._drain_request_body()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header(SECURITY_VERSION_HEADER, AIRGPT_SECURITY_VERSION)
        self._cors()
        self.end_headers()

    def _sse_write_raw(self, data: bytes) -> bool:
        """Write one HTTP/1.1 chunk (required so clients don't block waiting for Content-Length)."""
        try:
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _sse_send(self, event: dict) -> bool:
        try:
            payload = json.dumps(event, ensure_ascii=False)
            return self._sse_write_raw(f"data: {payload}\n\n".encode("utf-8"))
        except Exception:
            return False

    def _sse_end(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass

    def _handle_project_suggest(self) -> None:
        """Observe a turn, or act on the chip. Suggestion only — never an auto-move.

        Three actions on one endpoint so the streak state, the dismissal and the move
        all live in one place instead of being spread across PATCH /api/sessions.
        """
        try:
            import project_suggest
        except Exception as e:
            return self._json(503, {"suggest": False, "error": str(e)[:200]})
        try:
            body = json.loads(self._body().decode() or "{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid json"})

        sid = int(body.get("session_id") or 0)
        action = str(body.get("action") or "observe").strip().lower()
        if not sid:
            return self._json(200, {"suggest": False, "reason": "no session"})

        if action == "dismiss":
            project_suggest.dismiss(sid)
            return self._json(200, {"ok": True, "suggest": False})

        session = db.get_session(sid) or {}

        if action == "move":
            cat = str(body.get("category") or "").strip().lower()
            if cat not in db.MODE_TO_CATEGORY:
                return self._json(400, {"ok": False, "error": "unknown category"})
            proj = db.get_default_project_for_category(cat)
            db.update_session_meta(sid, category=cat, project_id=proj["id"])
            project_suggest.accepted(sid)
            bump_sync()
            return self._json(200, {"ok": True, "category": cat, "project": proj["name"]})

        # Scratch is the deliberately uncategorised space — never nag there.
        if str(session.get("capture_type") or "") == "scratch":
            return self._json(200, {"suggest": False, "reason": "scratch"})

        current = str(session.get("category") or body.get("mode") or "general").lower()
        out = project_suggest.observe(sid, str(body.get("text") or ""), current)
        return self._json(200, out)

    def _handle_chat_cancel(self) -> None:
        """Stop button: end the running reply that `stream_id` names. The partial text
        is saved by the stream itself; this only raises the flag."""
        try:
            data = json.loads(self._body().decode() or "{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid json"})
        with _chat_streams_lock:
            run = _chat_streams.get(str(data.get("stream_id") or ""))
        scoped = self._guest_scope()
        if scoped and scoped.get("acl") == "view":
            return self._json(403, {"error": "This share is view-only"})
        if run and scoped and int(scoped["session_id"]) != int(run["session_id"]):
            run = None  # a share link can only stop a reply in its own chat
        if run:
            run["abort"].set()
        return self._json(200, {"ok": True, "stopped": bool(run)})

    def _handle_chat_stream(self, ip: str, dname: str) -> None:
        # The stream stays on the running list until its reply is saved (or it fails or
        # is stopped), however this method ends; see _generating_sessions.
        self._stream_ids: list[str] = []
        try:
            return self._handle_chat_stream_run(ip, dname)
        finally:
            with _chat_streams_lock:
                for sid_ in self._stream_ids:
                    _chat_streams.pop(sid_, None)

    def _handle_chat_stream_run(self, ip: str, dname: str) -> None:
        if not ai_engine:
            return self._json(503, {"error": "ai_engine not installed"})
        blocked = _ai_lockdown_block()
        if blocked:
            return self._json(
                403,
                {
                    "ok": False,
                    "error": blocked["error"],
                    "by": blocked.get("by") or "host",
                    "reason": blocked.get("reason") or "",
                },
            )
        rate_err = _check_ai_rate()
        if rate_err:
            wait = re.search(r"Wait (\d+)s", rate_err)
            return self._json(429, {"error": rate_err, "retry_after": int(wait.group(1)) if wait else 60})
        try:
            data = json.loads(self._body().decode() or "{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid json"})

        text = str(data.get("text", "")).strip()
        # Change the last turn: `regenerate_msg_id` answers that question again,
        # `replace_msg_id` swaps that question (and its answer) for `text`.
        try:
            regen_id = int(data.get("regenerate_msg_id") or 0)
            replace_id = int(data.get("replace_msg_id") or 0)
        except (TypeError, ValueError):
            return self._json(400, {"error": "invalid message id"})
        turn_user: dict | None = None
        turn_replies: list[dict] = []
        turn_files: list[int] = []
        turn_note = ""
        stored_tail: list[int] = []
        claimed_id, claimed_abort = uuid.uuid4().hex, threading.Event()  # the claim made above, reused as the stream
        if regen_id or replace_id:
            turn_sid = int(data.get("session_id", 0) or 0)
            # The server is the only place that knows a reply is being written: two tabs
            # (or a tab and a phone) must not both change the same turn.
            # Check and claim in one step: two requests at the same instant must not both pass.
            with _chat_streams_lock:
                if turn_sid and any(int(r.get("session_id") or 0) == turn_sid for r in _chat_streams.values()):
                    return self._json(409, {"error": "AirGPT is still answering in this chat. Wait for it or press Stop."})
                if turn_sid:
                    _chat_streams[claimed_id] = {"abort": claimed_abort, "session_id": turn_sid, "started": time.time()}
                    self._stream_ids.append(claimed_id)
            turn_user, turn_replies, turn_err = _last_turn(
                turn_sid, regen_id or replace_id, data.get("attachment_ids"), any_turn=bool(replace_id)
            )
            if turn_err:
                with _chat_streams_lock:  # let go before answering, or an instant retry is told to wait
                    _chat_streams.pop(claimed_id, None)
                return self._json(409, {"error": turn_err})
            turn_files = _turn_file_ids(turn_sid, int(turn_user["id"]))  # the question's own files go again
            if regen_id:
                text = str(turn_user.get("text") or "").strip()
        if not text:
            return self._json(400, {"error": "text required"})

        mode = str(data.get("mode", "general"))
        session_id = int(data.get("session_id", 0) or 0)
        parent_session_id = int(data.get("parent_session_id", 0) or 0)
        reply_to_id = int(data.get("reply_to_id", 0) or 0)
        reply_snippet = str(data.get("reply_snippet", ""))[:500]
        context_ids = data.get("context_ids") or []
        attach_ids = data.get("attachment_ids") or []
        if regen_id:  # asked again with exactly the files it had; nothing else rides along
            attach_ids = turn_files[:12]
            turn_note = _left_out_note(turn_files[12:], (session_id, parent_session_id), turn_files[:12])
        elif replace_id:  # the files this question was asked about (if any), then any added with the edit
            all_new = _clean_attach_ids(attach_ids, None)
            new_ids = all_new[:12]
            room = 12 - len(new_ids)
            old_sent, old_tail = turn_files[:12], turn_files[12:]  # the question stored what it sent, then what it left out
            kept_old = old_sent[len(old_sent) - room:] if room > 0 else []
            left_out = old_sent[:len(old_sent) - len(kept_old)] + old_tail + all_new[12:]
            attach_ids = kept_old + new_ids
            stored_tail = [i for i in left_out if i not in attach_ids]  # kept on the row so regenerate repeats the note
            turn_note = _left_out_note(left_out, (session_id, parent_session_id))  # said in the reply itself
        else:  # a fresh send: files past the cap are named, not dropped silently
            _all = _clean_attach_ids(attach_ids, None)
            turn_note = _left_out_note(_all[12:], (session_id, parent_session_id), _all[:12])
            stored_tail = _all[12:]
        attach_sessions = (session_id, parent_session_id)  # before a reply chat replaces session_id
        model_tier = str(data.get("model_tier", "high") or "high").strip().lower()
        if model_tier not in ("basic", "high", "max"):
            model_tier = "high"
        thinking_flag = data.get("thinking", True)
        if isinstance(thinking_flag, str):
            thinking_flag = thinking_flag.lower() not in ("0", "false", "no", "off")
        thinking_flag = bool(thinking_flag) and model_tier != "basic"
        web_search_flag = data.get("web_search", False)
        if isinstance(web_search_flag, str):
            web_search_flag = web_search_flag.lower() not in ("0", "false", "no", "off")
        web_search_flag = bool(web_search_flag)
        web_query = str(data.get("web_query") or "")[:400] if web_search_flag else ""

        if reply_to_id and not reply_snippet:
            rm = db.get_message(reply_to_id)
            if rm:
                reply_snippet = (rm.get("text") or rm.get("ai_analysis") or "")[:500]

        parent_id = parent_session_id or session_id
        if turn_user:
            reply_snippet = ""  # changing a turn stays in its own chat
        elif reply_to_id or reply_snippet:
            title = text[:60] or "Reply"
            cat = db.MODE_TO_CATEGORY.get(mode, "general")
            sess = db.create_reply_session(parent_id, title, reply_snippet, category=cat)
            session_id = sess["id"]
        elif not session_id:
            scratch_sid = _route_new_chat(text)
            if scratch_sid:
                session_id = scratch_sid  # small-talk → shared Scratch space
            else:
                cat = db.MODE_TO_CATEGORY.get(mode, "general")
                sess = db.create_session("New chat", capture_type="ai", category=cat)
                session_id = sess["id"]

        def _drop_old_turn() -> None:
            """The new answer (or a stopped part of it) is saved: only now does the old
            answer step aside, and for an edit the old question and all after it. They are
            kept as an earlier version the person can go back to."""
            if turn_user:
                for old in [turn_user, *(m for m in turn_replies if m.get("source") != "ai")]:
                    _forget_turn_memory(session_id, str(old.get("text") or ""))
            if turn_replies:
                import chat_versions

                chat_versions.set_aside(session_id, [int(old["id"]) for old in turn_replies])

        if regen_id:
            user_msg = turn_user  # same question, asked again: no second copy
        else:
            db.maybe_set_ai_session_title(session_id, text[:60])
            user_msg = db.add_message(device_ip=ip, device_name=dname, text=text, source="ai-chat", session_id=session_id,
                                      attachment_ids=_clean_attach_ids(attach_ids) + stored_tail)
            if replace_id:  # the edited question stands in for the old turn once it is answered
                turn_replies = [turn_user, *turn_replies]
            bump_sync()

        exclude_id = int(user_msg["id"]) if user_msg else 0
        # Knowledge spaces belong to the host (as every /api/rag route does): a phone or a
        # share guest can neither choose one nor get answers from the one chosen here.
        space_id = 0
        if _is_host_request(self.headers, self.client_address[0]):
            import chat_prefs

            if data.get("space_id") is not None:
                try:
                    chat_prefs.set_space(session_id, int(data.get("space_id") or 0))
                except (TypeError, ValueError):
                    return self._json(400, {"error": "space_id must be a number"})
            space_id = chat_prefs.space(session_id)
        history_counts: dict = {}
        history = _build_chat_history(
            session_id, context_ids, reply_snippet, exclude_msg_id=exclude_id,
            before_id=int(turn_user["id"]) if turn_user else exclude_id, counts=history_counts,
        )
        history_older = int(history_counts.get("older") or 0)

        # Armed skills modify THIS send only. The raw user text is what gets stored
        # above — packs are prepended to the model's copy so the transcript stays
        # readable and the chat history never accumulates skill preambles.
        #
        # `skills` is the list form; `skill` is the original single field and still
        # works, because an older client is still allowed to talk to this server.
        question = text
        wanted: list[str] = []
        raw = data.get("skills")
        for candidate in [data.get("skill")] + (raw if isinstance(raw, list) else []):
            sid = str(candidate or "").strip().lower()
            if sid and sid not in wanted:
                wanted.append(sid)
        if wanted:
            packs: list[str] = []
            for sid in wanted[:MAX_ARMED_SKILLS]:
                try:
                    import invoke_registry

                    body = invoke_registry.load_skill(sid, max_chars=2000).strip()
                except Exception:
                    body = ""
                if body:
                    packs.append(f"[Skill: {sid}]\n{body}")
            if packs:
                question = "\n\n".join(packs) + f"\n\n---\n\n{text}"

        # Set only by the Stop button (POST /api/chat/cancel, keyed by stream_id) and
        # NOT by the client disconnecting — a dropped socket used to abandon generation
        # and discard a finished answer, which is how an iPad on a flaky tunnel ended
        # up with its question sitting there unanswered forever.
        abort = threading.Event()
        stream_id = uuid.uuid4().hex
        if (regen_id or replace_id) and claimed_id in self._stream_ids:
            abort, stream_id = claimed_abort, claimed_id  # already on the running list
        else:
            with _chat_streams_lock:
                _chat_streams[stream_id] = {"abort": abort, "session_id": session_id, "started": time.time()}
            self._stream_ids.append(stream_id)

        def _release() -> None:
            """Take the chat off the "answering" list. Called once the reply is saved and
            BEFORE the final event goes out, so the page's next waiting line (sent the
            moment it sees that event) never meets a chat that still looks busy."""
            with _chat_streams_lock:
                _chat_streams.pop(stream_id, None)

        def _undo_edit() -> None:
            """The edit produced no saved text: the old question and answer stay, and the
            edited copy of the question must not be left behind as a duplicate."""
            if replace_id and user_msg:
                db.delete_message(int(user_msg["id"]))
                bump_sync()

        event_q: queue.Queue = queue.Queue()
        done_ev: dict = {"analysis": "", "model": "", "error": "", "trace": None, "partial": ""}
        gate = threading.Lock()  # a Stop and the producer never both touch done_ev

        restrict_links = not _is_host_request(self.headers, self.client_address[0])
        attach_files = _attachment_files(attach_ids, attach_sessions)
        earlier_files = _earlier_files(session_id, attach_ids, exclude_id)
        cut_note = ai_engine.QUESTION_CUT_NOTE if ai_engine and len(text) > ai_engine.QUESTION_LIMIT else ""
        cut_note = turn_note + cut_note

        def _producer() -> None:
            events = None
            try:
                ai_engine.set_link_fetch_restricted(restrict_links)
                if cut_note:
                    event_q.put({"type": "token", "text": cut_note + "\n\n"})
                    done_ev["partial"] += cut_note + "\n\n"
                events = _chat_stream_events(
                    question, mode, history, abort,
                    session_id=session_id,
                    model_tier=model_tier,
                    thinking=thinking_flag,
                    web_search=web_search_flag,
                    web_query=web_query,
                    ask=text,
                    space_id=space_id,
                    attachments=attach_files,
                    earlier=earlier_files,
                    history_older=history_older,
                )
                for ev in events:
                    with gate:
                        if abort.is_set():
                            break
                        if cut_note and ev.get("type") == "done":
                            # Said in the reply itself (and saved with it), not only in the prompt panel.
                            ev = {**ev, "analysis": cut_note + "\n\n" + str(ev.get("analysis") or "")}
                        if ev.get("type") == "prompt_trace":
                            # Kept for the reply row; the client reads it back by message id.
                            done_ev["trace"] = ev.get("trace")
                            continue
                        if ev.get("type") == "extras":
                            done_ev["extras"] = ev.get("extras")
                        event_q.put(ev)
                        if ev.get("type") == "token":
                            done_ev["partial"] += str(ev.get("text") or "")
                        elif ev.get("type") == "done":
                            done_ev["analysis"] = ev.get("analysis", "")
                            done_ev["model"] = ev.get("model", "")
                        elif ev.get("type") == "error":
                            done_ev["error"] = ev.get("text", "") or ev.get("error", "")
                            break
            except Exception as e:
                err = str(e)[:400]
                done_ev["error"] = err
                try:
                    event_q.put({"type": "error", "text": err, "session_id": session_id})
                except Exception:
                    pass
            finally:
                if events is not None:
                    events.close()  # a Stop reaches the model call: its connection is closed here
                # Always close the stream so clients never hang waiting for done
                if not done_ev["error"] and not done_ev["analysis"] and not abort.is_set():
                    try:
                        event_q.put({
                            "type": "error",
                            "text": "Model returned no text — check API keys / connection",
                            "session_id": session_id,
                        })
                    except Exception:
                        pass
                event_q.put(None)

        turn_started = time.time()
        threading.Thread(target=_producer, daemon=True).start()
        self._sse_begin()
        # Immediate ack so UI can adopt session before model tokens arrive
        self._sse_send({"type": "thinking", "text": "Connected - generating...", "session_id": session_id, "stream_id": stream_id})

        # A phone on a flaky tunnel drops the stream mid-answer constantly. Losing the
        # socket must stop the WRITING, not the WORK: the model has already been paid
        # for, so let it finish and persist the result. The client picks the reply up
        # on its next poll instead of the question sitting there forever unanswered.
        client_gone = False
        idle_ticks = 0
        held_final: dict | None = None  # the done / error event, sent after the reply is saved
        while True:
            try:
                ev = event_q.get(timeout=0.25)
            except queue.Empty:
                if abort.is_set():
                    break  # Stopped while the model was silent: do not wait for it
                idle_ticks += 1
                # Keepalive every ~2s so proxies/clients don't drop the stream
                if idle_ticks % 8 == 0 and not client_gone:
                    if not self._sse_write_raw(b": keepalive\n\n"):
                        client_gone = True
                continue
            idle_ticks = 0
            if ev is None:
                break
            if isinstance(ev, dict):
                ev = {**ev, "session_id": session_id}
                if ev.get("type") in ("done", "error"):
                    held_final = ev
                    continue
            if not client_gone and not self._sse_send(ev):
                client_gone = True

        with gate:  # from here the producer can no longer add to what we save
            stopped = abort.is_set() and not done_ev["analysis"] and not done_ev["error"]
            partial = str(done_ev["partial"]).strip()
        if stopped:
            # Stop was pressed before the answer finished. What was written so far is
            # kept, marked stopped; nothing more is generated or saved afterwards.
            stop_ev: dict = {"type": "stopped", "saved": False, "session_id": session_id}
            if partial:
                part_row = db.add_message(
                    device_ip="127.0.0.1", device_name="AirGPT", text=partial,
                    kind="text", source="ai", session_id=session_id,
                )
                if part_row:
                    db.set_message_ai_info(int(part_row["id"]), status="stopped")
                    if done_ev.get("extras"):
                        db.set_message_extras(int(part_row["id"]), done_ev["extras"])
                    stop_ev.update(saved=True, message_id=int(part_row["id"]))
                    _drop_old_turn()  # a stopped regenerate or edit still replaces the old turn
                bump_sync()
            if not stop_ev.get("saved"):
                _undo_edit()
            _release()
            self._sse_send(stop_ev)
            self._sse_end()
            return
        # Persist whenever an answer exists. The old condition also required the client
        # to still be attached, so a tunnel hiccup silently discarded a finished reply.
        if done_ev["analysis"] and not done_ev["error"]:
            ai_row = db.add_message(
                device_ip="127.0.0.1",
                device_name="AirGPT",
                text=done_ev["analysis"],
                kind="text",
                source="ai",
                session_id=session_id,
            )
            if ai_row:
                if done_ev.get("model"):
                    db.set_message_ai_info(int(ai_row["id"]), model=str(done_ev["model"]))
                if done_ev.get("extras"):
                    db.set_message_extras(int(ai_row["id"]), done_ev["extras"])
                _drop_old_turn()  # regenerate or edit: the new reply takes the old turn's place
            if ai_row and isinstance(done_ev.get("trace"), dict):
                try:
                    import prompt_trace

                    done_ev["trace"]["model"] = done_ev.get("model") or ""
                    # Wall time from send to finished answer, and the reply's size.
                    done_ev["trace"]["elapsed_ms"] = int((time.time() - turn_started) * 1000)
                    done_ev["trace"]["reply_chars"] = len(done_ev["analysis"])
                    done_ev["trace"]["reply_tokens_est"] = prompt_trace.est_tokens(done_ev["analysis"])
                    prompt_trace.save(int(ai_row["id"]), session_id, done_ev["trace"])
                except Exception as e:
                    # The reply is already saved; a lost trace must not lose the answer.
                    print(f"[prompt-trace] not saved: {str(e)[:120]}")
            db.maybe_set_ai_session_title(
                session_id,
                _title_from_ai_text(done_ev["analysis"], fallback=text[:60]),
                summary=done_ev["analysis"][:280].replace("\n", " "),
            )
            bump_sync()
        else:
            _undo_edit()
        _release()
        if held_final and not client_gone:
            self._sse_send(held_final)
        elif done_ev.get("error") and not held_final:
            self._sse_send({"type": "error", "error": done_ev["error"], "session_id": session_id})
        self._sse_end()

    def _handle_rag_answer_stream(self) -> None:
        """SSE variant of /api/rag/answers: thinking → meta → citations → delta* → done.

        Host-only + auth are enforced by the do_POST gate before dispatch.
        When use_llm=True, deltas come from ai_engine provider streaming
        (grounded prompt, no vault mix-in). Otherwise extractive text is chunked.
        Persistence is once at the end (answer_events does not write chats).
        """
        try:
            data = json.loads(self._body().decode() or "{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid json"})
        sid = int(data.get("space_id") or 0)
        q = str(data.get("query") or data.get("q") or "").strip()
        if not sid or not q:
            return self._json(400, {"error": "space_id and query required"})
        depth = str(data.get("depth") or "high").lower()
        # "adaptive" is the label the Settings UI shows; "auto" is what the store
        # persists (rag/store.py). Accept both, or a space saved as Adaptive has its
        # depth silently coerced to high on every single answer - the setting appears
        # to save, and never takes effect. R-0011: a silent fallback is a lie.
        if depth == "adaptive":
            depth = "auto"
        if depth not in ("basic", "high", "max", "manual", "auto"):
            depth = "high"
        chat_id = int(data.get("chat_id") or 0)
        use_llm = True if "use_llm" not in data else bool(data.get("use_llm"))
        use_web = data.get("use_web", None)
        if use_web is not None:
            use_web = bool(use_web)
        source_ids = [int(x) for x in data.get("source_ids") or [] if str(x).strip()] or None
        try:
            from rag import answer as rag_answer
            from rag import store as rag_store
        except Exception as e:
            return self._json(503, {"error": str(e)[:200]})

        if not chat_id and data.get("new_chat"):
            try:
                chat_id = int(rag_store.create_chat(sid, (q[:60] or "New chat"))["id"])
            except Exception:
                chat_id = 0
        # A chat belongs to one space; answers from another space must not land in it.
        why = rag_answer.check_chat(sid, chat_id)
        if why:
            return self._json(400, {"ok": False, "error": why})
        history = rag_answer.chat_history(chat_id)

        self._sse_begin()
        text = ""
        citations: list = []
        done: dict = {}
        try:
            for ev in rag_answer.answer_events(
                sid, q, depth=depth, use_llm=use_llm, use_web=use_web, source_ids=source_ids,
                history=history,
            ):
                t = ev.get("type")
                if t == "thinking":
                    if not self._sse_send({"type": "thinking", "text": ev.get("text") or "", "space_id": sid, "chat_id": chat_id}):
                        break
                elif t == "meta":
                    payload = {
                        "type": "meta",
                        "depth": ev.get("depth"),
                        "template_id": ev.get("template_id"),
                        "trace_id": ev.get("trace_id"),
                        "space_id": sid,
                        "chat_id": chat_id,
                        "confidence": ev.get("confidence"),
                        # The goal rides with the first event so the page can show the
                        # gap box as soon as it knows; it used to be dropped here.
                        "goal": ev.get("goal") or {},
                        "lane": ev.get("lane"),
                        "web_used": bool(ev.get("web_used")),
                    }
                    if not self._sse_send(payload):
                        break
                elif t == "reasoning":
                    # EPIC-D01 #15. Without this branch the chain is built, yielded,
                    # and dropped here - every browser answer goes over SSE, so the
                    # founder never saw a step of it while unit and JSON-path checks
                    # both passed.
                    reasoning = ev.get("reasoning") or {}
                    if not self._sse_send({"type": "reasoning", "reasoning": reasoning}):
                        break
                elif t == "citations":
                    citations = ev.get("citations") or []
                    if not self._sse_send({"type": "citations", "citations": citations}):
                        break
                elif t == "delta":
                    piece = ev.get("text") or ""
                    text += piece
                    if not self._sse_send({"type": "delta", "text": piece}):
                        break
                elif t == "error":
                    self._sse_send({"type": "error", "error": str(ev.get("error") or "answer failed")})
                    return self._sse_end()
                elif t == "done":
                    done = ev
                    text = str(ev.get("answer") or text)
                    citations = ev.get("citations") or citations
        except Exception as e:
            self._sse_send({"type": "error", "error": str(e)[:400]})
            return self._sse_end()

        if chat_id:
            try:
                rag_store.add_message(chat_id, "user", q, depth=depth, trace_id=done.get("trace_id") or "")
                rag_store.add_message(
                    chat_id, "assistant", text,
                    citations=citations,
                    depth=depth, trace_id=done.get("trace_id") or "",
                    provenance=rag_answer.saved_provenance(done),
                )
            except Exception:
                pass

        self._sse_send({
            "type": "done",
            "answer": text,
            # Rebuilt from a fixed key list, so anything not named here is dropped
            # no matter what answer_events produced. #15's chain was missing.
            "reasoning": done.get("reasoning") or {},
            "trace_id": done.get("trace_id"),
            "confidence": done.get("confidence"),
            "stop_reason": done.get("stop_reason"),
            "rounds": done.get("rounds"),
            "coverage": done.get("coverage"),
            "faithfulness": done.get("faithfulness"),
            "unsupported_claims": done.get("unsupported_claims") or [],
            "model": done.get("model"),
            # Empty string when the preferred provider answered. A fallback used to
            # be indistinguishable from a first-choice reply.
            "degraded": done.get("degraded") or "",
            "chat_id": chat_id,
            # Same fields the JSON answer carries, so the page reads one shape.
            "goal": done.get("goal") or {},
            "citations": citations,
            "abstained": bool(done.get("abstained")),
            "abstain_reason": done.get("abstain_reason") or "",
            "web_used": bool(done.get("web_used")),
            "lane": done.get("lane"),
            "variant": done.get("variant"),
            "honesty": done.get("honesty"),
            "logic": done.get("logic"),
            "ontology_summary": done.get("ontology_summary"),
            "sql": done.get("sql") or "",
            "provenance": done.get("provenance") or {},
            "template_id": done.get("template_id"),
            "depth": done.get("depth") or depth,
        })
        self._sse_end()

    def _handle_rag_build_stream(self, sid: int) -> None:
        """SSE ingest/build driving a real 'ready for retrieval' progress bar."""
        try:
            data = json.loads(self._body().decode() or "{}")
        except json.JSONDecodeError:
            data = {}
        try:
            from rag import ingest as rag_ingest
            from rag import store as rag_store
        except Exception as e:
            return self._json(503, {"error": str(e)[:200]})
        srcs = rag_store.list_sources(sid)
        paths = _rag_rebuild_paths(srcs)
        if isinstance(data.get("paths"), list) and data.get("paths"):
            # Same override, same hole as POST /build — validated the same way, before
            # the SSE stream opens so the refusal is a plain 400 the caller can read.
            paths, why = _rag_check_build_paths(sid, srcs, data["paths"])
            if why:
                return self._json(400, {"ok": False, "error": why})
        if not paths:
            return self._json(400, {"error": "no sources to build"})

        evq: queue.Queue = queue.Queue()
        result: dict = {}

        def _progress(stage, pct, detail):
            evq.put({"type": "progress", "stage": stage, "percent": pct, "detail": detail})

        def _producer():
            try:
                result.update(rag_ingest.ingest_paths(sid, paths, force=True, progress=_progress))
            except Exception as e:
                result.update({"ok": False, "error": str(e)[:300]})
            finally:
                evq.put(None)

        threading.Thread(target=_producer, daemon=True).start()
        self._sse_begin()
        self._sse_send({"type": "progress", "stage": "start", "percent": 0, "detail": f"{len(paths)} source(s)"})
        idle = 0
        while True:
            try:
                ev = evq.get(timeout=0.5)
            except queue.Empty:
                idle += 1
                if idle % 4 == 0 and not self._sse_write_raw(b": keepalive\n\n"):
                    break
                continue
            if ev is None:
                break
            if not self._sse_send(ev):
                break
        self._sse_send({
            "type": "done",
            "ok": bool(result.get("ok")),
            "sources": result.get("sources"),
            "chunks": result.get("chunks"),
            "metrics": result.get("metrics"),
            "revision_id": result.get("revision_id"),
            "error": result.get("error"),
        })
        self._sse_end()

    def _chat_prefs_gate(self, sid: int, write: bool):
        """Return an error (code, body) when this caller may not touch chat `sid`, else None."""
        if _is_host_request(self.headers, self.client_address[0]):
            return None
        scoped = None
        if app_auth and hasattr(app_auth, "token_session_acl"):
            scoped = app_auth.token_session_acl(self._request_token())
        if scoped:
            if int(scoped.get("session_id") or 0) != sid:
                return 403, {"ok": False, "error": "This share only covers its own chat."}
            if write and scoped.get("acl") == "view":
                return 403, {"ok": False, "error": "This share is view-only."}
        return None

    def _messages_out(self, payload):
        """Chat rows for this caller. The words quoted from a knowledge space stay on the host:
        a phone or a share guest sees which file was used, not the extract."""
        if _is_host_request(self.headers, self.client_address[0]):
            return payload

        def walk(o):
            if isinstance(o, list):
                for x in o:
                    walk(x)
            elif isinstance(o, dict):
                ex = o.get("extras")
                if isinstance(ex, dict):
                    ex["sources"] = [{k: v for k, v in x.items() if k != "text"} if x.get("kind") == "space" else x
                                     for x in ex.get("sources") or [] if isinstance(x, dict)]
                for v in o.values():
                    if isinstance(v, (list, dict)):
                        walk(v)

        walk(payload)
        return payload

    def _handle_chat_version(self) -> None:
        """POST /api/chat/version {session_id, anchor, number}: show another version of a chat."""
        try:
            data = json.loads(self._body().decode() or "{}")
            sid, anchor, number = (int(data.get(k) or 0) for k in ("session_id", "anchor", "number"))
        except (ValueError, TypeError, AttributeError):
            return self._json(400, {"ok": False, "error": "Send session_id, anchor and number."})
        if self._guest_scope():
            return self._json(403, {"ok": False, "error": "A shared chat shows one version only."})
        if sid in _generating_sessions(sid):
            return self._json(409, {"ok": False, "error": "AirGPT is still answering in this chat. Wait for it or press Stop."})
        import chat_versions

        if sid <= 0 or not chat_versions.show(sid, anchor, number):
            return self._json(404, {"ok": False, "error": "That version is not there any more."})
        bump_sync()
        return self._json(200, {"ok": True})

    def _handle_web_words(self) -> None:
        """POST /api/chat/web-words {text}: the words a web search for this question would send."""
        import web_ask

        try:
            text = str(json.loads(self._body().decode() or "{}").get("text") or "")
        except (ValueError, AttributeError):
            return self._json(400, {"ok": False, "error": "Send text."})
        return self._json(200, {"ok": True, "query": web_ask.clean_query(text[:6000]), "limit": web_ask.QUERY_MAX, "engine": "DuckDuckGo"})

    def _chat_space_info(self, sid: int) -> dict | None:
        """The knowledge space this chat answers from. Host only, like the spaces themselves."""
        if not _is_host_request(self.headers, self.client_address[0]):
            return None
        import chat_prefs

        spid = chat_prefs.space(sid)
        if not spid:
            return None
        from rag import store as rag_store

        sp = rag_store.get_space(spid)
        return {"id": spid, "name": sp["name"]} if sp else None

    def _handle_chat_prefs_post(self):
        try:
            data = json.loads(self._body().decode() or "{}")
            sid = int(data.get("session_id") or 0)
        except (ValueError, TypeError, AttributeError):
            return self._json(400, {"ok": False, "error": "Send session_id as a number and instructions as text."})
        denied = self._chat_prefs_gate(sid, write=True)
        if denied:
            return self._json(*denied)
        if sid <= 0 or not db.get_session(sid):
            return self._json(404, {"ok": False, "error": "This chat has not been created yet. Send a message first."})
        import chat_prefs

        text = data.get("instructions", "")
        if text is None:
            text = ""
        try:
            saved = chat_prefs.set(sid, text)
        except ValueError as e:
            return self._json(400, {"ok": False, "error": str(e), "limit": chat_prefs.MAX_CHARS})
        return self._json(200, {"ok": True, "session_id": sid, "instructions": saved, "limit": chat_prefs.MAX_CHARS})

    def _body(self):
        if self._last_body is not None:
            return self._last_body  # already read (the gate peeks at it for a share guest)
        self._body_consumed = True
        raw = self.headers.get("Content-Length")
        try:
            # No header at all is a request without a body (curl -X POST, HTTP/1.0 tools).
            n = 0 if raw is None else int(raw)
        except ValueError:
            n = -1
        if n < 0:
            self.close_connection = True
            raise _HttpError(400, "The request has no valid Content-Length.")
        if n > MAX_BODY:
            self.close_connection = True
            raise _HttpError(413, f"That is too large to send at once (limit {MAX_BODY // (1024 * 1024)} MB).")
        self._last_body = self.rfile.read(n) if n else b""
        return self._last_body

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET,HEAD,POST,DELETE,PATCH,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-AirGPT-Token, Authorization, X-AirGPT-Session-Nonce",
        )
        self.end_headers()

    def do_HEAD(self):
        """Fast HEAD for probes — never 501, never hang on full GET."""
        path = urlparse(self.path).path
        if not self._s1_ok(path):
            return
        # Cheap probe/health paths — fixed tiny response
        if path in ("/api/probe", "/api/health", "/healthz", "/health", "/", "/index.html", "/manifest.json", "/api/auth/status"):
            if path in ("/", "/index.html"):
                try:
                    length = (ROOT / "index.html").stat().st_size
                except OSError:
                    length = 0
                ctype = "text/html; charset=utf-8"
            elif path == "/manifest.json":
                mf = ROOT / "manifest.json"
                length = mf.stat().st_size if mf.is_file() else 0
                ctype = "application/manifest+json; charset=utf-8"
            else:
                payload = json.dumps({"ok": True, "service": "airgpt", "version": APP_VERSION}).encode()
                length = len(payload)
                ctype = "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            # Match what GET actually sends for the page, or a HEAD-then-GET client
            # is told the response is uncacheable and then handed an ETag.
            if path in ("/", "/index.html"):
                self.send_header("Cache-Control", "no-cache")
                try:
                    self.send_header("ETag", _cached_asset(ROOT / "index.html")[1])
                except OSError:
                    pass
            else:
                self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            return
        # Everything else: headers only via muted body after end_headers
        real_wfile = self.wfile
        real_end = self.end_headers

        def _end_headers_then_discard_body():
            real_end()

            class _Discard:
                def write(self, b):
                    try:
                        return len(b) if b is not None else 0
                    except Exception:
                        return 0

                def flush(self):
                    return None

            self.wfile = _Discard()  # type: ignore[assignment]

        self.end_headers = _end_headers_then_discard_body  # type: ignore[method-assign]
        try:
            self.do_GET()
        finally:
            self.end_headers = real_end  # type: ignore[method-assign]
            self.wfile = real_wfile

    def _crew(self, path: str):
        import crew_link
        code, out = crew_link.handle(self.command, path, b"" if self.command == "GET" else self._body())
        return self._json(code, out)

    def do_GET(self):
        ip = self._client_ip()
        ua = self.headers.get("User-Agent", "")
        path = urlparse(self.path).path
        if not self._gate(path):
            return
        if path == "/api/crew" or path.startswith("/api/crew/"):
            return self._crew(path)
        if path == "/suite.json":
            # The Netie apps for the switcher. Over a public tunnel none of them can be reached, so none is told.
            import suite_bar
            if not _is_trusted_host(self.headers.get("Host", "")):
                return self._json(200, suite_bar.NOTHING)
            return self._json(200, suite_bar.answer(_is_host_request(self.headers, self.client_address[0])))
        if path == "/api/establish":
            return self._handle_establish()
        if path == "/api/push/pending":
            import push_notify
            return self._json(200, push_notify.pending())
        # LEGAL-01/02: answered before the device-register write below, so a public
        # read of the Terms (or one status poll) leaves no database row behind.
        # _gate already ran S1, auth, the host-only list, and the handshake.
        if path.startswith("/legal/"):
            return self._serve_legal(path)
        if path == "/api/legal/status":
            return self._json(200, _legal_status(_is_host_request(self.headers, self.client_address[0])))
        name = device_name_from_ua(ua, ip)
        # Skip SQLite write storm on hot poll + static paths
        if path not in ("/api/wait", "/api/probe", "/api/info", "/api/health", "/healthz", "/health", "/wasm_gate.js", "/manifest.json") and not path.startswith("/OpenIDE/ui/") and not path.startswith("/ui/"):
            db.register_device(ip, name, ua)
        q = parse_qs(urlparse(self.path).query)

        if path in ("/api/health", "/healthz", "/health"):
            return self._json(200, {"ok": True, "service": "airgpt", "version": APP_VERSION})

        if path in ("/", "/index.html"):
            # 838KB re-read from disk and re-sent uncompressed on every single request.
            # `no-store` also forbade revalidation, which made the ETag below dead code -
            # the browser could never answer with a conditional request, so every open
            # and every refresh pulled the whole file again.
            body, etag = _cached_asset(ROOT / "index.html")
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self._cors()
                self.end_headers()
                return
            payload, encoding = _maybe_gzip(body, self.headers.get("Accept-Encoding", ""))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            # no-cache, not no-store: revalidate every time (so an edit still shows up
            # immediately) but allow a 304 when nothing changed.
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", etag)
            if encoding:
                self.send_header("Content-Encoding", encoding)
                self.send_header("Vary", "Accept-Encoding")
            self._cors()
            self.end_headers()
            self.wfile.write(payload)
            return

        if path in ("/admin", "/admin.html"):
            body = (ROOT / "admin.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/wasm_gate.js":
            gate = ROOT / "wasm_gate.js"
            if not gate.is_file():
                return self._json(404, {"error": "not found"})
            body = gate.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        # OpenIDE package static assets (CSS/JS under OpenIDE/ui/)
        if path.startswith("/ui/") and ".." not in path:
            # Design foundations (motion.js / apple.css). Kept out of index.html so the
            # 700 KB single file does not grow, and so the motion maths can be unit
            # tested in node instead of only being eyeballed in a browser.
            rel = path.lstrip("/")
            asset = (ROOT / rel).resolve()
            try:
                asset.relative_to((ROOT / "ui").resolve())
            except (ValueError, OSError):
                return self._json(400, {"error": "bad path"})
            if not asset.is_file():
                return self._json(404, {"error": "not found"})
            mime = "application/javascript; charset=utf-8" if asset.suffix == ".js" else (
                "text/css; charset=utf-8" if asset.suffix == ".css"
                else (mimetypes.guess_type(str(asset))[0] or "application/octet-stream")
            )
            return self._send_static(asset, mime)

        if path.startswith("/OpenIDE/ui/") and ".." not in path:
            rel = path.lstrip("/")
            asset = (ROOT / rel).resolve()
            try:
                asset.relative_to((ROOT / "OpenIDE" / "ui").resolve())
            except (ValueError, OSError):
                return self._json(400, {"error": "bad path"})
            if not asset.is_file():
                return self._json(404, {"error": "not found"})
            mime = mimetypes.guess_type(str(asset))[0] or "application/octet-stream"
            if asset.suffix == ".js":
                mime = "application/javascript; charset=utf-8"
            elif asset.suffix == ".css":
                mime = "text/css; charset=utf-8"
            return self._send_static(asset, mime)

        if path == "/manifest.json":
            mf = ROOT / "manifest.json"
            if not mf.is_file():
                return self._json(404, {"error": "not found"})
            body = mf.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/p2p", "/p2p-drop.html"):
            p2p = ROOT / "p2p-drop.html"
            if not p2p.is_file():
                return self._json(404, {"error": "not found"})
            body = p2p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/admin/overview":
            if not admin_dashboard:
                return self._json(503, {"error": "admin unavailable"})
            return self._json(200, admin_dashboard.overview(include_files=True))

        if path.startswith("/api/admin/worker/"):
            if not admin_dashboard:
                return self._json(503, {"error": "admin unavailable"})
            wid = path.split("/")[-1]
            w = admin_dashboard.worker_detail(wid)
            if not w:
                return self._json(404, {"error": "not found"})
            return self._json(200, w)

        if path == "/api/bundle/status":
            if not _is_host_request(self.headers, self.client_address[0]):
                return self._json(403, {"error": "host only"})
            from bundle.api import status_payload
            return self._json(200, status_payload())

        if path == "/api/probe":
            host = self.headers.get("Host", "")
            via = "tunnel" if any(x in host for x in (
                "trycloudflare.com", "lhr.life", "loca.lt", "serveo.net", "localhost.run",
            )) else ("local" if host.startswith("127.") or host.startswith("localhost") else "lan")
            return self._json(200, {
                "ok": True, "ts": int(time.time()), "via": via,
                "tunnel_healthy": _tunnel.get("healthy", False),
            })

        if path == "/api/models":
            env = ai_engine.load_env() if ai_engine else {}
            return self._json(200, {"ok": True, "models": model_table.rows(env)})

        if path == "/api/info":
            ips = local_ips()
            lan = lan_diagnostics()
            lic = app_license.get_status() if app_license else {"can_use_tunnel": True, "can_use_ai": True}
            tunnel_allowed = lic.get("can_use_tunnel", True)
            tunnel_url = (_tunnel.get("url") or None) if tunnel_allowed else None
            tunnel_status = _tunnel.get("status") if tunnel_allowed else "paywall"
            recommended = tunnel_url or lan["lan_url"]
            join_base = tunnel_url or (lan["lan_url"] if tunnel_allowed else None)
            join_url, qr_tok = self._join_url(join_base or "", ip)
            methods = []
            if wifi_access:
                methods = wifi_access.connect_methods(
                    lan_url=lan["lan_url"],
                    tunnel_url=tunnel_url,
                    tunnel_healthy=_tunnel.get("healthy", False),
                    firewall=lan["firewall"],
                    network_profile_name=lan["network_profile"],
                    lan_blocked=lan["lan_likely_blocked"],
                )
            mdns_u = wifi_access.mdns_url() if wifi_access else None
            share_meta: dict = {}
            if app_auth and hasattr(app_auth, "token_session_acl") and not _is_local_host(ip):
                scoped = app_auth.token_session_acl(self._request_token())
                if scoped:
                    share_meta = {
                        "share_acl": scoped.get("acl"),
                        "access_level": scoped.get("access_level"),
                        "session_id": scoped.get("session_id"),
                    }
            try:
                devices = db.list_devices()
            except Exception:
                devices = []
            cortex = _cortex_info(quick=True)
            info_out = {
                "port": PORT, "hostname": hostname(), "ips": ips,
                "app_name": APP_NAME,
                "app_version": APP_VERSION,
                "local_url": f"http://127.0.0.1:{PORT}",
                "lan_url": lan["lan_url"],
                "wifi_url": lan["lan_url"],
                "mdns_url": mdns_u,
                "tunnel_url": tunnel_url,
                "tunnel_healthy": _tunnel.get("healthy", False),
                "recommended_url": recommended,
                "join_url": join_url,
                "qr_token": qr_tok,
                "bind": HOST,
                "tunnel_warning": TUNNEL_OPT_IN_WARNING,
                "tunnel_status": _tunnel.get("status"),
                "tunnel_provider": _tunnel_provider_label(),
                "tunnel_error": _tunnel.get("error"),
                # HOST-DEMO-03: which providers were tried and why each one failed,
                # on the wire the phone reads - not in a log line the founder cannot see.
                "tunnel_attempts": list(_tunnel_attempts),
                "tunnel_last_provider": _tunnel.get("last_provider") or "",
                "tunnel_budget_s": TUNNEL_SWEEP_BUDGET,
                "tunnel_uptime_s": int(time.time() - _tunnel["started_at"]) if _tunnel.get("started_at") else 0,
                "devices": devices,
                "firewall": _firewall_status,
                "network_profile": lan["network_profile"],
                "lan_hint": lan["hint"],
                "lan_likely_blocked": lan["lan_likely_blocked"],
                "wifi_adapter_up": (wifi_access.hw_snapshot()[0] if wifi_access else True),
                "bluetooth_present": (wifi_access.hw_snapshot()[1] if wifi_access else False),
                "connect_methods": methods,
                "recommended_connect": (
                    (mdns_u if lan["firewall"] == "ok" and not lan["lan_likely_blocked"] and mdns_u else None)
                    or lan["lan_url"]
                    or tunnel_url
                ),
                "latest_id": db.latest_id(),
                "latest_capture_session": _latest_capture_session,
                "server_mode": _server_mode,
                "license": lic,
                "paywall": lic.get("paywall_message", ""),
                "online": _is_online(),
                "menu": menu_profile.get(),
                "ai_rate_limit_sec": AI_RATE_LIMIT_SEC,
                "has_ai_keys": bool(
                    app_settings.get_public_settings().get("has_any_key")
                    if app_settings
                    else False
                ) or _local_model_configured(),
                "network_epoch": _network_epoch,
                "input_notes": input_notes.status() if input_notes else {"recording": False},
                "sku": lic.get("sku", "personal"),
                "business_features": bool(lic.get("business_features")),
                "demo_mock": bool(DEMO_MOCK),
                "data_dir": str(DATA_DIR),
                "cortex": cortex,
                "online_personal_stub": "NEXT UPDATE: hosted AI + pay-to-continue",
                "ai_lockdown": _ai_lockdown_payload(),
                **share_meta,
            }
            if not _is_host_request(self.headers, self.client_address[0]):
                info_out["data_dir"] = ""  # where the host keeps its files is not for a phone
            if share_meta:
                # A share guest needs its chat, not the host's network, other devices or notes.
                info_out.update(
                    ips=[], devices=[], tunnel_attempts=[], connect_methods=[], lan_url=None,
                    wifi_url=None, mdns_url=None, recommended_connect=None, local_url="",
                    join_url="", input_notes={"recording": False}, recommended_url=None,
                    firewall="", network_profile="", lan_hint="",
                    # Nor the host's computer name, licence and account, or engine details.
                    hostname="", license={}, paywall="", cortex={},
                )
            return self._json(200, info_out)

        if path == "/api/input-notes":
            if not input_notes:
                return self._json(503, {"error": "input notes unavailable"})
            name = q.get("file", [""])[0]
            if name:
                body = input_notes.read_note(name)
                if body is None:
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"ok": True, "content": body})
            return self._json(200, {"ok": True, "status": input_notes.status(), "files": input_notes.list_notes()})

        if path == "/api/qr.png":
            url = unquote(q.get("u", [""])[0])
            if not url or len(url) > 2048:
                return self._json(400, {"error": "bad url"})
            try:
                return self._send(200, make_qr_png(url), "image/png")
            except Exception as e:
                return self._json(500, {"error": str(e)})

        if path == "/api/wait":
            since = int(q.get("since", ["0"])[0])
            hist_since = int(q.get("hist_since", ["0"])[0])
            sid_raw = q.get("session_id", [None])[0]
            sid = int(sid_raw) if sid_raw not in (None, "", "0") else None
            gs = self._guest_scope()
            if gs:  # a share guest hears about its own chat only
                sid = int(gs["session_id"])
            # Non-blocking poll — long-wait starved SSE/chat threads under browser spam
            new_chat = db.get_messages(since_id=since, limit=80, session_id=sid) if since else []
            new_hist = db.get_messages(since_id=hist_since, limit=40, session_id=sid if gs else None) if hist_since else []
            self._messages_out([new_chat, new_hist])
            # Cheap poll: reuse cached LAN URL / tunnel only — no PowerShell/netsh every tick
            cached = _lan_diag_cache.get("value") or {}
            lan_url = cached.get("lan_url")
            t_url = _tunnel.get("url") if _tunnel_allowed() else None
            j_url = t_url or (lan_url if _tunnel_allowed() else None) or ""
            j_url, qr_tok = self._join_url(j_url, ip) if j_url else ("", "")
            # Every poll is a presence heartbeat — no second timer, no websocket.
            room: list = []
            if sid:
                try:
                    import presence

                    presence.touch(
                        sid,
                        ip,
                        name=(self.headers.get("X-Device-Name") or "").strip() or name,
                        user_agent=ua,
                    )
                    room = presence.members(sid, exclude_ip=ip)
                except Exception:
                    room = []
            return self._json(200, {
                "sync_version": _sync_version,
                "latest_id": db.latest_id(),
                "generating": sorted(_generating_sessions(sid if gs else None)),
                "new_chat": new_chat,
                "new_hist": new_hist,
                "presence": room,
                "tunnel_url": t_url,
                "tunnel_healthy": _tunnel.get("healthy", False),
                "tunnel_status": _tunnel.get("status"),
                "tunnel_provider": _tunnel_provider_label(),
                "lan_url": None if gs else lan_url,
                "join_url": j_url,
                "qr_token": qr_tok,
                "network_epoch": _network_epoch,
                "ai_lockdown": _ai_lockdown_payload(),
                "app_state": _app_state_payload(q) if not gs else {"epoch": 0, "updates": []},
            })

        if path == "/api/presence":
            try:
                import presence

                sid_raw = q.get("session_id", [None])[0]
                sid = int(sid_raw) if sid_raw not in (None, "", "0") else None
                if sid:
                    return self._json(200, {"ok": True, "members": presence.members(sid, exclude_ip=ip)})
                return self._json(200, {"ok": True, "rooms": presence.snapshot()})
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/history":
            since = int(q.get("since", ["0"])[0])
            gs = self._guest_scope()
            gsid = int(gs["session_id"]) if gs else None  # a share guest sees its own chat only
            if since:
                msgs = db.get_messages(since_id=since, limit=200, session_id=gsid)
                return self._json(200, self._messages_out({"messages": msgs, "latest_id": db.latest_id(), "incremental": True}))
            return self._json(200, self._messages_out(db.messages_grouped(since_id=0, limit=500, session_id=gsid)))

        if path == "/api/auth/status":
            if app_auth:
                st = app_auth.status()
                # Stays open so a phone can name the lock, but the host's email is
                # the host's, not the guest's. Omit the key rather than blank it.
                if not _is_host_request(self.headers, self.client_address[0]):
                    st = {k: v for k, v in st.items() if k != "host_email"}
                return self._json(200, st)
            return self._json(200, {"initialized": False, "needs_auth": False})

        if path == "/api/audit":
            if app_audit:
                return self._json(200, {"events": app_audit.recent(200)})
            return self._json(200, {"events": []})

        if path == "/api/audit/spotcheck":
            try:
                if app_audit and hasattr(app_audit, "spotcheck"):
                    return self._json(200, app_audit.spotcheck(800))
                return self._json(200, {"ok": True, "users": [], "totals": {}})
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/research":
            try:
                import research as research_lib

                research_lib.ensure()
                research_lib.seed_agents()
                lib = research_lib.list_library()
                try:
                    import idea_to_paper

                    lib["runs"] = idea_to_paper.list_runs().get("runs") or []
                except Exception:
                    lib["runs"] = []
                return self._json(200, lib)
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/research/runs":
            try:
                import idea_to_paper

                rid = (q.get("id") or [""])[0]
                if rid:
                    return self._json(200, idea_to_paper.get_run(str(rid)))
                return self._json(200, idea_to_paper.list_runs())
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/research/artifact":
            try:
                import idea_to_paper

                rid = (q.get("id") or [""])[0]
                name = (q.get("name") or [""])[0]
                fp = idea_to_paper.artifact_path(str(rid), str(name))
                if not fp:
                    return self._json(404, {"ok": False, "error": "artifact not found"})
                data = fp.read_bytes()
                mime = {
                    ".md": "text/markdown; charset=utf-8",
                    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ".pdf": "application/pdf",
                    ".tex": "text/plain; charset=utf-8",
                }.get(fp.suffix.lower(), "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Disposition", f'attachment; filename="{fp.name}"')
                self.send_header("Content-Length", str(len(data)))
                self._cors()
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/docs":
            try:
                import docs_lib

                return self._json(200, docs_lib.list_docs())
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/docs/file":
            try:
                import docs_lib

                rel = (q.get("path") or [""])[0]
                return self._json(200, docs_lib.read_doc(rel))
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/memory/thin":
            # GET must never mutate. This one called thin_memories(), which
            # irreversibly truncates every unpinned body over 160 chars down to ~140
            # in place - so a link prefetch, a browser preconnect or an accidental
            # reload silently destroyed memory text with no undo. Nothing in the UI
            # ever called it, and the destructive path already exists on
            # POST /api/memory/forget {"thin":true}.
            return self._json(
                405,
                {
                    "ok": False,
                    "error": "GET /api/memory/thin is retired - it mutated on a GET",
                    "use": 'POST /api/memory/forget {"thin": true}',
                },
            )

        if path == "/api/export":
            if q.get("package", ["0"])[0] == "1":
                body = _export_package()
                fname = f"airgpt-export-{datetime.now().strftime('%Y%m%d')}.zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            md = db.build_day_summary_markdown()
            return self._json(200, {"markdown": md, "export": "history"})

        if path == "/api/online":
            return self._json(200, {"online": _is_online()})

        if path == "/api/license":
            if app_license:
                return self._json(200, app_license.get_status())
            return self._json(200, {"can_use_ai": True, "trial_active": True})

        if path == "/api/update":
            if app_license and hasattr(app_license, "check_update"):
                return self._json(200, app_license.check_update())
            try:
                import license as _lic

                return self._json(200, _lic.check_update())
            except Exception as e:
                return self._json(200, {"ok": False, "update": False, "reason": "unavailable", "error": str(e)[:200]})

        if path == "/api/netie/account":
            if not netie_id:
                return self._json(200, {"ok": False, "error": "netie_id unavailable"})
            return self._json(200, netie_id.status())

        if path == "/api/settings":
            if app_settings:
                if q.get("keys", ["0"])[0] == "1" and _is_local_host(ip):
                    return self._json(200, {"keys": app_settings.get_secret_keys_local()})
                return self._json(200, app_settings.get_public_settings())
            return self._json(200, {"storage": "local"})

        if path == "/api/keyvault":
            # BYO-key vault: provider registry + configured status (masked, never raw)
            try:
                import key_vault
                return self._json(200, key_vault.snapshot(include_status=_is_local_host(ip)))
            except Exception as e:
                return self._json(500, {"error": f"keyvault: {e}"[:200]})

        if path == "/api/github/status":
            try:
                import github_auth
                return self._json(200, github_auth.status())
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/desktop/status":
            try:
                import desktop_control
                return self._json(200, desktop_control.available())
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/desktop/observe":
            try:
                import desktop_control
                return self._json(200, desktop_control.observe())
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/openfree/status":
            try:
                import openfree
                return self._json(200, openfree.status())
            except Exception as e:
                return self._json(500, {"ok": False, "error": f"openfree: {e}"[:200]})

        if path == "/api/ai/config":
            return self._json(200, {
                "auto": AI_AUTO and _client_ai_enabled,
                "client_ai": _client_ai_enabled,
                "available": ai_engine is not None,
                "has_keys": bool(
                    app_settings.get_public_settings().get("has_any_key")
                    if app_settings
                    else False
                ),
            })

        if path == "/api/mode":
            return self._json(200, {"mode": _server_mode})

        if path.startswith("/api/messages/") and path.endswith("/ai"):
            mid = int(path.split("/")[-2])
            msg = db.get_message(mid)
            if not msg:
                return self._json(404, {"error": "not found"})
            return self._json(200, {
                "id": mid,
                "ai_status": msg.get("ai_status", "none"),
                "ai_analysis": msg.get("ai_analysis", ""),
                "ai_model": msg.get("ai_model", ""),
            })

        if path == "/api/sessions/export":
            try:
                sid = int(q.get("session_id", ["0"])[0] or 0)
            except ValueError:
                return self._json(400, {"error": "session_id must be a number"})
            fmt = (q.get("format", ["md"])[0] or "md").lower()
            if fmt not in ("md", "json", "docx"):
                return self._json(400, {"error": "format must be md, json or docx"})
            bad = self._chat_tools_guard(sid, write=False)
            if bad:
                return self._json(bad[0], {"error": bad[1]})
            try:
                fname, ctype, text = db.export_session(sid, "md" if fmt == "docx" else fmt)
            except LookupError as e:
                return self._json(404, {"error": str(e)})
            body = text.encode("utf-8")
            if fmt == "docx":
                import tempfile

                import paper_export

                fname, ctype = fname[:-3] + ".docx", _OFFICE_MIME[".docx"]
                with tempfile.TemporaryDirectory() as tmp:
                    body = paper_export.markdown_to_docx(text, Path(tmp) / "chat.docx", Path(tmp), layout="page").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/sessions":
            lim = min(int(q.get("limit", ["200"])[0] or 200), 500)
            off = max(0, int(q.get("offset", ["0"])[0] or 0))
            gs = self._guest_scope()
            rows = db.list_sessions(1_000_000 if gs else lim, 0 if gs else off)  # a guest's old chat must not fall off the limit
            if gs:  # a share guest lists its own chat only
                rows = [s for s in rows if int(s["id"]) == int(gs["session_id"])]
            busy = _generating_sessions(int(gs["session_id"]) if gs else None)
            for r in rows:
                if int(r["id"]) in busy:
                    r["generating"] = True
            total = len(rows) if gs else db.count_sessions()
            return self._json(200, {"sessions": rows, "total": total, "offset": 0 if gs else off,
                                    "has_more": (not gs) and off + len(rows) < total})

        m_one = re.fullmatch(r"/api/sessions/(\d+)", path.rstrip("/"))
        if m_one:  # one chat by id, so an old chat opens even when the list only holds the newest
            row = db.get_session(int(m_one.group(1)))
            if not row or int(row.get("archived") or 0):
                return self._json(404, {"error": "That chat does not exist."})
            row["msg_count"] = db.count_session_messages(int(row["id"]))
            return self._json(200, {"session": row})

        if path == "/api/search":
            sq = q.get("q", [""])[0]
            date_f = q.get("date", [""])[0]
            lim = min(int(q.get("limit", ["80"])[0] or 80), 200)
            gs = self._guest_scope()
            found = db.search_messages_and_sessions(sq, date_f, 5000 if gs else lim)
            if gs:
                own = int(gs["session_id"])
                found["sessions"] = [s for s in found["sessions"] if int(s["id"]) == own]
                found["messages"] = [m for m in found["messages"] if int(m.get("session_id") or 0) == own]
            return self._json(200, found)

        if path == "/api/vault":
            tree = db.list_vault_tree()
            gs = self._guest_scope()
            if gs:
                own = int(gs["session_id"])
                for cat in tree["categories"]:
                    cat["sessions"] = [s for s in cat["sessions"] if int(s["id"]) == own]
                tree["recent"] = [s for s in db.list_sessions(1_000_000) if int(s["id"]) == own]
            return self._json(200, tree)

        if path == "/api/projects":
            # POST /api/projects has always written rows; without this nothing
            # could read them back, so no client could offer a project to pick.
            lim = min(int(q.get("limit", ["200"])[0] or 200), 500)
            return self._json(200, {"projects": db.list_projects(lim)})

        if path == "/api/summarize/today":
            summary = db.build_day_summary()
            return self._json(200, summary)

        if path == "/api/drops":
            return self._json(200, {"items": db.get_media_messages(), "latest_id": db.latest_id()})

        if path == "/api/chat/prefs":
            import chat_prefs

            try:
                sid = int(q.get("session_id", ["0"])[0] or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "session_id must be a number"})
            if sid <= 0:
                return self._json(400, {"ok": False, "error": "session_id is required"})
            denied = self._chat_prefs_gate(sid, write=False)
            if denied:
                return self._json(*denied)
            return self._json(200, {"ok": True, "session_id": sid,
                                    "instructions": chat_prefs.get(sid), "limit": chat_prefs.MAX_CHARS,
                                    "space": self._chat_space_info(sid)})

        if path == "/api/snippets":
            import snippets

            try:
                if self._guest_scope():
                    # Saved prompts are the host's own library, not part of the shared chat.
                    return self._json(200, {"ok": True, "items": [], "shared_view": True})
                return self._json(200, {"ok": True, "items": snippets.list_all()})
            except snippets.SnippetError as e:
                return self._json(e.status, {"ok": False, "error": str(e)})

        if path == "/api/chat/prompt-trace":
            # What one reply was actually sent to the model (prompt lens).
            # message_id names a reply; session_id alone returns that chat's latest.
            try:
                import prompt_trace

                mid = int(q.get("message_id", ["0"])[0] or 0)
                want_sid = int(q.get("session_id", ["0"])[0] or 0)
            except ValueError:
                return self._json(400, {"error": "message_id or session_id must be a number"})
            rec = prompt_trace.load(mid) if mid else prompt_trace.latest_for_session(want_sid)
            is_host = _is_host_request(self.headers, self.client_address[0])
            if not is_host and app_auth and hasattr(app_auth, "token_session_acl"):
                # A share guest reads its own shared chat and nothing else. Same
                # answer for "exists elsewhere" and "does not exist".
                scoped = app_auth.token_session_acl(self._request_token())
                if scoped and rec and int(rec["session_id"]) != int(scoped["session_id"]):
                    rec = None
            if not rec:
                return self._json(404, {
                    "ok": False,
                    "error": "not_recorded",
                    "detail": "No prompt record for this reply. Replies made before this "
                              "feature, or image and agent replies, are not recorded.",
                })
            trace = rec["trace"]
            if not is_host:
                # Memory notes come from the host's own vault. Other devices see that
                # the block was sent and how big it was, not what it says.
                trace = prompt_trace.redact_private(trace)
            return self._json(200, {"ok": True, **rec, "trace": trace, "host_view": is_host})

        if path == "/api/messages":
            since = int(q.get("since", ["0"])[0])
            sid = q.get("session_id", [None])[0]
            session_id = int(sid) if sid not in (None, "", "all") else None
            # Scoped share guests may only read their shared session
            if app_auth and hasattr(app_auth, "token_session_acl"):
                scoped = app_auth.token_session_acl(self._request_token())
                if scoped and not _is_local_host(ip):
                    session_id = int(scoped["session_id"])
            if q.get("full", ["0"])[0] == "1":
                try:  # a page of the chat; the default is the newest 500, as before
                    page = max(1, min(int(q.get("limit", ["500"])[0] or 500), 500))
                    before = int(q.get("before_id", ["0"])[0] or 0)
                except ValueError:
                    return self._json(400, {"error": "invalid limit or before_id"})
                grouped = db.messages_grouped(since_id=since, limit=page, session_id=session_id, before_id=before)
                if session_id:
                    grouped["generating"] = session_id in _generating_sessions(session_id)
                    if not self._guest_scope():  # a share shows the version that is open, and no other
                        import chat_versions

                        chat_versions.annotate(session_id, grouped["messages"])
                return self._json(200, self._messages_out(grouped))
            msgs = db.get_messages(since_id=since, session_id=session_id)
            return self._json(200, self._messages_out({"messages": msgs, "latest_id": db.latest_id()}))

        if path.startswith("/data/"):
            rel = unquote(path[6:]).replace("/", os.sep)
            if ".." in rel:
                return self._json(400, {"error": "bad path"})
            try:
                import access_policy
                lic = app_license.get_status() if app_license else {}
                business = bool(lic.get("business_features"))
                if not access_policy.is_download_allowed(
                    ip, is_local=_is_local_host(ip), business=business,
                ):
                    access_policy.request_access(ip, device_name_from_ua(ua, ip))
                    try:
                        if app_audit:
                            app_audit.log("download_denied", ip=ip, detail=rel[:200], ok=False)
                    except Exception:
                        pass
                    return self._json(403, {
                        "error": "download blocked — wait for host IP approval",
                        "access": "pending",
                    })
            except ImportError:
                pass
            data_root = DATA_DIR.resolve()
            p = db.FILES.parent / rel
            if not p.is_file():
                p = DATA_DIR / rel
            # S1-02: decide before the existence check so a guest cannot tell a
            # present credential file (403) from an absent one (404).
            if not _is_host_request(self.headers, self.client_address[0]):
                try:
                    real = p.resolve()
                except OSError:
                    real = p
                if not _guest_may_read_data(real, data_root):
                    try:
                        if app_audit:
                            app_audit.log("data_denied", ip=ip, detail=rel[:200], ok=False)
                    except Exception:
                        pass
                    return self._json(403, {"error": "host only"})
            if not p.is_file():
                return self._json(404, {"error": "missing"})
            # Containment guard: absolute / drive-relative names must not
            # escape the data directory even though ".." was already rejected.
            try:
                inside = p.resolve().relative_to(data_root).as_posix()
            except (ValueError, OSError):
                return self._json(400, {"error": "bad path"})
            if not _is_host_request(self.headers, self.client_address[0]):
                # A share guest only gets a file some message in its own chat points at.
                # A joined phone already passed _guest_may_read_data, so files/ and
                # thumbs/ stay readable (S1-02). Credentials never reach this line.
                gs = self._guest_scope(allow_query=True)
                if gs:
                    owners = _data_file_chats(inside)
                    if not owners or int(gs["session_id"]) not in owners:
                        return self._json(404, {"error": "missing"})
            ctype, extra = _data_response_plan(p.name)
            return self._send_file(p, ctype, extra)

        if path == "/api/space/status":
            if not _is_host_request(self.headers, self.client_address[0]):
                return self._json(403, {"error": "local host only"})
            return self._json(200, {"available": _resolve_space_exe() is not None})

        if path == "/api/access":
            try:
                import access_policy
                return self._json(200, access_policy.get_policy())
            except ImportError:
                return self._json(503, {"error": "unavailable"})

        if path == "/api/hub":
            try:
                import hub
                import license as app_license_mod
                q = parse_qs(urlparse(self.path).query)
                lic = app_license_mod.get_status() if app_license_mod else {}
                business = bool(lic.get("business_features"))
                join_base = ""
                with _tunnel_lock:
                    join_base = (_tunnel.get("url") or "").rstrip("/")
                if not join_base:
                    ips = local_ips()
                    if ips:
                        join_base = f"http://{ips[0]}:{PORT}"
                join_url, _ = self._join_url(join_base or "", ip)
                snap = hub.get_hub_snapshot(
                    host_ip=ip if _is_local_host(ip) else (local_ips()[0] if local_ips() else "127.0.0.1"),
                    business=business,
                    join_url=join_url,
                )
                return self._json(200, snap)
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/hub/peers/") and path.endswith("/events"):
            try:
                import hub
                peer_ip = hub.normalize_peer_ip(path.split("/")[-2])
                return self._json(200, {"events": db.list_hub_events(80, ip=peer_ip)})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        # Hub drill-down. A read, so it lives on GET — the Hub UI calls it with fetch().
        if path.startswith("/api/hub/peers/") and path.endswith("/activity"):
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import hub
                peer_ip = hub.normalize_peer_ip(path.split("/")[-2])
                return self._json(200, hub.get_peer_activity(peer_ip, host_ip=ip))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/health":
            try:
                import cortex_client
                # CRM snapshot: continuous poller + engine/memory planes
                # ?fresh=1 forces a live re-probe (Hosting page)
                q = parse_qs(urlparse(self.path).query)
                fresh = (q.get("fresh") or [""])[0].lower() in ("1", "true", "yes")
                return self._json(200, cortex_client.snapshot(fresh=fresh))
            except ImportError:
                return self._json(200, {"ok": False, "status": "unavailable"})

        if path == "/api/engine/activity":
            try:
                import cortex_client
                data = cortex_client.engine_activity()
                status = 200 if data.get("ok") else 503
                return self._json(status, data)
            except ImportError:
                return self._json(503, {"ok": False, "error": "cortex_client unavailable"})
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        # Cortex Routines / package Apps — namespaced so AirGPT /api/apps (ports) stays intact.
        if path == "/api/cortex/routines":
            try:
                import cortex_client
                data = cortex_client.routines_list()
                return self._json(200 if data.get("ok") else 503, data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/routines/") and path.endswith("/runs"):
            try:
                import cortex_client
                rid = path.rstrip("/").split("/")[-2]
                data = cortex_client.routines_runs(rid)
                return self._json(200 if data.get("ok") else int(data.get("_http") or 503), data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/cortex/apps":
            try:
                import cortex_client
                data = cortex_client.cortex_apps_list()
                return self._json(200 if data.get("ok") else 503, data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/cortex/goals":
            try:
                import cortex_client
                data = cortex_client.goals_list()
                return self._json(200 if data.get("ok") else 503, data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/goals/") and path.endswith("/seeks"):
            try:
                import cortex_client
                gid = path.split("/")[-2]
                data = cortex_client.goals_seeks(gid)
                return self._json(200 if data.get("ok") else 503, data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/goals/") and path.endswith("/values"):
            try:
                import cortex_client
                gid = path.split("/")[-2]
                data = cortex_client.goals_values(gid)
                return self._json(200 if data.get("ok") else 503, data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/goals/") and path.count("/") == 3:
            try:
                import cortex_client
                gid = path.rstrip("/").split("/")[-1]
                data = cortex_client.goals_get(gid)
                return self._json(200 if data.get("ok") else 503, data)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/engine/just-works":
            # GET = plan only, never applies. The apply path is POST + explicit
            # confirm, so the button can show what it would do first.
            try:
                import cortex_client
                data = cortex_client.engine_just_works({})
                return self._json(200 if data.get("ok") else 503, data)
            except ImportError:
                return self._json(503, {"ok": False, "error": "cortex_client unavailable"})
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/agents":
            try:
                import agent_runtime
                import agent_store
                agent_runtime.ensure_default_agent()
                pinned_only = (q.get("pinned", ["0"])[0] or "0") in ("1", "true", "yes")
                return self._json(200, {"agents": agent_store.list_agents(pinned_only=pinned_only)})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/skills":
            try:
                import invoke_registry

                skills = []
                for s in invoke_registry.list_skills():
                    summary = str(s.get("description") or "").strip()
                    # A pack with no real prose is a scratch file, not a skill — showing
                    # it as an empty card is worse than not showing it.
                    if len(summary) < 24:
                        continue
                    skills.append(
                        {
                            "id": s.get("id"),
                            "title": s.get("name") or s.get("id"),
                            "summary": summary[:180],
                            "tools": _skill_tools(s.get("path") or ""),
                            "enabled": bool(s.get("enabled")),
                            "scope": s.get("scope") or "off",
                        }
                    )
                return self._json(200, {"ok": True, "skills": skills})
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200], "skills": []})

        if path.startswith("/api/agents/runs/") and path.endswith("/events"):
            # Re-attach to a run that is still going (or just finished) after a refresh.
            try:
                import agent_runtime
                import agent_store
                rid = _route_int(path.split("/")[4])
                q = parse_qs(urlparse(self.path).query)
                after = _route_int((q.get("after") or ["0"])[0] or 0)
                if rid is None or after is None:
                    return self._json(400, {"error": _BAD_ID_SENTENCE})
                tail = agent_runtime.tail_run(rid, after)
                if tail is None:
                    agent_runtime.close_interrupted()  # an open row nothing here is running
                    row = next((r for r in agent_store.list_runs(None, 200) if int(r["id"]) == rid), None)
                    if not row:
                        return self._json(404, {"error": "run not found"})
                    return self._json(200, {"ok": True, "live": False, "run": row})
                self._sse_begin()
                for ev in tail:
                    if not self._sse_send(ev):
                        break
                return self._sse_end()
            except Exception:
                return self._json(400, {"error": _ROUTE_FAIL_SENTENCE})

        if path.startswith("/api/agents/") and path.endswith("/runs"):
            try:
                import agent_store
                aid = _route_int(path.split("/")[-2], lo=1)
                if aid is None:
                    return self._json(400, {"error": _BAD_ID_SENTENCE})
                return self._json(200, {"runs": agent_store.list_runs(aid)})
            except Exception:
                return self._json(400, {"error": _ROUTE_FAIL_SENTENCE})

        if path == "/api/agents/links":
            try:
                import agent_store
                return self._json(200, {"links": agent_store.list_links()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/rag/spaces":
            try:
                from rag import store as rag_store
                from rag.agents import seed_rag_agents

                seed_rag_agents()
                rag_store.init()
                return self._json(200, {"ok": True, "spaces": rag_store.list_spaces()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/rag/demo-variants":
            try:
                from rag import demo_variants

                return self._json(200, demo_variants.list_variants())
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/ontology"):
            try:
                from rag import ontology as rag_ontology

                sid = int(path.split("/")[4])
                force = (q.get("force", ["0"])[0] if isinstance(q, dict) else "0") in ("1", "true", "yes")
                return self._json(200, rag_ontology.ontology_for_space(sid, force=force))
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/demo-variant"):
            try:
                from rag import demo_variants

                sid = int(path.split("/")[4])
                return self._json(200, {"ok": True, **demo_variants.resolve_for_space(sid)})
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/export"):
            try:
                from rag import export_import as rag_pack

                sid = int(path.split("/")[4])
                include_chats = q.get("include_chats", ["1"])[0] not in ("0", "false", "no")
                body = rag_pack.export_space(sid, include_chats=include_chats)
                from rag import store as rag_store

                space = rag_store.get_space(sid) or {}
                slug = str(space.get("slug") or f"rag-{sid}")[:60]
                fname = f"airgpt-rag-{slug}-{datetime.now().strftime('%Y%m%d')}.zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            except ValueError as e:
                return self._json(404 if "not found" in str(e).lower() else 400, {"error": str(e)[:200]})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/sources"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                return self._json(200, {"ok": True, "sources": rag_store.list_sources(sid)})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/passages/"):
            # A cited passage with its neighbours, so a [n] chip can open the source.
            try:
                qs = parse_qs(urlparse(self.path).query or "")
                out = _rag_passage(int(path.rstrip("/").split("/")[-1]), int((qs.get("around") or ["3"])[0] or 3))
                if not out:
                    return self._json(404, {"ok": False, "error": "passage not found - the file may have been removed"})
                return self._json(200, {"ok": True, "passage": out})
            except ValueError:
                return self._json(400, {"ok": False, "error": "bad id"})
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/sources/") and path.endswith("/file"):
            # The original file, to read in a new tab. Host only like all of /api/rag.
            try:
                from rag import reveal as rag_reveal
                from rag import store as rag_store

                src = rag_store.get_source(int(path.split("/")[4]))
                target = rag_reveal.resolve_source_path(src)[0] if src else None
                if not target or not Path(target).is_file():
                    return self._json(404, {"ok": False, "error": "No file on disk for this source - it may have been moved or deleted."})
                if Path(target).stat().st_size > 200 * 1024 * 1024:
                    return self._json(413, {"ok": False, "error": "This file is too large to open here."})
                ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
                # Only types a browser shows without running anything are shown in
                # place; a document that could carry script is handed over as a download.
                inline = ctype in ("application/pdf", "text/plain", "text/csv", "text/markdown", "application/json") or (
                    ctype.startswith("image/") and ctype != "image/svg+xml"
                )
                body = Path(target).read_bytes()
                # The name the user knows (not the stored copy's prefixed name). Header values
                # are latin-1 only, so a non-ASCII name also goes in the RFC 5987 form.
                name = re.sub(r'[\x00-\x1f"\\/]', "", str(src.get("title") or "") or Path(target).name) or "file"
                from urllib.parse import quote as _q
                _ascii = name.encode("ascii", "replace").decode().replace("?", "_")
                self.send_response(200)
                self.send_header("Content-Type", ctype if inline else "application/octet-stream")
                self.send_header("Content-Disposition", f'{"inline" if inline else "attachment"}; filename="{_ascii}"; filename*=UTF-8\'\'{_q(name)}')
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "sandbox")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            except ValueError:
                return self._json(400, {"ok": False, "error": "bad id"})
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/ann-status"):
            try:
                from rag import vectors as rag_vectors

                sid = int(path.split("/")[4])
                return self._json(200, rag_vectors.ann_index_status(sid))
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/samples"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                qs = parse_qs(urlparse(self.path).query or "")
                lim = int((qs.get("limit") or ["8"])[0] or 8)
                lim = max(1, min(lim, 24))
                rows = rag_store.sample_parent_chunks(sid, limit=lim)
                chunks = []
                for r in rows or []:
                    chunks.append(
                        {
                            "id": r.get("id"),
                            "heading": r.get("heading") or "",
                            "path": r.get("path") or "",
                            "kind": r.get("kind") or "parent",
                            "text": (r.get("text") or "")[:500],
                        }
                    )
                return self._json(200, {"ok": True, "chunks": chunks})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/chats"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                return self._json(200, {"ok": True, "chats": rag_store.list_chats(sid)})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/chats/") and path.endswith("/messages"):
            try:
                from rag import store as rag_store

                cid = int(path.split("/")[4])
                return self._json(200, {"ok": True, "messages": rag_store.list_messages(cid)})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/ingest-jobs/"):
            try:
                from rag import store as rag_store

                jid = int(path.rstrip("/").split("/")[-1])
                job = rag_store.get_job(jid)
                if not job:
                    return self._json(404, {"error": "job not found"})
                return self._json(200, {"ok": True, "job": job})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/traces/"):
            try:
                from rag import store as rag_store

                tid = path.rstrip("/").split("/")[-1]
                tr = rag_store.get_trace(tid)
                if not tr:
                    return self._json(404, {"error": "trace not found"})
                return self._json(200, {"ok": True, "trace": tr})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/vectors":
            try:
                from rag import vectors as rag_vectors

                return self._json(200, rag_vectors.available())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/commands":
            try:
                import commands as commands_mod
                q = parse_qs(urlparse(self.path).query)
                prefix = (q.get("q") or q.get("prefix") or [""])[0]
                return self._json(200, {"commands": commands_mod.list_commands(prefix)})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/mentions/suggest":
            try:
                import mentions as mentions_mod
                q = parse_qs(urlparse(self.path).query)
                query = (q.get("q") or [""])[0]
                space_id = int((q.get("space_id") or ["0"])[0] or 0)
                return self._json(200, {"ok": True, "items": mentions_mod.suggest(query, space_id=space_id)})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/memory/overview":
            try:
                import agent_store
                return self._json(200, agent_store.memory_overview())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/memory/goals":
            try:
                import vault as vault_mod
                q = parse_qs(urlparse(self.path).query)
                project = (q.get("project") or ["general"])[0]
                goals = vault_mod.get_goals(project)
                folders = vault_mod.list_project_folders(project)
                return self._json(200, {"ok": True, "goals": goals, "folders": folders})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/memory/panel":
            try:
                import memory_index
                q = parse_qs(urlparse(self.path).query)
                sid = int((q.get("session_id") or ["0"])[0] or 0)
                project = (q.get("project") or [""])[0] or ""
                return self._json(200, memory_index.panel_payload(session_id=sid, project=project))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/memory/search":
            try:
                import memory_index
                q = parse_qs(urlparse(self.path).query)
                query = (q.get("q") or [""])[0]
                project = (q.get("project") or [""])[0]
                sid = int((q.get("session_id") or ["0"])[0] or 0)
                return self._json(200, {"ok": True, "hits": memory_index.search(query, project=project, session_id=sid)})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/models/probe":
            try:
                import model_probe
                return self._json(200, model_probe.probe())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/marketplace":
            try:
                import marketplace
                q = parse_qs(urlparse(self.path).query)
                suitable = (q.get("all") or [""])[0] not in ("1", "true", "yes")
                return self._json(
                    200,
                    marketplace.list_catalog(
                        effort=(q.get("effort") or [""])[0],
                        serving=(q.get("serving") or [""])[0],
                        category=(q.get("category") or [""])[0],
                        sort=(q.get("sort") or ["relevance"])[0],
                        only_fit=(q.get("fit") or [""])[0] in ("1", "true", "yes"),
                        suitable_only=suitable,
                    ),
                )
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/marketplace/jobs":
            try:
                import marketplace
                return self._json(200, marketplace.list_jobs())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/marketplace/trending":
            try:
                import marketplace
                q = parse_qs(urlparse(self.path).query)
                only_fit = (q.get("all") or [""])[0] not in ("1", "true", "yes")
                lim = int((q.get("limit") or ["24"])[0] or 24)
                return self._json(200, marketplace.hf_trending(limit=lim, only_fit=only_fit))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/marketplace/trials":
            try:
                import model_trial
                return self._json(200, model_trial.list_trials())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/profile":
            try:
                import serve_profile
                return self._json(200, serve_profile.detect_profile())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/isolation":
            try:
                import cortex_runtime
                return self._json(200, cortex_runtime.isolation_status())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/apps":
            try:
                import apps_hub
                return self._json(200, apps_hub.status())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/apps/") and path.endswith("/state") and path.count("/") == 4:
            try:
                import apps_hub

                app_id = path.split("/")[3]
                return self._json(200, apps_hub.get_app_state(app_id))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/apps/ports":
            try:
                import apps_hub

                return self._json(200, {"ok": True, "ports": apps_hub.allowlisted_ports()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/apps/") and path.count("/") == 3:
            # /api/apps/{id} — probe one
            try:
                import apps_hub
                app_id = path.rsplit("/", 1)[-1]
                if app_id in ("ports", "register", "start", "stop", "open"):
                    return self._json(404, {"error": "not found"})
                st = apps_hub.status()
                hit = next((a for a in st.get("apps") or [] if a.get("id") == app_id), None)
                return self._json(200, hit or {"ok": False, "error": "unknown app"})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/video/capability":
            try:
                import ltx2_video
                return self._json(200, ltx2_video.capability())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/video/jobs":
            try:
                import ltx2_video
                return self._json(200, ltx2_video.list_jobs())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/video/status/"):
            try:
                import ltx2_video
                return self._json(200, ltx2_video.status(path.rsplit("/", 1)[-1]))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/video/result/"):
            try:
                import ltx2_video
                return self._json(200, ltx2_video.result(path.rsplit("/", 1)[-1]))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/video/file/"):
            try:
                import ltx2_video
                p = ltx2_video.file_path(path.rsplit("/", 1)[-1])
                if not p:
                    return self._json(404, {"error": "file missing"})
                data = p.read_bytes()
                self.send_response(200)
                ctype = "video/mp4" if p.suffix.lower() == ".mp4" else "text/plain"
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self._cors()
                self.end_headers()
                self.wfile.write(data)
                return
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/hosting":
            try:
                import hosting
                # hosting.status() throttles its backend pings behind a TTL, but a cold
                # cache (or a .env re-point) still fans out to four backends. This route
                # is polled every 8s by the Hosting page, so it gets the same treatment
                # as /api/info: never hold the request thread on a hung backend. The
                # abandoned worker keeps running and warms the cache for the next poll.
                return self._json(200, _with_deadline(
                    hosting.status, _HOSTING_PENDING, timeout=3.0))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/hosting/engines":
            try:
                import netie_engine
                return self._json(200, netie_engine.list_engines())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/hosting/specs":
            try:
                import netie_engine
                return self._json(200, netie_engine.specs())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/usage":
            try:
                import hosting
                q = parse_qs(urlparse(self.path).query)
                lim = int((q.get("limit") or ["80"])[0] or 80)
                if (q.get("format") or [""])[0].lower() == "csv":
                    csv_body = hosting.usage_csv(lim)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/csv; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="airgpt-usage.csv"')
                    csv_bytes = csv_body.encode("utf-8")
                    self.send_header("Content-Length", str(len(csv_bytes)))
                    self._cors()
                    self.end_headers()
                    self.wfile.write(csv_bytes)
                    return
                return self._json(200, hosting.usage_summary(lim))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/workspace":
            try:
                import workspace_api
                return self._json(200, workspace_api.get_workspace())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/fs/tree":
            try:
                import workspace_api
                q = parse_qs(urlparse(self.path).query)
                rel = (q.get("path") or [""])[0]
                return self._json(200, workspace_api.list_tree(rel))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/fs/read":
            try:
                import workspace_api
                q = parse_qs(urlparse(self.path).query)
                rel = (q.get("path") or [""])[0]
                return self._json(200, workspace_api.read_file(rel))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/fs/find":
            try:
                import workspace_api
                q = parse_qs(urlparse(self.path).query)
                return self._json(200, workspace_api.find_paths((q.get("q") or [""])[0]))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/git/status":
            try:
                import agent_tools
                return self._json(200, agent_tools.git_status())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/git/diff":
            try:
                import agent_tools
                q = parse_qs(urlparse(self.path).query)
                rel = (q.get("path") or [""])[0]
                return self._json(200, agent_tools.git_diff(rel))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/git/fingerprint":
            try:
                import workspace_api
                q = parse_qs(urlparse(self.path).query)
                light = (q.get("light") or ["0"])[0] in ("1", "true", "yes")
                return self._json(200, workspace_api.fingerprint(light=light))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/git/summary":
            try:
                import workspace_api
                return self._json(200, workspace_api.git_summary())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/git/branches":
            try:
                import workspace_api
                return self._json(200, workspace_api.list_branches())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openide/ready":
            try:
                import key_vault
                import cursor_bridge
                q = parse_qs(urlparse(self.path).query)
                backend = (q.get("backend") or [cursor_bridge.get_backend()])[0]
                return self._json(200, key_vault.ready_for_backend(str(backend)))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openvault/status":
            try:
                import openvault_bridge
                return self._json(200, openvault_bridge.status())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openvault/ping":
            try:
                import openvault_bridge
                return self._json(200, openvault_bridge.ping())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openvault/mesh":
            try:
                import openvault_bridge
                return self._json(200, openvault_bridge.mesh())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openvault/connect-pack":
            try:
                import openvault_bridge
                return self._json(200, openvault_bridge.connect_pack())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openvault/keyvault":
            try:
                import openvault_bridge
                return self._json(200, openvault_bridge.keyvault_snapshot())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openvault/detect":
            try:
                import openvault_bridge
                project = str(q.get("project", [""])[0] or "")
                pth = str(q.get("path", [""])[0] or "")
                return self._json(200, openvault_bridge.detect_project(project, pth))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openide/last-run":
            try:
                import cursor_bridge
                return self._json(200, cursor_bridge.last_run_info())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/runs":
            try:
                import agent_store
                q = parse_qs(urlparse(self.path).query)
                lim = int((q.get("limit") or ["30"])[0] or 30)
                aid = (q.get("agent_id") or [""])[0]
                agent_id = int(aid) if aid else None
                return self._json(200, {"runs": agent_store.list_runs(agent_id, lim)})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/workflows":
            try:
                import workflow_engine
                return self._json(200, {"ok": True, "workflows": workflow_engine.list_workflows()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/workflows/tasks":
            try:
                import workflow_engine
                return self._json(200, workflow_engine.snapshot())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/workflows/task/") and path.endswith("/events"):
            try:
                import cortex_client

                tid = path[len("/api/workflows/task/") : -len("/events")].strip("/")
                if not tid or tid.startswith("agent_run_"):
                    return self._json(404, {"error": "SSE only for Cortex workflow runs"})
                cortex_client.ensure_engine(wait_sec=4.0)
                base, key = cortex_client._cfg()
                import urllib.request

                req = urllib.request.Request(
                    f"{base}/api/workflows/task/{tid}/events",
                    headers=cortex_client._headers(key),
                )
                try:
                    upstream = urllib.request.urlopen(req, timeout=300)
                except Exception as e:
                    return self._json(503, {"error": "Workflow engine is not reachable: " + str(e)[:160]})
                with upstream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        while True:
                            chunk = upstream.read(1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionError):
                        pass
                    except Exception as e:
                        # Headers are gone: say it as an event, never as a second status line.
                        try:
                            err = json.dumps({"error": "Workflow stream stopped: " + str(e)[:160]})
                            self.wfile.write(("event: error\ndata: " + err + "\n\n").encode())
                            self.wfile.flush()
                        except Exception:
                            pass
                return
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/workflows/task/"):
            try:
                import workflow_engine
                tid = path.rsplit("/", 1)[-1]
                task = workflow_engine.get_task(tid)
                if not task:
                    return self._json(404, {"error": "unknown task"})
                return self._json(200, {"ok": True, "task": task})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/settings":
            try:
                import cortex_orchestrator
                return self._json(200, cortex_orchestrator.get_settings())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/recipes":
            try:
                import cortex_orchestrator
                return self._json(200, {"recipes": cortex_orchestrator.list_recipes()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/pending":
            try:
                import cortex_orchestrator
                return self._json(200, {"runs": cortex_orchestrator.list_pending()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/cortex/invoke":
            try:
                import invoke_registry
                return self._json(200, invoke_registry.catalog())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/invoke/skills":
            try:
                import invoke_registry
                return self._json(200, {"ok": True, "skills": invoke_registry.list_skills()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/invoke/rules":
            try:
                import invoke_registry
                return self._json(200, {"ok": True, **invoke_registry.rules_context()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openide/backend":
            try:
                import cursor_bridge
                return self._json(200, {"backend": cursor_bridge.get_backend(), "options": cursor_bridge.backends()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openforge/status":
            try:
                import openforge_chip
                return self._json(200, openforge_chip.status())
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/openforge/designs":
            try:
                import openforge_chip
                return self._json(200, {"designs": openforge_chip.list_designs()})
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/terminal/session":
            try:
                import terminal_pty
                import workspace_api
                ws = workspace_api.get_workspace()
                return self._json(200, terminal_pty.start_session(ws.get("root") or ""))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        return self._json(404, {"error": "not found"})

    def do_POST(self):
        global _server_mode, AI_AUTO, _client_ai_enabled
        ip = self._client_ip()
        ua = self.headers.get("User-Agent", "")
        path = urlparse(self.path).path
        if not self._gate(path):
            return
        if path == "/api/crew" or path.startswith("/api/crew/"):
            return self._crew(path)
        if path == "/api/suite":
            import suite_bar
            return self._json(*suite_bar.offered(self._body()))
        if path == "/api/establish":
            return self._handle_establish()

        if path == "/api/push/notify":
            import push_notify
            try:
                data = json.loads(self._body().decode() or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                data = None
            code, out = push_notify.notify(data)
            return self._json(code, out)

        if path == "/api/legal/accept":  # host-only: _HOST_ONLY_WRITE_PATHS, gated above
            return self._handle_legal_accept()

        if path == "/api/presence/typing":
            try:
                import presence

                data = json.loads(self._body().decode() or "{}")
                sid = int(data.get("session_id") or 0)
                return self._json(200, presence.set_typing(sid, ip, bool(data.get("typing"))))
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/chat/prefs":
            return self._handle_chat_prefs_post()
        if path == "/api/chat/version":
            return self._handle_chat_version()
        if path == "/api/chat/web-words":
            return self._handle_web_words()

        if path == "/api/chat/cancel":
            return self._handle_chat_cancel()

        if path == "/api/chat/stream":
            if app_auth and hasattr(app_auth, "token_session_acl") and not _is_local_host(ip):
                scoped = app_auth.token_session_acl(self._request_token())
                if scoped and scoped.get("acl") == "view":
                    return self._json(403, {"error": "This share is view-only"})
            dname = hostname()
            return self._handle_chat_stream(ip, dname)

        if path in ("/api/snippets", "/api/snippets/delete"):
            import snippets

            # Share guests (any scoped token) may read but never change the library.
            if app_auth and hasattr(app_auth, "token_session_acl"):
                if app_auth.token_session_acl(self._request_token()):
                    return self._json(403, {"ok": False, "error": "Shared links cannot change saved prompts."})
            try:
                data = json.loads(self._body().decode() or "{}")
                if not isinstance(data, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"ok": False, "error": "The request was not valid."})
            try:
                if path == "/api/snippets/delete":
                    snippets.delete(str(data.get("id") or ""))
                    return self._json(200, {"ok": True})
                item = snippets.save(data.get("title"), data.get("body"), str(data.get("id") or "") or None)
                return self._json(200, {"ok": True, "item": item})
            except snippets.SnippetError as e:
                return self._json(e.status, {"ok": False, "error": str(e)})

        if path == "/api/chat/project-suggest":
            return self._handle_project_suggest()

        if path == "/api/messages":
            # Share-guest ACL: view-only tokens cannot post
            if app_auth and hasattr(app_auth, "token_session_acl") and not _is_local_host(ip):
                scoped = app_auth.token_session_acl(self._request_token())
                if scoped and scoped.get("acl") == "view":
                    return self._json(403, {"error": "This share is view-only — ask host for post access"})
            ctype = self.headers.get("Content-Type", "")
            dname = hostname()
            if "multipart" in ctype:
                form = _parse_multipart(self._body(), ctype)
                dname = str(form.get("device_name", dname))[:40]
                text = str(form.get("text", ""))
                sid = int(form.get("session_id", 0) or 0)
                skip_ai = str(form.get("no_ai", "")).lower() in ("1", "true", "yes")
                auto_clip = str(form.get("auto_clipboard", "")).lower() in ("1", "true", "yes")
                up = form.get("file")
                if isinstance(up, dict):
                    fdata = up.get("data", b"")
                    if not fdata:
                        return self._json(400, {"error": "empty file"})
                    if len(fdata) > MAX_BYTES:
                        return self._json(400, {"error": "file too large"})
                    is_img = (up.get("filename") or "").lower().endswith(
                        (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif")
                    ) or fdata.startswith(b"\x89PNG") or fdata.startswith(b"\xff\xd8")
                    # No session + no AI → today's daily text or image chat
                    if not sid and (skip_ai or not (_client_ai_enabled and AI_AUTO)):
                        if is_img:
                            daily = db.get_or_create_daily_image_session()
                        else:
                            daily = db.get_or_create_daily_text_session()
                        sid = daily["id"]
                        msg = post_message(
                            ip, dname, text=text, file_data=fdata, filename=up.get("filename"),
                            source="chat", session_id=sid, auto_analyze=False, auto_clipboard=auto_clip,
                        )
                    # AI photo without open chat → new categorized AI chat
                    elif not sid and is_img and not skip_ai and _client_ai_enabled and AI_AUTO:
                        msg = post_capture_image(
                            ip, dname, fdata, up.get("filename") or "photo.jpg", "chat", with_ai=True,
                        )
                        if msg:
                            sid = int(msg.get("session_id") or 0)
                    else:
                        if not sid:
                            daily = db.get_or_create_daily_image_session() if is_img else db.get_or_create_daily_text_session()
                            sid = daily["id"]
                        # A document attached to a question must be in THIS chat, even when the same
                        # file was added to another chat before (otherwise the model never reads it).
                        msg = post_message(
                            ip, dname, text=text, file_data=fdata, filename=up.get("filename"),
                            source="chat", session_id=sid, auto_analyze=not skip_ai, auto_clipboard=auto_clip,
                            allow_duplicate=not is_img,
                        )
                        if not msg and not is_img:
                            msg = db.message_by_hash_in_session(hashlib.sha256(fdata).hexdigest(), sid)
                            if msg:
                                return self._json(200, {"ok": True, "duplicate": True, "message": msg})
                elif text.strip():
                    if not sid:
                        daily = db.get_or_create_daily_text_session()
                        sid = daily["id"]
                    msg = post_message(ip, dname, text=text, source="chat", session_id=sid)
                else:
                    return self._json(400, {"error": "empty"})
            else:
                data = json.loads(self._body().decode() or "{}")
                dname = str(data.get("device_name", dname))[:40]
                text = str(data.get("text", ""))
                sid = int(data.get("session_id", 0) or 0)
                mode = str(data.get("mode", "general"))
                if data.get("ai_mode"):
                    blocked = _ai_lockdown_block()
                    if blocked:
                        return self._json(
                            403,
                            {
                                "ok": False,
                                "error": blocked["error"],
                                "by": blocked.get("by") or "host",
                            },
                        )
                    if not text.strip():
                        return self._json(400, {"error": "question required"})
                    reply_to_id = int(data.get("reply_to_id", 0) or 0)
                    reply_snippet = str(data.get("reply_snippet", ""))[:500]
                    parent_session_id = int(data.get("parent_session_id", 0) or 0)
                    if reply_to_id or reply_snippet:
                        if reply_to_id and not reply_snippet:
                            rm = db.get_message(reply_to_id)
                            if rm:
                                reply_snippet = (rm.get("text") or rm.get("ai_analysis") or "")[:500]
                        cat = db.MODE_TO_CATEGORY.get(mode, "general")
                        sess = db.create_reply_session(
                            parent_session_id or sid, text[:60] or "Reply", reply_snippet, category=cat,
                        )
                        sid = sess["id"]
                    elif not sid:
                        scratch_sid = _route_new_chat(text)
                        if scratch_sid:
                            sid = scratch_sid  # small-talk → shared Scratch space
                        else:
                            sess = db.create_session("New chat", capture_type="ai")
                            sid = sess["id"]
                    user_msg = db.add_message(device_ip=ip, device_name=dname, text=text, source="ai-chat", session_id=sid,
                                              attachment_ids=_clean_attach_ids(data.get("attachment_ids")))
                    # Soft-title from first user question until AI replies
                    db.maybe_set_ai_session_title(sid, text.strip()[:60])
                    depth = str(data.get("depth", "normal"))
                    target = None
                    for cid in (data.get("context_ids") or [])[:3]:
                        ctx = db.get_message(int(cid))
                        if ctx and ctx["kind"] == "image":
                            target = ctx
                            break
                    if not target and sid:
                        target = db.get_latest_image_context(sid)
                    if target and (target.get("vision_cache") or target.get("ai_analysis")):
                        queue_analysis(int(target["id"]), text, mode=mode, session_id=sid, depth=depth)
                        return self._json(200, {"ok": True, "message": user_msg, "ai": "queued", "context_id": target["id"], "session_id": sid})
                    _all = _clean_attach_ids(data.get("attachment_ids"), None)
                    note = _left_out_note(_all[12:], (sid, parent_session_id), _all[:12])
                    if note:
                        db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=note.strip(), kind="text", source="ai", session_id=sid)
                        bump_sync()
                    queue_text_chat(
                        text, mode=mode, session_id=sid,
                        restrict_links=not _is_host_request(self.headers, self.client_address[0]),
                        attachments=_attachment_files(data.get("attachment_ids") or [], (sid, parent_session_id)),
                    )
                    return self._json(200, {"ok": True, "message": user_msg, "ai": "queued_text", "session_id": sid})
                if not sid:
                    daily = db.get_or_create_daily_text_session()
                    sid = daily["id"]
                msg = post_message(ip, dname, text=text, source="chat", session_id=sid)
            if not msg:
                return self._json(200, {"ok": True, "duplicate": True})
            out = {"ok": True, "message": msg}
            if msg.get("kind") == "file" and ai_engine and msg.get("filepath"):
                # Tell the client now whether the model will be able to read this file.
                text, why = ai_engine.extract_attachment_text(db.DATA_DIR / msg["filepath"], msg.get("filename") or "")
                import chat_files

                out["attach"] = {"readable": not why, "reason": why, "chars": len(text), "cut": False, "note": ""}
                if not why and Path(str(msg.get("filename") or "")).suffix.lower() in chat_files.SHEET_EXT:
                    try:
                        sheets = chat_files.load_sheets(db.DATA_DIR / msg["filepath"], msg.get("filename") or "")
                    except Exception:
                        sheets = []
                    if sheets:
                        out["attach"]["rows"] = sum(sh.rows for sh in sheets)
                        out["attach"]["note"] = (
                            f"{out['attach']['rows']:,} rows" + (f" in {len(sheets)} sheets" if len(sheets) > 1 else "")
                            + ". Totals are worked out over every row.")
                if not out["attach"]["note"] and len(text) > ai_engine.ATTACH_MAX_CHARS_FILE:
                    out["attach"]["note"] = "Long file. All of it is searched for what you ask."
            return self._json(200, out)

        if path == "/api/clipboard":
            data = json.loads(self._body().decode() or "{}")
            mid = int(data.get("message_id", 0) or 0)
            text = str(data.get("text", ""))
            # Phone peers default to llm_edit — clipboard publish requires read_paste.
            if not _is_local_host(ip):
                try:
                    import access_policy as _ap

                    if not _ap.may_clipboard_publish(ip, is_local=False):
                        return self._json(
                            403,
                            {
                                "error": "Clipboard paste disabled for this device. Approve with read_paste, or use LLM chat only.",
                                "capability": "llm_edit",
                            },
                        )
                except Exception:
                    pass
            if mid:
                msg = db.get_message(mid)
                kind = copy_message_to_clipboard(msg)
                if not kind:
                    return self._json(400, {"error": "nothing to copy"})
                return self._json(200, {"ok": True, "kind": kind})
            if text.strip():
                ok = write_clipboard_text(text)
                return self._json(200 if ok else 500, {"ok": ok, "kind": "text" if ok else ""})
            return self._json(400, {"error": "empty"})

        if path == "/api/input-notes/start":
            if not input_notes:
                return self._json(503, {"error": "input notes unavailable"})
            return self._json(200, input_notes.start_recording())

        if path == "/api/input-notes/stop":
            if not input_notes:
                return self._json(503, {"error": "input notes unavailable"})
            return self._json(200, input_notes.stop_recording())

        if path == "/api/input-notes/append":
            if not input_notes:
                return self._json(503, {"error": "input notes unavailable"})
            data = json.loads(self._body().decode() or "{}")
            ch = data.get("char", "")
            text = data.get("text", "")
            if ch:
                input_notes.append_char(str(ch))
            elif text:
                input_notes.append_text(str(text), source="browser")
            return self._json(200, input_notes.status())

        if path == "/api/admin/validate-all":
            if not admin_dashboard:
                return self._json(503, {"error": "admin unavailable"})
            return self._json(200, admin_dashboard.validate_all())

        if path == "/api/admin/validate":
            if not admin_dashboard:
                return self._json(503, {"error": "admin unavailable"})
            data = json.loads(self._body().decode() or "{}")
            wid = str(data.get("worker_id", ""))
            if not wid:
                return self._json(400, {"error": "worker_id required"})
            return self._json(200, admin_dashboard.validate_worker(wid))

        if path == "/api/analyze":
            data = json.loads(self._body().decode() or "{}")
            mid = int(data.get("message_id", 0))
            question = str(data.get("question", "")).strip() or None
            mode = str(data.get("mode", "general"))
            depth = str(data.get("depth", "normal"))
            sid = int(data.get("session_id", 0) or 0)
            msg = db.get_message(mid)
            if not msg or msg["kind"] != "image":
                return self._json(400, {"error": "image message required"})
            queue_analysis(mid, question, mode=mode, session_id=sid, depth=depth)
            return self._json(200, {"ok": True, "status": "queued"})

        if path == "/api/sessions/fork":
            try:
                data = json.loads(self._body().decode() or "{}")
                sid = int(data.get("session_id") or 0)
                mid = int(data.get("upto_message_id") or 0)
            except (ValueError, TypeError):
                return self._json(400, {"error": "session_id and upto_message_id must be numbers"})
            bad = self._chat_tools_guard(sid, write=True)
            if bad:
                return self._json(bad[0], {"error": bad[1]})
            try:
                forked = db.fork_session(sid, mid)
                return self._json(200, forked)
            except LookupError as e:
                return self._json(404, {"error": str(e)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/sessions":
            data = json.loads(self._body().decode() or "{}")
            title = str(data.get("title", "New chat"))[:80]
            sess = db.create_session(title)
            # New chats default to General unless the client already picked a mode.
            cat = db.MODE_TO_CATEGORY.get(str(data.get("mode") or "general"), "general")
            db.update_session_meta(sess["id"], category=cat)
            return self._json(200, {"session": sess})

        if path == "/api/projects":
            data = json.loads(self._body().decode() or "{}")
            name = str(data.get("name", "")).strip()
            cat = str(data.get("category", "general"))
            if not name:
                return self._json(400, {"error": "name required"})
            return self._json(200, {"project": db.create_project_under_category(name, cat)})

        if path == "/api/access/passcode-required":
            # Host-only, and deliberately NOT under /api/auth/ — _auth_ok lets every
            # /api/auth/* path through unauthenticated, so a phone could have flipped
            # its own gate off. A valid guest token is not enough either: the request
            # must come from this machine, unproxied.
            direct = self.client_address[0]
            # Stricter than _forwarded_client_ip, which only trusts these headers when
            # the Host looks like a known tunnel domain. The UI running on this PC never
            # sends any of them, so their mere presence means something relayed the
            # request — and a relayed request must not be able to open the LAN.
            proxied = any(
                (self.headers.get(h) or "").strip()
                for h in ("X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP", "Forwarded")
            )
            if not _is_local_host(direct) or proxied or not _is_host_request(self.headers, direct):
                if app_audit:
                    app_audit.log("passcode_toggle", ip=ip, detail="refused: not host", ok=False)
                return self._json(403, {"ok": False, "error": "Host only — change this on the PC"})
            if not app_auth:
                return self._json(503, {"ok": False, "error": "auth unavailable"})
            try:
                data = json.loads(self._body().decode() or "{}")
            except json.JSONDecodeError:
                return self._json(400, {"ok": False, "error": "invalid json"})
            required = data.get("required", True)
            if isinstance(required, str):
                required = required.lower() not in ("0", "false", "no", "off")
            out = app_auth.set_passcode_required(bool(required))
            if app_audit:
                app_audit.log(
                    "passcode_toggle", ip=ip,
                    detail=("armed" if required else "DISARMED — LAN open"),
                    ok=bool(out.get("ok")),
                )
            return self._json(200 if out.get("ok") else 400, out)

        if path == "/api/access/approve":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import access_policy
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, access_policy.approve(data.get("ip", ""), data.get("name", ""), capability=str(data.get("capability", "llm_edit") or "llm_edit")))
            except ImportError:
                return self._json(503, {"error": "unavailable"})

        if path == "/api/access/deny":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import access_policy
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, access_policy.deny(data.get("ip", "")))
            except ImportError:
                return self._json(503, {"error": "unavailable"})

        if path == "/api/access/mode":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import access_policy
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, access_policy.set_mode(str(data.get("mode", "open"))))
            except ImportError:
                return self._json(503, {"error": "unavailable"})

        if path == "/api/mode":
            data = json.loads(self._body().decode() or "{}")
            m = str(data.get("mode", "general"))
            if m in db.MODE_TO_CATEGORY:
                _server_mode = m
            return self._json(200, {"mode": _server_mode})

        if path == "/api/ai/config":
            data = json.loads(self._body().decode() or "{}")
            if "auto" in data:
                AI_AUTO = bool(data["auto"])
            if "client_ai" in data:
                _client_ai_enabled = bool(data["client_ai"])
            return self._json(200, {"auto": AI_AUTO and _client_ai_enabled, "client_ai": _client_ai_enabled})

        if path == "/api/ai/mode":
            data = json.loads(self._body().decode() or "{}")
            _client_ai_enabled = bool(data.get("enabled", True))
            if app_audit:
                app_audit.log("ai_mode", ip=ip, detail="on" if _client_ai_enabled else "off")
            return self._json(200, {"enabled": _client_ai_enabled})

        if path == "/api/license":
            data = json.loads(self._body().decode() or "{}")
            if not app_license:
                return self._json(400, {"error": "license module unavailable"})
            if data.get("activate"):
                return self._json(200, app_license.activate_license(
                    str(data.get("key", "")), str(data.get("email", "")),
                ))
            if data.get("email"):
                out = app_license.set_email(str(data["email"]))
                if netie_id:
                    try:
                        netie_id.link_local(email=str(data["email"]), product="airgpt", sku="personal")
                    except Exception:
                        pass
                return self._json(200, out)
            return self._json(400, {"error": "activate or email required"})

        if path == "/api/netie/account":
            if not netie_id:
                return self._json(400, {"error": "netie_id unavailable"})
            data = json.loads(self._body().decode() or "{}")
            action = str(data.get("action") or "link").lower()
            if action == "logout":
                return self._json(200, netie_id.clear_session())
            if action == "login":
                return self._json(200, netie_id.login_online(
                    str(data.get("email") or ""),
                    str(data.get("password") or ""),
                ))
            return self._json(200, netie_id.link_local(
                email=str(data.get("email") or ""),
                product=str(data.get("product") or "airgpt"),
                sku=str(data.get("sku") or "personal"),
                session_token=str(data.get("session_token") or ""),
            ))

        if path == "/api/settings":
            if not app_settings:
                return self._json(400, {"error": "settings unavailable"})
            # Writes provider API keys into env.local — host machine only
            # (matches the host-only gate on reading keys via GET ?keys=1).
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            data = json.loads(self._body().decode() or "{}")
            try:
                out = app_settings.update_settings(data)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            try:  # a new key means the old refusal no longer applies: try it for real
                import ai_engine as _ae
                _ae.clear_cooldown_for_keys(data)
            except Exception:
                pass
            return self._json(200, out)

        if path == "/api/github/auth/start":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import github_auth
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, github_auth.start_device_flow(broad=bool(data.get("broad"))))
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/github/auth/poll":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import github_auth
                data = json.loads(self._body().decode() or "{}")
                out = github_auth.poll_device_flow(str(data.get("device_code") or ""))
                if out.get("ok") and out.get("access_token"):
                    token = out.pop("access_token")
                    saved = github_auth.persist_token(token, app_settings)
                    if not saved.get("ok"):
                        return self._json(500, saved)
                    st = github_auth.status()
                    return self._json(200, {
                        "ok": True,
                        "connected": st.get("connected"),
                        "login": st.get("login"),
                        "scope": out.get("scope"),
                    })
                return self._json(200, out)
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/github/auth/disconnect":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import github_auth
                return self._json(200, github_auth.clear_token(app_settings))
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)[:200]})

        if path == "/api/openfree/enable":
            # Host-only: sets env flags + launches the OpenFree gateway sidecar.
            if not _is_local_host(ip):
                return self._json(403, {"ok": False, "error": "host only"})
            try:
                import openfree
                # Where it cannot start, say so before touching any setting.
                if not openfree._port_open() and openfree.cannot_run():
                    return self._json(200, openfree.enable())
                if app_settings:
                    app_settings.update_settings(
                        {"OMNIROUTE_ENABLED": "1", "OMNIROUTE_BASE_URL": openfree.BASE_URL}
                    )
                return self._json(200, openfree.enable())
            except Exception as e:
                return self._json(500, {"ok": False, "error": f"openfree: {e}"[:200]})

        if path == "/api/auth/init":
            if not app_auth:
                return self._json(400, {"error": "auth unavailable"})
            if not _is_host_request(self.headers, self.client_address[0]):
                return self._json(403, {"ok": False, "error": "Only the host computer can set the first passcode."})
            data = json.loads(self._body().decode() or "{}")
            return self._json(200, app_auth.init_workspace(
                str(data.get("email", "")), str(data.get("passcode", "")),
            ))

        if path == "/api/auth/join":
            if not app_auth:
                return self._json(400, {"error": "auth unavailable"})
            if self._passcode_rate_limited(ip):
                if app_audit:
                    app_audit.log("auth_blocked", ip=ip, detail="passcode/join throttle", ok=False)
                return self._json(429, {"ok": False, "error": "Too many attempts — wait a few minutes."})
            data = json.loads(self._body().decode() or "{}")
            passcode = str(data.get("passcode", ""))
            join_code = str(data.get("join_code", "") or data.get("code", ""))
            device_id = str(data.get("device_id", "") or self.headers.get("X-Device-Id", ""))[:80]
            display_name = str(data.get("display_name", "") or self.headers.get("X-Device-Name", ""))[:120]
            if join_code and hasattr(app_auth, "redeem_join_code"):
                import hub
                r = hub.redeem_join_code(join_code, ip=ip, device_id=device_id, display_name=display_name)
            else:
                r = app_auth.join_workspace(passcode)
                if r.get("ok"):
                    try:
                        import hub
                        hub.touch_peer(ip, device_id=device_id, display_name=display_name, join_method="passcode")
                    except Exception:
                        pass
            if r.get("ok"):
                if app_audit:
                    app_audit.log("auth_join", ip=ip, detail="join code" if join_code else "passcode join", ok=True)
            else:
                self._note_passcode_fail(ip)
                if app_audit:
                    app_audit.log("auth_fail", ip=ip, detail="join code" if join_code else "passcode join", ok=False)
            return self._json(200, r)

        if path == "/api/hub/join-code":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import hub
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, hub.create_join_code(
                    str(data.get("access_level", "read_write")),
                    host_token=self._request_token(),
                    host_verified=_is_local_host(ip),
                ))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/hub/peers/") and path.endswith("/acl"):
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import hub
                # Must normalize — encodeURIComponent IPv6 without unquote used to
                # create ghost peers keyed as 2a02%3A… / 2a02%253A…
                peer_ip = hub.normalize_peer_ip(path.split("/")[-2])
                if not peer_ip:
                    return self._json(400, {"error": "invalid peer ip"})
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, hub.set_peer_acl(
                    peer_ip,
                    str(data.get("access_level", "read_write")),
                    admin_name=str(data.get("display_name", "")),
                ))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/hub/peers/") and path.endswith("/rename"):
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import hub
                peer_ip = hub.normalize_peer_ip(path.split("/")[-2])
                if not peer_ip:
                    return self._json(400, {"error": "invalid peer ip"})
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, hub.rename_peer(peer_ip, str(data.get("display_name", ""))))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path.startswith("/api/hub/peers/") and path.endswith("/kick"):
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import hub
                peer_ip = hub.normalize_peer_ip(path.split("/")[-2]) or path.split("/")[-2]
                return self._json(200, hub.kick_peer(peer_ip))
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/hub/lockdown":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import hub
                data = json.loads(self._body().decode() or "{}")
                on = bool(data.get("on"))
                return self._json(
                    200,
                    hub.set_lockdown(
                        on,
                        reason=str(data.get("reason") or ""),
                        by=str(data.get("by") or "host"),
                    ),
                )
            except Exception as e:
                return self._json(503, {"error": str(e)[:200]})

        if path == "/api/auth/qr-redeem":
            if not app_auth:
                return self._json(400, {"error": "auth unavailable"})
            if self._passcode_rate_limited(ip):
                if app_audit:
                    app_audit.log("auth_blocked", ip=ip, detail="qr-redeem throttle", ok=False)
                return self._json(429, {"ok": False, "error": "Too many attempts — wait a few minutes."})
            data = json.loads(self._body().decode() or "{}")
            qr_tok = str(data.get("qr_token", ""))
            # Prefer session-share redeem when token is a share token
            r = None
            if hasattr(app_auth, "redeem_project_share"):
                r = app_auth.redeem_project_share(qr_tok)
                if r.get("ok"):
                    if app_audit:
                        app_audit.log("auth_project_share_ok", ip=ip, detail=qr_tok[:20], ok=True)
                    try:
                        import hub
                        hub.touch_peer(
                            ip,
                            device_id=str(data.get("device_id", "") or self.headers.get("X-Device-Id", ""))[:80],
                            display_name=str(data.get("display_name", "") or self.headers.get("X-Device-Name", ""))[:120],
                            join_method="qr",
                            logged_in=True,
                            access_level=r.get("access_level", "read_only"),
                        )
                    except Exception:
                        pass
                    return self._json(200, r)
            if hasattr(app_auth, "redeem_session_share"):
                r = app_auth.redeem_session_share(qr_tok)
                if not r.get("ok"):
                    r = app_auth.redeem_qr_token(qr_tok)
            else:
                r = app_auth.redeem_qr_token(qr_tok)
            if r.get("ok") and app_audit:
                detail = "session share" if r.get("session_id") else "auto join via QR"
                app_audit.log("auth_qr_scan", ip=ip, detail=detail, ok=True)
                try:
                    import hub
                    hub.touch_peer(
                        ip,
                        device_id=str(data.get("device_id", "") or self.headers.get("X-Device-Id", ""))[:80],
                        display_name=str(data.get("display_name", "") or self.headers.get("X-Device-Name", ""))[:120],
                        join_method="qr" if r.get("session_id") else "share",
                        logged_in=True,
                        access_level=r.get("access_level", "read_only"),
                    )
                except Exception:
                    pass
            elif app_audit:
                app_audit.log("auth_qr_fail", ip=ip, detail=qr_tok[:20], ok=False)
            if not r.get("ok"):
                self._note_passcode_fail(ip)
            return self._json(200, r)

        if path.endswith("/share") and path.startswith("/api/sessions/"):
            if not app_auth:
                return self._json(503, {"error": "auth unavailable"})
            try:
                sid = int(path.rstrip("/").split("/")[-2])
            except ValueError:
                return self._json(400, {"error": "bad session id"})
            data = json.loads(self._body().decode() or "{}")
            acl = str(data.get("acl", "view"))
            access_level = str(data.get("access_level", ""))
            r = app_auth.issue_session_share(
                sid,
                acl=acl,
                access_level=access_level,
                host_token=self._request_token(),
                host_verified=_is_local_host(ip),
            )
            if not r.get("ok"):
                return self._json(400, r)
            # Build share URL from preferred base
            base = ""
            with _tunnel_lock:
                base = (_tunnel.get("url") or "").rstrip("/")
            if not base:
                ips = local_ips()
                if ips:
                    base = f"http://{ips[0]}:{PORT}"
            share_url = ""
            if base and r.get("share_token"):
                share_url = f"{base}/?qr={r['share_token']}&session={sid}"
            if app_audit:
                app_audit.log(
                    "session_share",
                    ip=ip,
                    detail=f"session={sid} acl={acl}",
                    ok=True,
                )
            return self._json(200, {**r, "share_url": share_url})

        if path.endswith("/share") and path.startswith("/api/projects/"):
            if not app_auth:
                return self._json(503, {"error": "auth unavailable"})
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            parts = path.rstrip("/").split("/")
            # /api/projects/<key>/share
            try:
                key_idx = parts.index("projects") + 1
                project_key = parts[key_idx]
            except (ValueError, IndexError):
                return self._json(400, {"error": "bad project key"})
            if not project_key or project_key == "share":
                return self._json(400, {"error": "project key required"})
            data = json.loads(self._body().decode() or "{}")
            acl = str(data.get("acl") or data.get("access_level") or "read_only")
            if not hasattr(app_auth, "issue_project_share"):
                return self._json(503, {"error": "project share unavailable"})
            r = app_auth.issue_project_share(
                project_key,
                acl=acl,
                host_token=self._request_token(),
                host_verified=_is_local_host(ip),
            )
            if not r.get("ok"):
                return self._json(400, r)
            base = ""
            with _tunnel_lock:
                base = (_tunnel.get("url") or "").rstrip("/")
            if not base:
                ips = local_ips()
                if ips:
                    base = f"http://{ips[0]}:{PORT}"
            share_url = ""
            tok = r.get("share_token") or r.get("token")
            if base and tok:
                share_url = f"{base}/?qr={tok}&project={project_key}"
            if app_audit:
                app_audit.log(
                    "project_share",
                    ip=ip,
                    detail=f"project={project_key} acl={acl}",
                    ok=True,
                )
            return self._json(200, {**r, "share_url": share_url})

        if path == "/api/auth/verify-passcode":
            if not app_auth:
                return self._json(400, {"error": "auth unavailable"})
            if self._passcode_rate_limited(ip):
                if app_audit:
                    app_audit.log("auth_blocked", ip=ip, detail="verify-passcode throttle", ok=False)
                return self._json(429, {"ok": False, "error": "Too many attempts — wait a few minutes."})
            data = json.loads(self._body().decode() or "{}")
            ok = app_auth.verify_passcode(str(data.get("passcode", "")))
            if ok:
                tok = self.headers.get("X-AirGPT-Token") or ""
                qt = app_auth.issue_qr_token(tok, host_verified=True)
                if app_audit:
                    app_audit.log("qr_unlock", ip=ip, detail="QR Connect unlocked", ok=True)
                return self._json(200, {"ok": True, "qr_token": qt})
            self._note_passcode_fail(ip)
            if app_audit:
                app_audit.log("auth_fail", ip=ip, detail="verify-passcode", ok=False)
            return self._json(200, {"ok": False, "error": "Wrong passcode"})

        if path == "/api/space/open":
            if not _is_host_request(self.headers, self.client_address[0]):
                return self._json(403, {"error": "local host only"})
            try:
                data = json.loads(self._body().decode() or "{}")
            except ValueError:
                return self._json(400, {"error": "bad json"})
            code, body = _open_in_space(data.get("path") if isinstance(data, dict) else "")
            return self._json(code, body)

        if path == "/api/restart-tunnel":
            try:
                data = json.loads(self._body().decode() or "{}")
            except ValueError:
                return self._json(400, {"error": "bad json"})
            if not isinstance(data, dict):
                return self._json(400, {"error": "bad json"})
            if data.get("confirm_public") is not True and not tunnel_opted_in():
                return self._json(409, {
                    "ok": False,
                    "error": "confirmation required",
                    "warning": TUNNEL_OPT_IN_WARNING,
                    "tunnel": "off",
                })
            enable_public_tunnel()
            return self._json(200, {
                "ok": True,
                "status": "restarting",
                "warning": TUNNEL_OPT_IN_WARNING,
            })

        if path == "/api/bundle/setup":
            if not _is_host_request(self.headers, self.client_address[0]):
                return self._json(403, {"error": "host only"})
            from bundle.api import setup_payload
            return self._json(200, setup_payload())

        if path == "/api/adopt-tunnel":
            if not _is_local_host(ip):
                return self._json(403, {"error": "local host only"})
            data = json.loads(self._body().decode() or "{}")
            url = str(data.get("url", "")).strip().rstrip("/")
            if not url.startswith("https://"):
                return self._json(400, {"error": "https tunnel URL required"})
            ok, why = _set_tunnel(url, "cloudflared")
            if ok:
                return self._json(200, {"ok": True, "url": url})
            return self._json(400, {"ok": False, "error": why or _tunnel.get("error") or "tunnel probe failed"})

        if path == "/api/agents":
            try:
                import agent_runtime
                data = json.loads(self._body().decode() or "{}")
                agent = agent_runtime.create_agent(data)
                return self._json(200, {"ok": True, "agent": agent})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/agents/") and path.endswith("/delete"):
            try:
                import agent_store

                aid = _route_int(path.split("/")[3], lo=1)
                if aid is None:
                    return self._json(400, {"error": _BAD_ID_SENTENCE})
                return self._json(200, agent_store.delete_agent(aid))
            except Exception:
                return self._json(400, {"error": _ROUTE_FAIL_SENTENCE})

        if path.startswith("/api/agents/") and path.endswith("/run"):
            try:
                import agent_runtime
                import cortex_orchestrator
                aid = _route_int(path.rstrip("/").split("/")[-2], lo=1)
                if aid is None:
                    return self._json(400, {"error": _BAD_ID_SENTENCE})
                data = json.loads(self._body().decode() or "{}")
                if not isinstance(data, dict):
                    return self._json(400, {"error": "Send the request as a JSON object with a prompt."})
                prompt = str(data.get("prompt") or data.get("text") or "").strip()
                if not prompt:
                    return self._json(400, {"error": "prompt required"})
                blocked = _ai_lockdown_block()
                if blocked:
                    return self._json(
                        403,
                        {
                            "ok": False,
                            "error": blocked["error"],
                            "by": blocked.get("by") or "host",
                        },
                    )
                session_id = int(data.get("session_id") or 0)
                settings = cortex_orchestrator.get_settings()
                thinking_mode = str(data.get("thinking_mode") or settings.get("thinking_mode") or "assist")
                backend = str(data.get("backend") or "local")
                try:
                    import cursor_bridge
                    if backend == "local":
                        backend = cursor_bridge.get_backend()
                except Exception:
                    pass
                import agent_store
                if not agent_store.get_agent(aid):
                    return self._json(404, {"error": "agent not found"})
                # The run lives on its own thread; this connection only watches it, so a
                # closed page no longer ends the work. Stop = /api/workflows/cancel.
                rid = agent_runtime.start_background_run(
                    aid,
                    prompt,
                    task=str(data.get("task") or ""),
                    session_id=session_id,
                    thinking_mode=thinking_mode,
                    max_steps=max(1, min(int(data.get("max_steps") or settings.get("max_steps") or 8), 20)),
                    token_budget=max(100, min(int(data.get("token_budget") or settings.get("token_budget") or 1200), 8000)),
                    backend=backend,
                    require_approval=bool(data.get("require_approval")),
                    file_context=bool(data.get("file_context", True)),
                    active_file=str(data.get("active_file") or ""),
                    resume=bool(data.get("resume")),
                    cursor_run_id=str(data.get("cursor_run_id") or data.get("run_id") or ""),
                    skill_override=str(data.get("skill_pack") or data.get("skill_override") or ""),
                    parent_run_id=int(data.get("parent_run_id") or 0),
                    is_subagent=bool(data.get("is_subagent")),
                )
                self._sse_begin()
                final, failed, saw_end = "", "", False
                for ev in agent_runtime.tail_run(rid):
                    if ev.get("type") == "token":
                        final += str(ev.get("text") or "")
                    elif ev.get("type") == "done":
                        final, saw_end = str(ev.get("analysis") or final), True
                    elif ev.get("type") in ("error", "stopped"):
                        failed, saw_end = str(ev.get("text") or "The agent could not finish."), True
                    if not self._sse_send(ev):
                        break
                # The line and the answer (or the failure sentence) are saved in the chat, whole, so
                # they survive a reload. The page shows these rows instead of a copy of its own.
                chat_line = str(data.get("chat_line") or "").strip()
                if chat_line and session_id and saw_end and db.get_session(session_id):
                    um = db.add_message(device_ip="127.0.0.1", device_name="You", text=chat_line, source="ai-chat", session_id=session_id)
                    am = db.add_message(device_ip="127.0.0.1", device_name="AirGPT", text=(failed or final or "The agent finished with nothing to say."), kind="text", source="ai", session_id=session_id)
                    bump_sync()
                    self._sse_send({"type": "saved", "messages": [m for m in (um, am) if m]})
                return self._sse_end()
            except (ValueError, TypeError):  # a body that is not JSON or a number that is not one
                return self._json(400, {"error": _ROUTE_FAIL_SENTENCE})
            except Exception:
                return self._json(500, {"error": _ROUTE_FAIL_SENTENCE})

        if path == "/api/agents/link":
            try:
                import agent_store
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, agent_store.link_agents(int(data.get("a_id") or 0), int(data.get("b_id") or 0), str(data.get("relation") or "a2a")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/spaces":
            try:
                from rag import store as rag_store
                from rag.agents import seed_rag_agents

                seed_rag_agents()
                data = json.loads(self._body().decode() or "{}")
                space = rag_store.create_space(
                    str(data.get("name") or "RAG"),
                    depth_default=str(data.get("depth_default") or "high"),
                    modalities=data.get("modalities") if isinstance(data.get("modalities"), list) else None,
                    profile=str(data.get("profile") or "local"),
                    config=data.get("config") if isinstance(data.get("config"), dict) else None,
                )
                return self._json(200, {"ok": True, "space": space})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/spaces/import":
            try:
                from rag import export_import as rag_pack

                ctype = self.headers.get("Content-Type", "")
                if "multipart" not in ctype:
                    return self._json(400, {"error": "multipart zip required"})
                form = _parse_multipart(self._body(), ctype)
                up = form.get("file")
                if not isinstance(up, dict) or not up.get("data"):
                    return self._json(400, {"error": "no file"})
                name = form.get("name")
                name_s = str(name).strip() if isinstance(name, str) and name.strip() else None
                out = rag_pack.import_pack(up["data"], name=name_s)
                code = 200 if out.get("ok") else 400
                return self._json(code, out)
            except ValueError as e:
                return self._json(400, {"error": str(e)[:200]})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/sources"):
            try:
                from rag import ingest as rag_ingest
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                paths = data.get("paths") if isinstance(data.get("paths"), list) else []
                if data.get("path"):
                    paths = list(paths) + [str(data.get("path"))]
                session_ids = data.get("session_ids") if isinstance(data.get("session_ids"), list) else []
                research_ids = data.get("research_ids") if isinstance(data.get("research_ids"), list) else []
                urls = data.get("urls") if isinstance(data.get("urls"), list) else []

                ops = []
                if research_ids:
                    ops.append(lambda f: rag_ingest.ingest_research(sid, [str(x) for x in research_ids], force=f))
                if session_ids:
                    ops.append(lambda f: rag_ingest.ingest_sessions(sid, [int(x) for x in session_ids], force=f))
                if urls:
                    ops.append(lambda f: rag_ingest.ingest_urls(sid, [str(x) for x in urls], force=f))
                if paths:
                    ops.append(lambda f: rag_ingest.ingest_paths(sid, paths, force=f))
                if not ops:
                    return self._json(400, {"error": "path, paths, session_ids, research_ids, or urls required"})

                # Adding sources never clears the space. Only Rebuild clears and re-reads
                # every source in one go; a force here would wipe the other documents.
                if data.get("force"):
                    return self._json(400, {"error": "Adding sources keeps your other documents. Use Rebuild to clear and re-read everything."})
                force = False
                run_async = bool(data.get("async") or data.get("background"))

                def _run_ops(force_flag: bool) -> dict:
                    out_local: dict = {"ok": True}
                    carry_local: dict = {}
                    f = force_flag
                    for op in ops:
                        out_local = op(f)
                        f = False  # only the first ingest may rebuild
                        for key in ("sessions_attached", "research_attached", "urls_attached", "skipped", "failed_urls"):
                            if out_local.get(key):
                                carry_local[key] = out_local[key]
                        if not out_local.get("ok"):
                            break
                    out_local.update(carry_local)
                    return out_local

                if run_async:
                    box: dict = {"job_id": None, "out": None}

                    def _bg() -> None:
                        try:
                            result = _run_ops(force)
                            box["out"] = result
                            if result.get("job_id"):
                                box["job_id"] = result["job_id"]
                        except Exception as exc:
                            box["out"] = {"ok": False, "error": str(exc)[:200]}

                    threading.Thread(target=_bg, daemon=True, name=f"rag-ingest-{sid}").start()
                    for _ in range(50):
                        if box["job_id"] or box["out"] is not None:
                            break
                        time.sleep(0.02)
                    return self._json(
                        202,
                        {
                            "ok": True,
                            "async": True,
                            "job_id": box.get("job_id"),
                            "space_id": sid,
                        },
                    )

                out = _run_ops(force)
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/upload"):
            try:
                from rag import ingest as rag_ingest
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                ctype = self.headers.get("Content-Type", "")
                if "multipart" not in ctype:
                    return self._json(400, {"error": "multipart required"})
                form = _parse_multipart(self._body(), ctype)
                updir = rag_store.BLOB_DIR / str(sid) / "uploads"
                updir.mkdir(parents=True, exist_ok=True)
                saved = []
                renamed = []
                # A name clashes only with a file a source in this space still uses. Bytes left
                # behind by a skipped or removed upload are not a source and are replaced.
                live = {os.path.normcase(os.path.abspath(x["path"])) for x in rag_store.list_sources(sid)}
                for key, val in form.items():
                    if isinstance(val, dict) and val.get("data") is not None:
                        fname = Path(str(val.get("filename") or key or "upload.txt")).name
                        # Two files with one name in one batch: the second overwrote the
                        # first on disk and the reply still counted both. The same goes
                        # for a name an earlier upload already used: a different file
                        # with that name is kept beside it as name_2, never over it.
                        first, n = fname, 1
                        while (updir / fname) in saved or (
                            (updir / fname).exists()
                            and os.path.normcase(os.path.abspath(updir / fname)) in live
                            and (updir / fname).read_bytes() != val["data"]
                        ):
                            n += 1
                            fname = f"{Path(first).stem}_{n}{Path(first).suffix}"
                        # Only a copy that is new is "renamed"; the same bytes again are not.
                        if fname != first and not (updir / fname).exists():
                            renamed.append({"from": first, "to": fname})
                        dest = updir / fname
                        dest.write_bytes(val["data"])
                        saved.append(dest)
                if not saved:
                    return self._json(400, {"error": "no files in upload"})
                # Adding files must never wipe the space. `force` used to default ON, so
                # any caller that did not send force=0 cleared every earlier chunk while
                # the sources list went on showing the old files. Rebuild is its own route.
                force = str(form.get("force") or "").strip().lower() in ("1", "true")
                out = rag_ingest.ingest_paths(sid, saved, force=force)
                if renamed:
                    out["renamed"] = renamed
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/web-search":
            try:
                from rag import websearch as rag_websearch

                data = json.loads(self._body().decode() or "{}")
                q = str(data.get("query") or data.get("q") or "").strip()
                if not q:
                    return self._json(400, {"error": "query required"})
                out = rag_websearch.search_web(q, max_results=min(int(data.get("max_results") or 8), 15))
                return self._json(200 if out.get("ok") else 502, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/benchmark"):
            try:
                from rag import evaluate as rag_eval

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                golden = data.get("golden") if isinstance(data.get("golden"), list) else []
                if not golden:
                    return self._json(400, {"error": "golden required: [{query, expect_path, task_type}]"})
                depths = data.get("depths") if isinstance(data.get("depths"), list) else ["basic", "high", "max"]
                out = rag_eval.benchmark_modes(
                    sid, golden, depths=tuple(str(d) for d in depths), k=int(data.get("k") or 5)
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/self-score"):
            try:
                from rag import evaluate as rag_eval

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                depths = data.get("depths") if isinstance(data.get("depths"), list) else ["basic", "high", "max"]
                out = rag_eval.self_score(
                    sid, n=int(data.get("n") or 12), k=int(data.get("k") or 5),
                    depths=tuple(str(d) for d in depths),
                    hard=bool(data.get("hard")),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/purge-chats"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                out = rag_store.purge_chat_sources(sid)
                return self._json(200, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/scrub-authority"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                out = rag_store.scrub_authority(sid, dry_run=bool(data.get("dry_run")))
                return self._json(200, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/scrub-authority":
            try:
                from rag import store as rag_store

                data = json.loads(self._body().decode() or "{}")
                sid = data.get("space_id")
                out = rag_store.scrub_authority(
                    int(sid) if sid is not None else None,
                    dry_run=bool(data.get("dry_run")),
                )
                return self._json(200, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/settings"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                space = rag_store.update_space_settings(
                    sid,
                    name=str(data.get("name")) if data.get("name") else None,
                    depth_default=str(data.get("depth_default")) if data.get("depth_default") else None,
                    profile=str(data.get("profile")) if data.get("profile") else None,
                    config=data.get("config") if isinstance(data.get("config"), dict) else None,
                )
                if not space:
                    return self._json(404, {"error": "space not found"})
                return self._json(200, {"ok": True, "space": space})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/demo-variants":
            try:
                from rag import demo_variants

                return self._json(200, demo_variants.list_variants())
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/insights-export":
            try:
                import sys
                from pathlib import Path as _P

                rag_tests = _P(__file__).resolve().parent / "tests" / "RAG"
                if str(rag_tests) not in sys.path:
                    sys.path.insert(0, str(rag_tests))
                import insights_export as _ix

                data = json.loads(self._body().decode() or "{}")
                excl = data.get("exclude") or []
                if isinstance(excl, str):
                    excl = [s.strip() for s in excl.split(",") if s.strip()]
                out = _ix.run_pipeline(
                    ask=str(data.get("ask") or "Top 5 selling SKUs by revenue"),
                    n=int(data.get("n") or 5),
                    file_type=str(data.get("file_type") or "xlsx"),
                    graph_type=str(data.get("graph_type") or "bar"),
                    exclude=excl or None,
                )
                return self._json(200, out)
            except Exception as e:
                return self._json(
                    400,
                    {
                        "ok": False,
                        "error": str(e)[:300],
                        "honesty": "Cortex-direct, not OpenVault-gated",
                    },
                )

        if path.startswith("/api/rag/spaces/") and path.endswith("/demo-variant"):
            try:
                from rag import demo_variants

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                name = str(data.get("variant") or data.get("name") or "").strip()
                if not name:
                    return self._json(200, {"ok": True, **demo_variants.resolve_for_space(sid)})
                out = demo_variants.select_variant(sid, name)
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/ontology"):
            try:
                from rag import ontology as rag_ontology

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                out = rag_ontology.ontology_for_space(sid, force=bool(data.get("force")))
                if out.get("ok"):
                    out["artifact"] = str(rag_ontology.save_ontology_artifact(sid))
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/ops/identify":
            try:
                from rag import ops_amend

                data = json.loads(self._body().decode() or "{}")
                out = ops_amend.identify_employee(
                    str(data.get("path") or ""),
                    str(data.get("ask") or data.get("query") or ""),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/ops/confirm-identity":
            try:
                from rag import ops_amend

                data = json.loads(self._body().decode() or "{}")
                # Strict: only a real JSON boolean true is consent (#18).
                consent, why = _explicit_consent(data)
                out = ops_amend.confirm_identity(str(data.get("token") or ""), consent)
                if why and isinstance(out, dict):                    out["consent_warning"] = why
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/ops/propose-amend":
            try:
                from rag import ops_amend

                data = json.loads(self._body().decode() or "{}")
                out = ops_amend.propose_amend(
                    str(data.get("token") or ""),
                    new_salary=float(data["new_salary"]) if data.get("new_salary") is not None else None,
                    increment_pct=float(data["increment_pct"]) if data.get("increment_pct") is not None else None,
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/ops/confirm-amend":
            try:
                from rag import ops_amend

                data = json.loads(self._body().decode() or "{}")
                # Strict: only a real JSON boolean true authorises the write (#18).
                consent, why = _explicit_consent(data)
                out = ops_amend.confirm_amend(str(data.get("token") or ""), consent)
                if why and isinstance(out, dict):                    out["consent_warning"] = why
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/ops/continue":
            try:
                from rag import ops_amend

                data = json.loads(self._body().decode() or "{}")
                out = ops_amend.continue_loop(
                    str(data.get("token") or ""),
                    ask=str(data.get("ask") or ""),
                    next_row=bool(data.get("next_row")),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/ops/chain":
            try:
                from rag import ops_amend

                data = json.loads(self._body().decode() or "{}")
                out = ops_amend.chain(str(data.get("token") or ""))
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/xlsx-orch/identify":
            try:
                from rag import xlsx_orch

                data = json.loads(self._body().decode() or "{}")
                sid = data.get("space_id")
                out = xlsx_orch.identify_and_pack(
                    ask=str(data.get("ask") or data.get("query") or ""),
                    space_id=int(sid) if sid not in (None, "") else None,
                    path=str(data.get("path") or ""),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/xlsx-orch/handoff":
            try:
                from rag import xlsx_orch

                data = json.loads(self._body().decode() or "{}")
                out = xlsx_orch.consume_result(
                    pack_id=str(data.get("pack_id") or ""),
                    result_path=str(data.get("result_path") or data.get("path") or ""),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/xlsx-orch/reveal":
            try:
                from rag import xlsx_orch

                data = json.loads(self._body().decode() or "{}")
                out = xlsx_orch.reveal_handoff(
                    pack_id=str(data.get("pack_id") or ""),
                    path=str(data.get("path") or ""),
                    which=str(data.get("which") or "result"),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/rag/reveal-path":
            try:
                from rag import reveal as rag_reveal

                data = json.loads(self._body().decode() or "{}")
                return self._json(200, rag_reveal.reveal_path(str(data.get("path") or "")))
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/archive"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                space = rag_store.archive_space(sid)
                return self._json(200, {"ok": True, "space": space})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/ann-backfill"):
            try:
                from rag import vectors as rag_vectors

                sid = int(path.split("/")[4])
                return self._json(200, rag_vectors.backfill_ann_index(sid))
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/summary"):
            try:
                from rag import answer as rag_answer

                sid = int(path.split("/")[4])
                raw = self._body().decode() or "{}"
                data = json.loads(raw) if raw.strip() else {}
                out = rag_answer.summarize_space(
                    sid,
                    use_llm=True if "use_llm" not in data else bool(data.get("use_llm")),
                    force=bool(data.get("force")),
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/sources/") and path.endswith("/reveal"):
            try:
                from rag import reveal as rag_reveal
                from rag import store as rag_store

                src_id = int(path.split("/")[4])
                src = rag_store.get_source(src_id)
                if not src:
                    return self._json(404, {"ok": False, "error": "source not found"})
                out = rag_reveal.reveal_source(src)
                return self._json(200 if out.get("ok") else 404, out)
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/rag/sources/") and path.endswith("/delete"):
            try:
                from rag import store as rag_store

                src_id = int(path.split("/")[4])
                out = rag_store.delete_source(src_id)
                return self._json(200 if out.get("ok") else 404, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/chats"):
            try:
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                chat = rag_store.create_chat(sid, str(data.get("title") or "New chat"))
                return self._json(200, {"ok": True, "chat": chat})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/rag/spaces/") and path.endswith("/build-stream"):
            return self._handle_rag_build_stream(int(path.split("/")[4]))

        if path.startswith("/api/rag/spaces/") and path.endswith("/build"):
            try:
                from rag import ingest as rag_ingest
                from rag import store as rag_store

                sid = int(path.split("/")[4])
                data = json.loads(self._body().decode() or "{}")
                srcs = rag_store.list_sources(sid)
                paths = _rag_rebuild_paths(srcs)
                if data.get("paths"):
                    # A client may narrow the rebuild to a subset of this space's own
                    # sources — it may not point the ingest at arbitrary host files.
                    paths, why = _rag_check_build_paths(sid, srcs, data.get("paths"))
                    if why:
                        return self._json(400, {"ok": False, "error": why})
                if not paths:
                    return self._json(400, {"error": "no sources to build"})
                out = rag_ingest.ingest_paths(sid, paths, force=True)
                if out.get("ok"):
                    try:
                        rag_store.update_space_settings(sid, config={"corpus_summary": ""})
                    except Exception:
                        pass
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/search":
            try:
                from rag import retrieve as rag_retrieve

                data = json.loads(self._body().decode() or "{}")
                sid = int(data.get("space_id") or 0)
                q = str(data.get("query") or data.get("q") or "").strip()
                if not sid or not q:
                    return self._json(400, {"error": "space_id and query required"})
                out = rag_retrieve.search(
                    sid,
                    q,
                    depth=str(data.get("depth") or "high"),
                    top_k=int(data.get("top_k") or 8),
                    debug=bool(data.get("debug")),
                    source_ids=[int(x) for x in data.get("source_ids") or [] if str(x).strip()]
                    or None,
                )
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/answers" and "text/event-stream" in (self.headers.get("Accept", "") or ""):
            return self._handle_rag_answer_stream()

        if path == "/api/rag/answers":
            try:
                from rag import answer as rag_answer

                data = json.loads(self._body().decode() or "{}")
                sid = int(data.get("space_id") or 0)
                q = str(data.get("query") or data.get("q") or "").strip()
                if not sid or not q:
                    return self._json(400, {"error": "space_id and query required"})
                depth = str(data.get("depth") or "").strip()
                if not depth:
                    try:
                        from rag import demo_variants

                        depth = str(demo_variants.resolve_for_space(sid).get("depth") or "high")
                    except Exception:
                        depth = "high"
                out = rag_answer.answer(
                    sid,
                    q,
                    depth=depth,
                    chat_id=int(data.get("chat_id") or 0),
                    use_llm=True if "use_llm" not in data else bool(data.get("use_llm")),
                    use_web=bool(data["use_web"]) if "use_web" in data else None,
                    source_ids=[int(x) for x in data.get("source_ids") or [] if str(x).strip()]
                    or None,
                )
                if isinstance(out, dict):
                    try:
                        from rag import demo_variants

                        out.setdefault("honesty", demo_variants.HONESTY)
                        out.setdefault("variant", demo_variants.resolve_for_space(sid).get("name"))
                    except Exception:
                        pass
                return self._json(200 if out.get("ok") else 400, out)
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/rag/intent":
            try:
                from rag.intents import classify_intent

                data = json.loads(self._body().decode() or "{}")
                return self._json(200, {"ok": True, **classify_intent(str(data.get("text") or ""))})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/backend":
            try:
                import agent_store
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, agent_store.set_memory_backend(str(data.get("backend") or "local_vault")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/drawer":
            try:
                import vault as vault_mod
                data = json.loads(self._body().decode() or "{}")
                project = str(data.get("project") or data.get("category") or "general")
                room = str(data.get("room") or "general")
                title = str(data.get("title") or "note")
                body = str(data.get("body") or "")
                rel = vault_mod.write_drawer(
                    project=project,
                    title=title,
                    body=body,
                    room=room,
                    source=str(data.get("source") or "api"),
                )
                try:
                    import agent_store
                    agent_store.set_memory_backend("project_wing")
                except Exception:
                    pass
                return self._json(200, {"ok": True, "path": rel, "backend": "project_wing"})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/goals":
            try:
                import vault as vault_mod
                data = json.loads(self._body().decode() or "{}")
                project = str(data.get("project") or "general")
                goals = vault_mod.set_goals(
                    project,
                    current_state=data.get("current_state"),
                    next_goals=data.get("next_goals"),
                    long_term=data.get("long_term"),
                    instructions=data.get("instructions"),
                    memory=data.get("memory"),
                    scheduled=data.get("scheduled") if isinstance(data.get("scheduled"), list) else None,
                    context_files=data.get("context_files") if isinstance(data.get("context_files"), list) else None,
                )
                return self._json(200, {"ok": True, "goals": goals})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/add":
            try:
                import memory_index
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    memory_index.add_memory(
                        kind=str(data.get("kind") or "memory"),
                        title=str(data.get("title") or ""),
                        body=str(data.get("body") or ""),
                        project=str(data.get("project") or ""),
                        session_id=int(data.get("session_id") or 0),
                        folder=str(data.get("folder") or ""),
                        tags=data.get("tags") if isinstance(data.get("tags"), list) else None,
                        source=str(data.get("source") or "user"),
                        pinned=bool(data.get("pinned")),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/ingest":
            try:
                import memory_index
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    memory_index.ingest_text(
                        str(data.get("text") or data.get("body") or ""),
                        title=str(data.get("title") or ""),
                        project=str(data.get("project") or ""),
                        session_id=int(data.get("session_id") or 0),
                        folder=str(data.get("folder") or "inbox"),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/folder":
            try:
                import memory_index
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    memory_index.attach_folder(
                        session_id=int(data.get("session_id") or 0),
                        name=str(data.get("name") or ""),
                        project=str(data.get("project") or ""),
                        path=str(data.get("path") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/marketplace/override":
            try:
                import marketplace
                data = json.loads(self._body().decode() or "{}")
                if data.get("clear") or (not data.get("ram_gb") and not data.get("vram_gb") and data.get("note") == "clear"):
                    return self._json(200, marketplace.clear_hardware_override())
                return self._json(200, marketplace.set_hardware_override(data))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/marketplace/install":
            try:
                import marketplace
                data = json.loads(self._body().decode() or "{}")
                item_id = str(data.get("item_id") or data.get("id") or "")
                force = bool(data.get("force") or data.get("confirm"))
                if item_id == "glm-5.2-colibri" and data.get("confirm"):
                    return self._json(200, marketplace.confirm_colibri_install(force=True))
                return self._json(200, marketplace.queue_install(
                    item_id, force=force, confirm=bool(data.get("confirm")),
                ))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/marketplace/serve":
            try:
                import marketplace
                data = json.loads(self._body().decode() or "{}")
                item_id = str(data.get("item_id") or data.get("id") or "")
                port = data.get("port")
                return self._json(200, marketplace.bind_serve(item_id, port=int(port) if port else None))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/marketplace/trial":
            try:
                import model_trial
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    model_trial.run_trial(
                        str(data.get("item_id") or data.get("id") or ""),
                        pull=bool(data.get("pull")),
                        keep=bool(data.get("keep")),
                        verify_cloud=data.get("verify_cloud", True) is not False,
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/optimizers/install":
            try:
                import serve_profile
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    serve_profile.install_optimizer(
                        str(data.get("id") or ""),
                        dry_run=data.get("dry_run", True) is not False,
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/apps/start":
            try:
                import apps_hub
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, apps_hub.start(str(data.get("id") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/apps/register":
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import apps_hub

                data = json.loads(self._body().decode() or "{}")
                return self._json(200, apps_hub.register_app(data if isinstance(data, dict) else {}))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/apps/") and path.endswith("/start") and path.count("/") == 4:
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                import apps_hub

                app_id = path.split("/")[3]
                return self._json(200, apps_hub.start(app_id))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/apps/") and path.endswith("/state") and path.count("/") == 4:
            try:
                import apps_hub

                app_id = path.split("/")[3]
                # read_only peers cannot write shared card state
                if app_auth and hasattr(app_auth, "token_session_acl") and not _is_local_host(ip):
                    scoped = app_auth.token_session_acl(self._request_token()) or {}
                    level = str(scoped.get("access_level") or "")
                    if scoped.get("acl") == "view" or level in ("read_only", "limited"):
                        return self._json(403, {"ok": False, "error": "view only"})
                data = json.loads(self._body().decode() or "{}")
                state = data.get("state") if isinstance(data, dict) else {}
                if not isinstance(state, dict):
                    state = {"value": state}
                return self._json(200, apps_hub.set_app_state(app_id, state))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path.startswith("/api/apps/") and path.endswith("/mount") and path.count("/") == 4:
            # Start app + insert app_card message into session
            try:
                import apps_hub
                import json as _json

                app_id = path.split("/")[3]
                data = json.loads(self._body().decode() or "{}")
                session_id = int(data.get("session_id") or 0)
                started = apps_hub.start(app_id)
                health = "live" if started.get("ok") else "error"
                if started.get("status") == "already_running":
                    health = "live"
                app = started.get("app") or {}
                port = int(app.get("port") or data.get("port") or 0)
                name = str(data.get("name") or app.get("name") or app_id)
                card = {
                    "app_id": app_id,
                    "name": name,
                    "port": port,
                    "health": health if started.get("ok") or health == "live" else "error",
                    "slug": app_id,
                    "error": started.get("error") or "",
                }
                msg = None
                if session_id:
                    msg = db.add_message(
                        device_ip="127.0.0.1",
                        device_name="AirGPT",
                        text=_json.dumps(card),
                        kind="app_card",
                        source="ai",
                        session_id=session_id,
                    )
                    bump_sync()
                return self._json(200, {"ok": True, "card": card, "start": started, "message": msg})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/apps/stop":
            try:
                import apps_hub
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, apps_hub.stop(str(data.get("id") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/apps/open":
            try:
                import apps_hub
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, apps_hub.open_target(str(data.get("id") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/video/generate":
            try:
                import ltx2_video
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    ltx2_video.submit(
                        str(data.get("prompt") or ""),
                        duration=float(data.get("duration") or 6),
                        width=int(data.get("width") or 1280),
                        height=int(data.get("height") or 720),
                        seed=int(data.get("seed") or 42),
                        mode=data.get("mode"),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/hosting/role":
            try:
                import hosting
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, hosting.set_host_role(str(data.get("role") or "personal")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/hosting/engine/add":
            try:
                import netie_engine
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, netie_engine.add_engine(str(data.get("id") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/hosting/engine/remove":
            try:
                import netie_engine
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, netie_engine.remove_engine(str(data.get("id") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/hosting/engine/config":
            try:
                import netie_engine
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, netie_engine.set_config(data))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/usage":
            try:
                import hosting
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    hosting.log_usage(
                        model=str(data.get("model") or ""),
                        tokens=int(data.get("tokens") or 0),
                        cost=float(data.get("cost") or 0),
                        kind=str(data.get("type") or "included"),
                        detail=str(data.get("detail") or ""),
                        user=str(data.get("user") or ""),
                        ip=ip,
                        session_id=int(data.get("session_id") or 0),
                        tier=str(data.get("tier") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/research/idea-to-paper":
            try:
                import idea_to_paper

                data = json.loads(self._body().decode() or "{}")
                rid = str(data.get("run_id") or "").strip()
                if rid and data.get("repackage"):
                    return self._json(200, idea_to_paper.start_run(repackage_id=rid, sync=True))
                if rid and data.get("resume"):
                    return self._json(200, idea_to_paper.start_run(resume_id=rid, sync=bool(data.get("sync"))))
                if rid and (data.get("continue") or data.get("continue_run")):
                    return self._json(200, idea_to_paper.start_run(continue_id=rid, sync=bool(data.get("sync"))))
                return self._json(
                    200,
                    idea_to_paper.start_run(
                        str(data.get("idea") or ""),
                        str(data.get("non_goals") or ""),
                        domain_hint=str(data.get("domain") or "software"),
                        sync=bool(data.get("sync")),
                    ),
                )
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)[:200]})

        if path == "/api/research/draft":
            try:
                import research as research_lib

                data = json.loads(self._body().decode() or "{}")
                title = str(data.get("title") or "Research draft")
                body = str(data.get("body") or "")
                md = research_lib.arxiv_skeleton(title, body, abstract=str(data.get("abstract") or ""))
                if data.get("markdown"):
                    md = research_lib.clean_prose(str(data.get("markdown")))
                return self._json(
                    200,
                    research_lib.save_draft(title, md, category=str(data.get("category") or "general")),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/research/upload":
            try:
                import research as research_lib

                ctype = self.headers.get("Content-Type", "")
                if "multipart" not in ctype:
                    return self._json(400, {"error": "multipart required"})
                form = _parse_multipart(self._body(), ctype)
                up = form.get("file")
                if not isinstance(up, dict) or not up.get("data"):
                    return self._json(400, {"error": "no file"})
                cat = str(form.get("category") or "papers")
                return self._json(
                    200,
                    research_lib.ingest_upload(str(up.get("filename") or "paper"), up["data"], category=cat),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/research/certify":
            try:
                import research as research_lib

                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    research_lib.certify_source(
                        str(data.get("path") or data.get("name") or ""),
                        note=str(data.get("note") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/memory/forget":
            try:
                import memory_index as mi

                data = json.loads(self._body().decode() or "{}")
                if data.get("thin"):
                    return self._json(200, mi.thin_memories(older_than_days=float(data.get("days") or 14)))
                return self._json(200, mi.forget_memories(older_than_days=float(data.get("days") or 90)))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/waitlist":
            data = json.loads(self._body().decode() or "{}")
            return self._json(200, _add_waitlist(
                str(data.get("email", "")), str(data.get("reason", "")),
                str(data.get("tier", "pro")),
            ))

        if path == "/api/workspace/open":
            try:
                import workspace_api
                data = json.loads(self._body().decode() or "{}")
                p = str(data.get("path") or data.get("root") or "").strip()
                if not p:
                    return self._json(400, {"error": "path required"})
                return self._json(200, workspace_api.open_workspace(p, name=str(data.get("name") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openide/scaffold":
            try:
                from OpenIDE import scaffold as oide_scaffold
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    oide_scaffold.scaffold(
                        prompt=str(data.get("prompt") or ""),
                        name=str(data.get("name") or ""),
                        template=str(data.get("template") or "auto"),
                        parent=str(data.get("parent") or "apps"),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openvault/connect":
            try:
                import openvault_bridge
                data = json.loads(self._body().decode() or "{}")
                openvault_bridge.ensure_local_config()
                return self._json(
                    200,
                    openvault_bridge.handshake(
                        name=str(data.get("name") or "AirGPT OpenIDE"),
                        auto_approve=bool(data.get("auto_approve", True)),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openvault/gate":
            try:
                import openvault_bridge
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    openvault_bridge.gate_check(
                        action=str(data.get("action") or "run"),
                        project_path=str(data.get("project_path") or ""),
                        destination=str(data.get("destination") or ""),
                        required_providers=list(data.get("required_providers") or []),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openvault/sync":
            try:
                import openvault_bridge
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    openvault_bridge.sync_project(
                        str(data.get("project") or data.get("name") or ""),
                        str(data.get("source") or data.get("path") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openvault/detect":
            try:
                import openvault_bridge
                # GET query or POST body
                project = ""
                pth = ""
                if self.command == "GET":
                    project = str(q.get("project", [""])[0] or "")
                    pth = str(q.get("path", [""])[0] or "")
                else:
                    data = json.loads(self._body().decode() or "{}")
                    project = str(data.get("project") or data.get("name") or "")
                    pth = str(data.get("path") or "")
                return self._json(200, openvault_bridge.detect_project(project, pth))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openvault/build":
            try:
                import openvault_bridge
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    openvault_bridge.build_project(
                        str(data.get("project") or data.get("name") or ""),
                        str(data.get("path") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openvault/ship":
            try:
                import openvault_bridge
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    openvault_bridge.ship_project(
                        str(data.get("project") or data.get("name") or ""),
                        str(data.get("path") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/git/checkout":
            try:
                import workspace_api
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, workspace_api.checkout_branch(str(data.get("branch") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/fs/write":
            try:
                import workspace_api
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    workspace_api.write_file(
                        str(data.get("path") or ""),
                        str(data.get("content") or ""),
                        apply=bool(data.get("apply", True)),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/fs/patch":
            try:
                import workspace_api
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    workspace_api.patch_file(
                        str(data.get("path") or ""),
                        str(data.get("old") or ""),
                        str(data.get("new") or ""),
                        apply=bool(data.get("apply", True)),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/fs/checkpoint":
            try:
                import workspace_api
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, workspace_api.checkpoint_create(str(data.get("label") or "")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/cortex/settings":
            try:
                import cortex_orchestrator
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    cortex_orchestrator.set_settings(
                        thinking_mode=data.get("thinking_mode"),
                        token_budget=data.get("token_budget"),
                        max_steps=data.get("max_steps"),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/cortex/queue":
            try:
                import cortex_orchestrator
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    cortex_orchestrator.queue_run(
                        int(data.get("agent_id") or 0),
                        str(data.get("prompt") or ""),
                        session_id=int(data.get("session_id") or 0),
                        parent_run_id=int(data.get("parent_run_id") or 0),
                        is_subagent=bool(data.get("is_subagent")),
                        skill_pack=str(data.get("skill_pack") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/cortex/ensure":
            try:
                import cortex_client
                data = json.loads(self._body().decode() or "{}")
                force = bool(data.get("force", True))
                wait_sec = float(data.get("wait_sec") or 20)
                wait_sec = max(1.0, min(wait_sec, 60.0))
                result = cortex_client.ensure_engine(force=force, wait_sec=wait_sec)
                # Refresh CRM cache so Hosting UI sees live immediately
                snap = cortex_client.refresh_snapshot()
                return self._json(
                    200 if result.get("ok") else 503,
                    {**result, "snapshot": snap},
                )
            except ImportError:
                return self._json(503, {"ok": False, "error": "cortex_client unavailable"})
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/engine/just-works":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                # apply is opt-in: the button plans first, the user confirms.
                out = cortex_client.engine_just_works(
                    {
                        "apply": bool(body.get("apply")),
                        "research": bool(body.get("research")),
                        "prefer": str(body.get("prefer") or ""),
                    }
                )
                return self._json(200 if out.get("ok") else 503, out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/engine/bakeoff":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.engine_bakeoff(body)
                return self._json(200 if out.get("ok") else 503, out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/desktop/plan":
            try:
                import desktop_playbook
                body = json.loads(self._body().decode() or "{}")
                out = desktop_playbook.plan_task(
                    str(body.get("goal") or ""),
                    tokens_left=body.get("tokens_left"),
                    prefer=str(body.get("prefer") or "") or None,
                    act=bool(body.get("act")),
                )
                return self._json(200, out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/desktop/act":
            # Unified input gate: click|type|scroll|drag|hotkey — always needs confirmed.
            try:
                import desktop_control
                body = json.loads(self._body().decode() or "{}")
                confirmed = bool(body.get("confirmed"))
                kind = str(body.get("kind") or body.get("action") or "").lower()
                if kind == "click":
                    out = desktop_control.click(
                        int(body.get("x") or 0), int(body.get("y") or 0),
                        button=str(body.get("button") or "left"), confirmed=confirmed,
                    )
                elif kind == "type":
                    out = desktop_control.type_text(str(body.get("text") or ""), confirmed=confirmed)
                elif kind == "scroll":
                    out = desktop_control.scroll(int(body.get("dy") or -3), confirmed=confirmed)
                elif kind == "drag":
                    out = desktop_control.drag(
                        int(body.get("x1") or 0), int(body.get("y1") or 0),
                        int(body.get("x2") or 0), int(body.get("y2") or 0),
                        confirmed=confirmed,
                    )
                elif kind == "hotkey":
                    keys = body.get("keys") or []
                    if isinstance(keys, str):
                        keys = keys.split("+")
                    out = desktop_control.hotkey(*[str(k) for k in keys], confirmed=confirmed)
                else:
                    out = {"ok": False, "error": "unknown kind (click|type|scroll|drag|hotkey)"}
                return self._json(200 if out.get("ok") or out.get("error") == "confirm_required" else 400, out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/cortex/routines/draft":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.routines_draft(str(body.get("goal") or ""))
                return self._json(int(out.get("_http") or (200 if out.get("ok") else 400)), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/cortex/routines":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.routines_create(
                    str(body.get("goal") or body.get("prompt") or ""),
                    agent_id=int(body.get("agent_id") or 0),
                )
                return self._json(int(out.get("_http") or (200 if out.get("ok") else 400)), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/routines/") and path.endswith("/pause"):
            try:
                import cortex_client
                rid = path.split("/")[-2]
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.routines_pause(rid, str(body.get("reason") or "user"))
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/routines/") and path.endswith("/resume"):
            try:
                import cortex_client
                rid = path.split("/")[-2]
                out = cortex_client.routines_resume(rid)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/routines/") and path.endswith("/run"):
            try:
                import cortex_client
                rid = path.split("/")[-2]
                out = cortex_client.routines_run(rid)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/cortex/apps/import-folder":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.cortex_apps_import_folder(
                    str(body.get("path") or ""),
                    name=(str(body["name"]) if body.get("name") else None),
                )
                return self._json(int(out.get("_http") or (200 if out.get("ok") else 400)), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/apps/") and path.endswith("/approve"):
            try:
                import cortex_client
                app_id = path.split("/")[-2]
                out = cortex_client.cortex_apps_approve(app_id)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/apps/") and path.endswith("/reject"):
            try:
                import cortex_client
                app_id = path.split("/")[-2]
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.cortex_apps_reject(app_id, str(body.get("reason") or "rejected"))
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/apps/") and path.endswith("/dockerize"):
            try:
                import cortex_client
                app_id = path.split("/")[-2]
                out = cortex_client.cortex_apps_dockerize(app_id)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/apps/") and path.endswith("/start"):
            try:
                import cortex_client
                app_id = path.split("/")[-2]
                out = cortex_client.cortex_apps_start(app_id)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/apps/") and path.endswith("/stop"):
            try:
                import cortex_client
                app_id = path.split("/")[-2]
                out = cortex_client.cortex_apps_stop(app_id)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/cortex/goals":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.goals_create(
                    str(body.get("statement") or ""),
                    org_id=str(body.get("org_id") or ""),
                    measurable_criteria=body.get("measurable_criteria") or None,
                    soft_preferences=body.get("soft_preferences") or None,
                )
                return self._json(int(out.get("_http") or (200 if out.get("ok") else 400)), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/engine/seek":
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                out = cortex_client.engine_seek(
                    str(body["goal_id"]) if body.get("goal_id") else None,
                    trigger=str(body.get("trigger") or "manual"),
                    limit=int(body.get("limit") or 8),
                )
                http = int(out.get("_http") or (200 if out.get("ok") else 404))
                return self._json(http, out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path.startswith("/api/cortex/goals/") and path.endswith("/outcome"):
            try:
                import cortex_client
                body = json.loads(self._body().decode() or "{}")
                gid = path.split("/")[-2]
                out = cortex_client.goals_outcome(
                    gid,
                    str(body.get("proposal_id") or ""),
                    str(body.get("outcome") or ""),
                )
                return self._json(int(out.get("_http") or (200 if out.get("ok") else 400)), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})

        if path == "/api/workflows/run":
            try:
                import workflow_engine
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    workflow_engine.start(
                        str(data.get("workflow_id") or ""),
                        goal=str(data.get("goal") or ""),
                        breadth=int(data.get("breadth") or 3),
                    ),
                )
            except Exception:
                return self._json(400, {"error": _ROUTE_FAIL_SENTENCE})

        if path == "/api/workflows/cancel":
            try:
                import workflow_engine
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, workflow_engine.cancel(str(data.get("task_id") or "")))
            except Exception:
                return self._json(400, {"error": _ROUTE_FAIL_SENTENCE})

        if path == "/api/workflows/clear":
            try:
                import workflow_engine
                return self._json(200, workflow_engine.clear_finished())
            except Exception:
                return self._json(500, {"error": _ROUTE_FAIL_SENTENCE})

        if path == "/api/workflows/recognize":
            try:
                import workflow_engine
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    workflow_engine.recognize(str(data.get("prompt") or data.get("text") or "")),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/invoke/skills":
            try:
                import invoke_registry
                data = json.loads(self._body().decode() or "{}")
                if str(data.get("action") or "").lower() == "delete":
                    return self._json(
                        200, invoke_registry.delete_skill(str(data.get("id") or data.get("skill_id") or ""))
                    )
                if str(data.get("action") or "").lower() in ("enable", "set_scope", "scope"):
                    return self._json(
                        200,
                        invoke_registry.set_skill_enabled(
                            str(data.get("id") or data.get("skill_id") or ""),
                            scope=str(data.get("scope") or "global"),
                        ),
                    )
                return self._json(
                    200,
                    invoke_registry.save_skill(
                        str(data.get("id") or data.get("skill_id") or ""),
                        str(data.get("body") or data.get("text") or ""),
                        title=str(data.get("title") or data.get("name") or ""),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/invoke/rules":
            try:
                import invoke_registry
                data = json.loads(self._body().decode() or "{}")
                return self._json(
                    200,
                    invoke_registry.save_rules(
                        str(data.get("text") or data.get("body") or ""),
                        prefer=str(data.get("prefer") or "airgpt"),
                    ),
                )
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openide/backend":
            try:
                import cursor_bridge
                data = json.loads(self._body().decode() or "{}")
                return self._json(200, cursor_bridge.set_backend(str(data.get("backend") or "local")))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/openforge/design":
            try:
                import openforge_chip
                data = json.loads(self._body().decode() or "{}")
                spec = str(data.get("spec") or data.get("text") or "").strip()
                if not spec:
                    return self._json(400, {"error": "spec required"})
                return self._json(200, openforge_chip.design(spec))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/terminal/exec":
            try:
                import terminal_pty
                import workspace_api
                data = json.loads(self._body().decode() or "{}")
                cmd = str(data.get("cmd") or "").strip()
                sid = str(data.get("session_id") or "")
                ws = workspace_api.get_workspace()
                cwd = ws.get("root") or ""
                if sid:
                    return self._json(200, terminal_pty.exec_in_session(sid, cmd))
                return self._json(200, terminal_pty.run_command(cmd, cwd=cwd))
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/marketplace/auto-serve":
            try:
                import marketplace
                data = json.loads(self._body().decode() or "{}")
                item_id = str(data.get("item_id") or "mod-llama-cpp")
                job = marketplace.queue_install(item_id, confirm=True)
                bind = marketplace.bind_serve(item_id)
                return self._json(200, {"ok": True, "install": job, "serve": bind})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})

        if path == "/api/import":
            # Restores overwrite files under the app root (source, env.local,
            # HTML) — an unauthenticated/guest write here is remote code
            # execution on next restart. Host machine only.
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            ctype = self.headers.get("Content-Type", "")
            if "multipart" not in ctype:
                return self._json(400, {"error": "multipart zip required"})
            form = _parse_multipart(self._body(), ctype)
            up = form.get("file")
            if not isinstance(up, dict) or not up.get("data"):
                return self._json(400, {"error": "no file"})
            if str(form.get("confirm") or "") != "1":
                return self._json(400, {"error": "Restoring replaces the data on this PC. Confirm first."})
            code, out = _restore_package(up["data"])
            if code == 200:
                bump_sync()
            return self._json(code, out)

        return self._json(404, {"error": "not found"})

    def do_PATCH(self):
        path = urlparse(self.path).path
        ip = self._client_ip()
        # Same gate as GET/POST/DELETE: S1, auth, host-only (including writes), handshake.
        if not self._gate(path):
            return
        if path == "/api/crew" or path.startswith("/api/crew/"):
            return self._crew(path)
        raw = self._body() or b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return self._json(400, {"error": "bad json"})
        if path.startswith("/api/sessions/"):
            try:
                sid = int(path.rstrip("/").split("/")[-1])
            except ValueError:
                return self._json(400, {"error": "bad id"})
            kw = {}
            if "title" in body:
                kw["title"] = str(body["title"])[:120]
            if "pinned" in body:
                kw["pinned"] = bool(body["pinned"])
            if "archived" in body:
                kw["archived"] = bool(body["archived"])
            if "category" in body:
                kw["category"] = str(body["category"])[:20]
            if "summary" in body:
                kw["summary"] = str(body["summary"])[:500]
            if "project_id" in body:
                try:
                    pid = int(body["project_id"])
                except (TypeError, ValueError):
                    return self._json(400, {"error": "bad project_id"})
                # 0 clears the assignment. Any other id must name a real row -
                # an unknown one would park the chat in a project no listing
                # can show, and the client would never see it again.
                if pid and not db.get_project(pid):
                    return self._json(404, {"error": "project not found"})
                kw["project_id"] = pid
            if kw:
                db.update_session_meta(sid, **kw)
            return self._json(200, {"ok": True})
        if path.startswith("/api/agents/"):
            try:
                import agent_store
                aid = int(path.rstrip("/").split("/")[-1])
            except Exception:
                return self._json(400, {"error": "bad id"})
            if isinstance(body.get("config"), dict) and "pinned" not in body:
                agent = agent_store.set_agent_config(aid, body["config"])
                if not agent:
                    return self._json(404, {"error": "agent not found"})
                return self._json(200, {"ok": True, "agent": agent})
            if "pinned" not in body:
                return self._json(400, {"error": "pinned required"})
            agent = agent_store.set_agent_pinned(aid, bool(body.get("pinned")))
            if not agent:
                return self._json(404, {"error": "agent not found or not pin-able"})
            return self._json(200, {"ok": True, "agent": agent})
        if path == "/api/access/approve":
            try:
                import access_policy
            except ImportError:
                return self._json(503, {"error": "access policy unavailable"})
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            return self._json(200, access_policy.approve(body.get("ip", ""), body.get("name", ""), capability=str(body.get("capability", "llm_edit") or "llm_edit")))
        if path == "/api/access/deny":
            try:
                import access_policy
            except ImportError:
                return self._json(503, {"error": "access policy unavailable"})
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            return self._json(200, access_policy.deny(body.get("ip", "")))
        if path.startswith("/api/cortex/routines/"):
            # reserved for future patch; keep namespace owned
            return self._json(405, {"error": "use pause/resume/run POST actions"})
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        ip = self._client_ip()
        if not self._gate(path):
            return
        if path == "/api/crew" or path.startswith("/api/crew/"):
            return self._crew(path)
        if path == "/api/messages":
            # Bulk clear wipes every message for everyone — host action only.
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only — bulk clear is a host action"})
            n = db.clear_all_messages()
            return self._json(200, {"ok": True, "deleted": n})
        if path.startswith("/api/sessions/"):
            # Deleting a session removes another peer's chat — host action only.
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                sid = int(path.split("/")[-1])
            except ValueError:
                return self._json(400, {"error": "bad id"})
            db.delete_session(sid)
            return self._json(200, {"ok": True})
        if path.startswith("/api/messages/"):
            try:
                mid = int(path.split("/")[-1])
            except ValueError:
                return self._json(400, {"error": "bad id"})
            db.delete_message(mid)
            return self._json(200, {"ok": True})
        if path.startswith("/api/rag/spaces/"):
            # Deleting a whole space removes its files, vectors and chats: host only.
            if not _is_local_host(ip):
                return self._json(403, {"error": "host only"})
            try:
                from rag import store as rag_store

                parts = path.rstrip("/").split("/")
                if len(parts) != 5:
                    return self._json(404, {"error": "not found"})
                out = rag_store.delete_space(int(parts[4]))
                return self._json(200 if out.get("ok") else 404, out)
            except ValueError:
                return self._json(400, {"error": "bad id"})
            except Exception as e:
                return self._json(400, {"error": str(e)[:200]})
        if path.startswith("/api/cortex/routines/"):
            try:
                import cortex_client
                rid = path.rstrip("/").split("/")[-1]
                out = cortex_client.routines_delete(rid)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})
        if path.startswith("/api/cortex/apps/"):
            try:
                import cortex_client
                app_id = path.rstrip("/").split("/")[-1]
                out = cortex_client.cortex_apps_delete(app_id)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})
        if path.startswith("/api/cortex/goals/"):
            try:
                import cortex_client
                gid = path.rstrip("/").split("/")[-1]
                out = cortex_client.goals_delete(gid)
                return self._json(int(out.get("_http") or 200), out)
            except Exception as e:
                return self._json(503, {"ok": False, "error": str(e)[:200]})
        return self._json(404, {"error": "not found"})


def _wrap_dispatch(name: str) -> None:
    """One place for the cross-site guard and for turning a crash into an answer."""
    orig = getattr(Handler, name)

    @functools.wraps(orig)
    def run(self):
        if not self._origin_gate():
            return
        try:
            return orig(self)
        except Handler._BENIGN_DISCONNECTS:
            raise
        except Exception as e:
            code, msg = 500, "Something went wrong on the server."
            body = self._last_body
            if isinstance(e, _HttpError):
                code, msg = e.code, e.message
            elif body is not None and (
                (isinstance(e, json.JSONDecodeError) and e.doc.strip() == body.decode("utf-8", "replace").strip())
                or (isinstance(e, UnicodeDecodeError) and e.object == body)
            ):
                code, msg = 400, "The request body is not valid JSON."
            else:
                import traceback
                print(f"[http] {self.command} {self.path} failed: {e!r}\n{traceback.format_exc()}")
            if self._hdr_sent:
                self.close_connection = True
                return
            self._json(code, {"ok": False, "error": msg})

    setattr(Handler, name, run)


for _m in ("do_OPTIONS", "do_HEAD", "do_GET", "do_POST", "do_PATCH", "do_DELETE"):
    _wrap_dispatch(_m)


def _save_network_state(ips: list[str]) -> None:
    try:
        NET_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        lan = f"http://{ips[0]}:{PORT}" if ips else ""
        NET_STATE_FILE.write_text(
            json.dumps({"ip": ips[0] if ips else "", "ips": ips, "lan_url": lan, "ts": int(time.time())}),
            encoding="utf-8",
        )
    except OSError:
        pass


def network_watcher() -> None:
    """Re-sync UI and tunnel when WiFi IP changes (hotspot, home router, etc.)."""
    global _network_epoch
    last = ""
    last_profile = ""
    while True:
        time.sleep(20)
        refresh_firewall_status()
        profile = network_profile()
        if profile != last_profile and last_profile:
            print(f"[network] profile changed {last_profile} -> {profile}")
            bump_sync()
        last_profile = profile
        ips = local_ips()
        key = ",".join(ips)
        if key and key != last:
            if last:
                print(f"[network] IP changed {last} -> {key}")
                _network_epoch += 1
                _save_network_state(ips)
                bump_sync()
                if tunnel_opted_in():
                    restart_tunnel()
                else:
                    print("[network] tunnel stays off")
            else:
                _save_network_state(ips)
            if wifi_access and not bind_is_loopback(HOST):
                wifi_access.stop_mdns()
                wifi_access.start_mdns(PORT)
            last = key


def _startup_verify() -> None:
    """Auto health-check after server boots."""
    time.sleep(2.5)
    try:
        import urllib.request
        base = f"http://127.0.0.1:{PORT}"
        checks = ["/api/probe", "/api/info", "/api/history", "/api/ai/config", "/api/audit"]
        ok = 0
        for path in checks:
            try:
                r = urllib.request.urlopen(base + path, timeout=5)
                if r.status == 200:
                    ok += 1
            except Exception:
                pass
        print(f"[verify] {ok}/{len(checks)} API checks passed")
        if ok < len(checks):
            print("[verify] Some endpoints failed — check logs")
    except Exception as e:
        print(f"[verify] skipped: {e}")


def _port_holder(port: int) -> str:
    """PID currently LISTENING on `port`, for an actionable error message."""
    try:
        if os.name != "nt":
            return ""
        r = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() == "LISTENING" and parts[1].endswith(f":{port}"):
                return parts[4]
    except Exception:
        pass
    return ""


def _wait_for_port(host: str, port: int, *, seconds: float = 20.0) -> bool:
    """Wait until `port` can actually be bound the way the real server binds it.

    Two things used to make a restart leave the engine dead. The probe was a plain
    socket while the server is a ThreadingHTTPServer with allow_reuse_address=1, so
    a socket sitting in TIME_WAIT failed the probe even though the server itself
    would have bound it fine - the check was stricter than the thing it guarded.
    And it gave up on the first failure, when a restart is inherently a race with
    the previous process letting go of the port.
    """
    deadline = time.time() + max(0.0, seconds)
    delay = 0.25
    while True:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Match the server's own option, or the probe rejects ports it could use.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            print(f"[start] port {port} still busy - retrying...", flush=True)
            time.sleep(delay)
            delay = min(delay * 1.6, 2.0)
        finally:
            try:
                probe.close()
            except Exception:
                pass


def main():
    global _firewall_status, AI_AUTO, HOST
    HOST = resolve_bind_host()
    menu_profile.get()  # decided before the first visit is recorded: is this a new install?
    try:
        import crashlog
        crashlog.install("airgpt")
    except Exception as e:
        print(f"[crashlog] disabled: {e}")
    AI_AUTO = _load_ai_auto()
    if not _wait_for_port(HOST, PORT):
        holder = _port_holder(PORT)
        who = f" Held by PID {holder}." if holder else ""
        print(f"Port {PORT} in use.{who} Run restart.bat, or stop that process first.")
        return

    _firewall_status = try_firewall()
    if wifi_access and not bind_is_loopback(HOST):
        wifi_access.start_mdns(PORT)
    try:
        if app_license:
            hb = app_license.heartbeat()
            print(f"[license] sku={hb.get('sku')} online={hb.get('online', 'n/a')}")
    except Exception as e:
        print(f"[license] heartbeat skip: {e}")
    try:
        import agent_runtime
        agent_runtime.close_interrupted(0)  # runs left open by the last run of the app
    except Exception as e:
        print(f"[agents] close-interrupted skip: {e}")
    threading.Thread(target=clipboard_loop, daemon=True).start()
    threading.Thread(target=screenshot_loop, daemon=True).start()
    if not bind_is_loopback(HOST):
        print(BIND_ALL_WARNING)
    if tunnel_opted_in():
        print(TUNNEL_OPT_IN_WARNING)
        _boot_tunnel_threads()
        tunnel_line = "  Tunnel: on. " + TUNNEL_OPT_IN_WARNING
    else:
        _tunnel.update(url="", provider="", status="off", error="", healthy=False)
        tunnel_line = "  Tunnel: off. Set AIRGPT_TUNNEL=1 only if you accept a public URL."
    threading.Thread(target=network_watcher, daemon=True).start()
    threading.Thread(target=_startup_verify, daemon=True).start()
    try:
        import cortex_orchestrator
        cortex_orchestrator.ensure_worker()
    except Exception as e:
        print(f"[cortex] orchestrator skip: {e}")

    ips = local_ips()
    print(f"\n=== {APP_NAME} v{APP_VERSION} ===")
    print(f"  PC:     http://127.0.0.1:{PORT}")
    if not bind_is_loopback(HOST):
        if wifi_access and wifi_access.mdns_url():
            print(f"  WiFi:   {wifi_access.mdns_url()}  (easy name, same WiFi)")
        if ips:
            print(f"  WiFi:   http://{ips[0]}:{PORT}")
    print(tunnel_line)
    print("  P2P:    http://127.0.0.1:8765/p2p  (no firewall needed)")
    print("  Restart: run restart.bat when you change WiFi\n")

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    # Netie Space is the front-door UI; set AIRGPT_NO_BROWSER=1 for backend-only.
    if os.environ.get("AIRGPT_NO_BROWSER", "").strip() not in ("1", "true", "TRUE", "yes", "YES"):
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")).start()
    else:
        print("  UI:     browser suppressed (AIRGPT_NO_BROWSER=1) — use Netie Space\n")
    # serve_forever() should never raise — socketserver swallows per-request errors — but
    # if the accept loop itself trips, resume instead of taking the whole app down with it.
    while True:
        try:
            server.serve_forever()
            break
        except KeyboardInterrupt:
            server.server_close()
            break
        except Exception as e:
            print(f"[serve] accept loop error, resuming: {e}")
            try:
                import crashlog
                crashlog.exception("serve_forever", e)
            except Exception:
                pass
            time.sleep(0.5)


if __name__ == "__main__":
    main()
