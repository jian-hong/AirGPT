"""Extra routes for parked product work.

clipdrop calls dispatch() after the request gate. Return True only after
the handler has sent a response. Return False to leave the request on the
existing routes.

clipdrop is imported inside functions, never at module import time.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlparse

SHEET_ROW_CAP = 200

_RESTORE = re.compile(r"/api/parking/archived/(\d+)/restore$")
_HOOK_RUNNERS = (
    ("hook_runner", "run"),
    ("hooks", "run"),
    ("user_hooks", "apply"),
)


def _host(handler) -> bool:
    """True when this request is the host machine. A refusal is already sent otherwise."""
    import clipdrop

    if clipdrop._is_host_request(handler.headers, handler.client_address[0]):
        return True
    handler._json(403, {"ok": False, "error": "host only"})
    return False


def _query(handler) -> dict:
    return parse_qs(urlparse(getattr(handler, "path", "") or "").query)


def _body(handler) -> dict:
    raw = handler._body() or b"{}"
    data = json.loads(raw.decode("utf-8") or "{}")
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def _cell(value):
    """One JSON-safe cell. Blank stays blank. NaN is blank."""
    if value is None or isinstance(value, bool):
        return "" if value is None else value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return ""
        if value.is_integer() and abs(value) < 10**15:
            return int(value)
        return value
    if isinstance(value, str):
        return value
    if hasattr(value, "item"):
        try:
            return _cell(value.item())
        except Exception:
            pass
    text = str(value)
    if text in ("nan", "NaT", "<NA>", "None"):
        return ""
    return text


def sheet_table(frames: dict, sheet: str | None, *, cap: int = SHEET_ROW_CAP) -> dict:
    """Rows for one named sheet. A missing name is an error, never another sheet."""
    if not isinstance(frames, dict) or not frames:
        return {"ok": False, "error": "no sheet", "rows": []}
    names = [str(k) for k in frames.keys()]
    if sheet:
        if sheet not in frames:
            return {
                "ok": False,
                "error": "sheet not found",
                "sheet": sheet,
                "sheets": names,
                "rows": [],
            }
        chosen = sheet
    elif len(names) == 1:
        chosen = names[0]
    else:
        return {"ok": False, "error": "name the sheet", "sheets": names, "rows": []}
    columns, rows = frames[chosen]
    rows = list(rows)
    total = len(rows)
    shown = rows[: max(0, int(cap))]
    return {
        "ok": True,
        "sheet": chosen,
        "columns": list(columns),
        "rows": shown,
        "row_count": total,
        "returned": len(shown),
        "capped": total > cap,
    }


def _frames_from_path(path: str) -> dict:
    from pathlib import Path

    from rag.xlsx_sql import load_table_file

    frames = load_table_file(Path(path))
    packed = {}
    for name, df in frames.items():
        cols = [str(c) for c in list(df.columns)]
        rows = [[_cell(v) for v in rec] for rec in df.itertuples(index=False, name=None)]
        packed[str(name)] = (cols, rows)
    return packed


def load_ingested_sheet(source_id: int, sheet: str | None) -> dict:
    """One CSV or one sheet of a file already ingested. The first 200 rows only."""
    from rag import reveal, store

    src = store.get_source(int(source_id))
    if not src:
        return {"ok": False, "error": "source not found", "rows": []}
    path, _origin = reveal.resolve_source_path(src)
    if not path:
        return {"ok": False, "error": "sheet file is not on this machine", "rows": []}
    out = sheet_table(_frames_from_path(path), sheet)
    out["source_id"] = int(source_id)
    out["title"] = str(src.get("title") or "")
    return out


def list_archived_chats() -> list[dict]:
    """Chats hidden by archived=1. The open list query skips these on purpose."""
    import db

    db.init_db()
    with db._lock, db._connect() as conn:
        rows = conn.execute(
            "SELECT id, title, updated_at FROM chat_sessions "
            "WHERE COALESCE(archived,0)=1 ORDER BY updated_at DESC, id DESC"
        ).fetchall()
    return [
        {"id": int(r["id"]), "title": r["title"] or "", "updated_at": r["updated_at"]}
        for r in rows
    ]


def restore_archived_chat(session_id: int) -> dict:
    """The same un-archive write as PATCH archived:false."""
    import db

    row = db.get_session(int(session_id))
    if not row:
        return {"ok": False, "error": "not found"}
    db.update_session_meta(int(session_id), archived=False)
    again = db.get_session(int(session_id)) or {}
    return {
        "ok": True,
        "id": int(session_id),
        "archived": bool(again.get("archived")),
    }


def find_hook_runner():
    """The one hook runner, or None. Zero or several means there is nothing to call."""
    import importlib

    found = []
    for mod_name, fn_name in _HOOK_RUNNERS:
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            # A missing optional module is "no runner". A broken import inside
            # one of those modules must not look like the runner is absent.
            if exc.name != mod_name:
                raise
            continue
        fn = getattr(mod, fn_name, None)
        if callable(fn):
            found.append(fn)
    if len(found) == 1:
        return found[0]
    return None


def hooks_status() -> dict:
    """Report hooks. Opening this list does not run a runner.

    Browser hooks are applied from the page, and only when that page has
    stored hooks and exactly one runner. A GET must not execute code.
    """
    runner = find_hook_runner()
    if runner is not None:
        return {
            "ok": True,
            "applied": False,
            "runner": True,
            "notice": "A hook runner is installed. This list does not run it.",
        }
    return {
        "ok": True,
        "applied": False,
        "notice": "Your hooks are saved in this browser only and are not applied yet.",
    }


def admin_states() -> dict:
    """Suspicious and Concern have no detector here. Leave them unreachable."""
    return {
        "ok": True,
        "suspicious": "unreachable",
        "concern": "unreachable",
        "detector": False,
        "notice": (
            "Suspicious and Concern are on the admin page, but no detector writes them. "
            "They stay unreachable."
        ),
    }


def _chart(handler) -> None:
    from rag.chart_intent import propose

    data = _body(handler)
    cols = data.get("columns") if isinstance(data.get("columns"), list) else []
    out = propose(str(data.get("question") or ""), cols, confirm=bool(data.get("confirm")))
    handler._json(200, out)


def _sheet(handler) -> None:
    q = _query(handler)
    raw = (q.get("source_id") or [""])[0]
    try:
        source_id = int(raw)
    except (TypeError, ValueError):
        handler._json(400, {"ok": False, "error": "source_id required"})
        return
    sheet = (q.get("sheet") or [""])[0] or None
    out = load_ingested_sheet(source_id, sheet)
    code = 200 if out.get("ok") else (404 if out.get("error") in ("source not found", "sheet not found", "sheet file is not on this machine") else 400)
    handler._json(code, out)


def _archived_list(handler) -> None:
    handler._json(200, {"ok": True, "chats": list_archived_chats()})


def _archived_restore(handler, session_id: int) -> None:
    out = restore_archived_chat(session_id)
    handler._json(200 if out.get("ok") else 404, out)


def _joins(handler) -> None:
    import access_policy

    data = access_policy.get_policy()
    handler._json(200, {
        "ok": True,
        "pending": data.get("pending") or [],
        "approved": data.get("approved") or [],
        "denied": data.get("denied") or [],
    })


def _join_approve(handler) -> None:
    import access_policy

    data = _body(handler)
    out = access_policy.approve(str(data.get("ip") or ""), str(data.get("name") or ""))
    code = 200 if out.get("ok") else 400
    handler._json(code, out)


def _join_deny(handler) -> None:
    import access_policy

    data = _body(handler)
    ip = str(data.get("ip") or "").strip()
    if not ip:
        handler._json(400, {"ok": False, "error": "ip required"})
        return
    handler._json(200, access_policy.deny(ip))


def dispatch(handler, path, method):
    """Own a parking path and answer it, or return False so the existing route runs."""
    path = path.rstrip("/") or "/"
    method = (method or "").upper()
    restore = _RESTORE.fullmatch(path)

    owned = (
        (method == "GET" and path == "/api/parking/archived")
        or (method == "POST" and restore is not None)
        or (method == "GET" and path == "/api/parking/joins")
        or (method == "POST" and path == "/api/parking/joins/approve")
        or (method == "POST" and path == "/api/parking/joins/deny")
        or (method == "GET" and path == "/api/parking/hooks")
        or (method == "GET" and path == "/api/parking/admin-states")
        or (method == "POST" and path == "/api/parking/chart")
        or (method == "GET" and path == "/api/parking/sheet")
    )
    if not owned:
        return False
    if not _host(handler):
        return True
    try:
        if method == "GET" and path == "/api/parking/archived":
            _archived_list(handler)
        elif restore is not None:
            _archived_restore(handler, int(restore.group(1)))
        elif method == "GET" and path == "/api/parking/joins":
            _joins(handler)
        elif path == "/api/parking/joins/approve":
            _join_approve(handler)
        elif path == "/api/parking/joins/deny":
            _join_deny(handler)
        elif path == "/api/parking/hooks":
            handler._json(200, hooks_status())
        elif path == "/api/parking/admin-states":
            handler._json(200, admin_states())
        elif path == "/api/parking/chart":
            _chart(handler)
        elif path == "/api/parking/sheet":
            _sheet(handler)
        else:
            handler._json(404, {"ok": False, "error": "not found"})
    except json.JSONDecodeError:
        handler._json(400, {"ok": False, "error": "bad json"})
    except Exception as exc:
        handler._json(400, {"ok": False, "error": str(exc)[:200]})
    return True
