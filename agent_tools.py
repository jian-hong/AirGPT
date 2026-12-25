"""First-party tools for Cortex agent runs — all calls are audited."""
from __future__ import annotations

import hashlib
import json
import threading
from typing import Any, Callable

import agent_store
import audit
import db

try:
    import cortex_client
except ImportError:
    cortex_client = None  # type: ignore

try:
    from ai_engine import retrieve_vault_snippets
except Exception:
    retrieve_vault_snippets = None  # type: ignore


def _audit(tool: str, args: dict, result: Any, *, ok: bool = True, run_id: int = 0, agent_id: int = 0) -> None:
    detail = json.dumps(
        {
            "tool": tool,
            "args_hash": hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:16],
            "result_hash": hashlib.sha256(str(result)[:2000].encode()).hexdigest()[:16],
            "run_id": run_id,
            "agent_id": agent_id,
        },
        ensure_ascii=False,
    )[:500]
    audit.log(f"agent.tool.{tool}", detail=detail, ok=ok)
    if cortex_client:
        try:
            cortex_client.append_ledger(f"agent.tool.{tool}", detail)
        except Exception:
            pass


def vault_read(path: str = "", query: str = "", *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"path": path, "query": query}
    try:
        if query:
            snippets = []
            if retrieve_vault_snippets:
                raw = retrieve_vault_snippets(query, k=8) or ""
                if raw:
                    snippets.append({"excerpt": raw[:2000]})
            else:
                from config import DATA_DIR

                root = DATA_DIR / "vault"
                if root.is_dir():
                    q = query.lower()
                    for p in root.rglob("*.md"):
                        text = p.read_text(encoding="utf-8", errors="ignore")
                        if q in text.lower():
                            snippets.append({"path": str(p), "excerpt": text[:400]})
                        if len(snippets) >= 8:
                            break
            out = {"ok": True, "snippets": snippets}
        else:
            tree = db.list_vault_tree() if hasattr(db, "list_vault_tree") else {"categories": []}
            out = {"ok": True, "tree": tree}
        _audit("vault_read", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("vault_read", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def vault_write(title: str, body: str, category: str = "general", *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"title": title, "category": category, "len": len(body or "")}
    try:
        import vault as vault_mod

        backend = "local_vault"
        try:
            backend = str(agent_store.memory_overview().get("backend") or "local_vault")
        except Exception:
            pass

        if backend == "project_wing":
            rel = vault_mod.write_drawer(
                project=category or "general",
                title=title or "note",
                body=body or "",
                room="general",
                source="agent",
            )
            path_str = str((vault_mod.ROOT / "data" / rel).resolve())
        else:
            from config import DATA_DIR
            from datetime import datetime

            folder = DATA_DIR / "vault" / (category or "general")
            folder.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in (title or "note"))[:60].strip() or "note"
            path = folder / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe}.md"
            path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
            path_str = str(path)
            rel = None

        if cortex_client:
            try:
                cortex_client.append_ledger("vault.saved", path_str)
            except Exception:
                pass
        out = {"ok": True, "path": path_str, "backend": backend}
        if rel:
            out["rel"] = rel
        _audit("vault_write", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("vault_write", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def audit_append(action: str, detail: str = "", *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"action": action, "detail": detail[:200]}
    try:
        audit.log(action[:80], detail=detail[:500], ok=True)
        out = {"ok": True}
        _audit("audit_append", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("audit_append", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def session_summarize(session_id: int = 0, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"session_id": session_id}
    try:
        msgs = db.get_messages(session_id=int(session_id) or None) if session_id else db.get_messages()
        lines = []
        for m in (msgs or [])[-40:]:
            who = m.get("device_name") or "?"
            text = (m.get("text") or m.get("ai_analysis") or "")[:240]
            if text:
                lines.append(f"- {who}: {text}")
        summary = "Session summary\n" + ("\n".join(lines) if lines else "(empty)")
        out = {"ok": True, "summary": summary[:6000], "count": len(lines)}
        _audit("session_summarize", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("session_summarize", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def fs_read(path: str = "", *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"path": path}
    try:
        import workspace_api

        out = workspace_api.read_file(path)
        _audit("fs_read", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("fs_read", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def fs_write(path: str, content: str, *, apply: bool = True, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"path": path, "len": len(content or ""), "apply": apply}
    try:
        import workspace_api

        out = workspace_api.write_file(path, content, apply=apply)
        _audit("fs_write", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("fs_write", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def fs_patch(path: str, old: str, new: str, *, apply: bool = True, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"path": path, "apply": apply}
    try:
        import workspace_api

        out = workspace_api.patch_file(path, old, new, apply=apply)
        _audit("fs_patch", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("fs_patch", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def fs_search(query: str, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"query": query}
    try:
        import workspace_api

        out = workspace_api.search_files(query)
        _audit("fs_search", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("fs_search", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def fs_glob(pattern: str = "**/*", *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"pattern": pattern}
    try:
        import workspace_api

        out = workspace_api.glob_paths(pattern)
        _audit("fs_glob", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("fs_glob", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def run_command(cmd: str, *, cwd: str = "", run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"cmd": cmd[:200], "cwd": cwd}
    try:
        import terminal_pty

        out = terminal_pty.run_command(cmd, cwd=cwd)
        _audit("run_command", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("run_command", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def _slugify(name: str) -> str:
    import re

    s = re.sub(r"[^a-zA-Z0-9]+", "-", (name or "app").strip().lower()).strip("-")
    return (s or "app")[:48]


def is_pomodoro_ask(text: str) -> bool:
    """One-line app ask DR-0002 names: pomodoro / tomato timer."""
    blob = (text or "").lower()
    return any(w in blob for w in ("pomodoro", "tomato timer", "focus timer"))


def _infer_scaffold_kind(name: str, kind: str) -> str:
    blob = f"{name} {kind}".lower()
    if is_pomodoro_ask(blob) or "timer" in blob:
        return "timer"
    k = (kind or "").strip().lower()
    return k or "table"


def scaffold_from_ask(prompt: str, **kw) -> dict:
    """Turn a one-line ask into app_scaffold. Used by chat and the agent loop."""
    text = (prompt or "").strip()
    kind = _infer_scaffold_kind(text, "")
    name = "Pomodoro" if kind == "timer" else (text[:40] or "Live app")
    return app_scaffold(name, kind=kind, **kw)


def _default_scaffold_files(name: str, kind: str) -> dict[str, str]:
    """Minimal shared table tool — VDML-shaped sheet for the Small Software beat."""
    title = name or "Live sheet"
    if kind == "timer":
        return {
            "index.html": (
                "<!DOCTYPE html>\n<html lang=\"en\"><head>\n"
                "<meta charset=\"utf-8\"/><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"/>\n"
                f"<title>{title}</title>\n"
                "<style>body{margin:0;display:grid;place-items:center;min-height:100vh;"
                "font-family:Segoe UI,system-ui,sans-serif;background:#1a1214;color:#f6e9e6}"
                "h1{font-size:16px;opacity:.7}#t{font:700 48px/1 ui-monospace,monospace}"
                "button{margin:6px;padding:8px 14px;border-radius:8px;border:1px solid #fff3;"
                "background:#fff1;color:inherit;cursor:pointer}</style>\n"
                "</head><body>\n"
                f"<main><h1>{title}</h1><p id=\"t\">25:00</p>"
                "<p><button id=\"go\" type=\"button\">Start</button>"
                "<button id=\"reset\" type=\"button\">Reset</button></p></main>\n"
                "<script src=\"app.js\"></script>\n</body></html>\n"
            ),
            "app.js": (
                "(function(){\n"
                "var left=25*60,t=null,el=document.getElementById('t'),go=document.getElementById('go');\n"
                "function paint(){el.textContent=String(Math.floor(left/60)).padStart(2,'0')+':'+"
                "String(left%60).padStart(2,'0')}\n"
                "function tick(){if(left<=0){clearInterval(t);t=null;go.textContent='Start';return}"
                "left--;paint()}\n"
                "go.onclick=function(){if(t){clearInterval(t);t=null;go.textContent='Start';return}"
                "t=setInterval(tick,1000);go.textContent='Pause'};\n"
                "document.getElementById('reset').onclick=function(){"
                "clearInterval(t);t=null;left=25*60;go.textContent='Start';paint()};\n"
                "paint();\n"
                "})();\n"
            ),
        }
    if kind in ("table", "vdml", "sheet", "static", ""):
        return {
            "index.html": (
                "<!DOCTYPE html>\n<html lang=\"en\"><head>\n"
                "<meta charset=\"utf-8\"/><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"/>\n"
                f"<title>{title}</title>\n<link rel=\"stylesheet\" href=\"styles.css\"/>\n"
                "</head><body>\n<main class=\"sheet\">\n"
                f"  <header><p class=\"brand\">AirGPT Live</p><h1>{title}</h1>\n"
                "  <p class=\"lede\">Shared in this chat — edits sync to teammates.</p></header>\n"
                "  <table id=\"grid\"><thead><tr><th>Part</th><th>Qty</th><th>Unit</th><th>Lead (wks)</th></tr></thead>\n"
                "  <tbody></tbody></table>\n"
                "  <p class=\"hint\" id=\"status\">Loading shared state…</p>\n"
                "</main>\n<script src=\"app.js\"></script>\n</body></html>\n"
            ),
            "styles.css": (
                "body{margin:0;font-family:Segoe UI,system-ui,sans-serif;background:#0f1115;color:#e8eaed}\n"
                ".sheet{padding:16px}h1{font-size:18px;margin:4px 0 8px}.brand{opacity:.6;font-size:11px;margin:0}\n"
                ".lede{font-size:12px;opacity:.75;margin:0 0 12px}table{width:100%;border-collapse:collapse;font-size:13px}\n"
                "th,td{border:1px solid #2a2f3a;padding:6px 8px}th{background:#1a1f29;text-align:left}\n"
                "td input{width:100%;background:transparent;border:0;color:inherit;font:inherit}\n"
                ".hint{font-size:11px;opacity:.6;margin-top:10px}\n"
                "body.readonly input{pointer-events:none;opacity:.85}\n"
            ),
            "app.js": r"""(function(){
  const params=new URLSearchParams(location.search);
  const appId=params.get('app')||'';
  const readonly=params.get('ro')==='1';
  if(readonly)document.body.classList.add('readonly');
  const tbody=document.querySelector('#grid tbody');
  const status=document.getElementById('status');
  let rows=[{part:'NMD-PHY-44G',qty:'120',unit:'18.40',lead:'6'},{part:'NMD-PLL-22',qty:'80',unit:'12.75',lead:'4'}];
  function render(){
    tbody.innerHTML=rows.map((r,i)=>'<tr>'+
      '<td><input data-r="'+i+'" data-k="part" value="'+(r.part||'')+'"/></td>'+
      '<td><input data-r="'+i+'" data-k="qty" value="'+(r.qty||'')+'"/></td>'+
      '<td><input data-r="'+i+'" data-k="unit" value="'+(r.unit||'')+'"/></td>'+
      '<td><input data-r="'+i+'" data-k="lead" value="'+(r.lead||'')+'"/></td>'+
      '</tr>').join('');
    tbody.querySelectorAll('input').forEach(inp=>{
      inp.addEventListener('change',()=>{
        const i=+inp.dataset.r;const k=inp.dataset.k;
        rows[i]=rows[i]||{};rows[i][k]=inp.value;save();
      });
    });
  }
  function load(){
    if(!appId){render();status.textContent='Local only';return}
    status.textContent='Loading…';
    try{parent.postMessage({type:'airgpt_app_state_read',appId:appId},'*')}catch(e){}
    render();
  }
  function save(){
    if(readonly||!appId)return;
    status.textContent='Saving…';
    try{parent.postMessage({type:'airgpt_app_state_write',appId:appId,state:{rows:rows}},'*')}catch(e){}
  }
  window.addEventListener('message',(ev)=>{
    const d=ev.data||{};
    if(d.type==='airgpt_app_state'&&d.appId===appId&&d.state&&Array.isArray(d.state.rows)){
      rows=d.state.rows;render();status.textContent=d.saved?'Synced':'Updated';
    }
  });
  load();
})();
""",
        }
    return {
        "index.html": f"<!DOCTYPE html><html><body><h1>{title}</h1><p>Scaffolded by AirGPT.</p></body></html>\n",
    }


def app_scaffold(
    name: str,
    kind: str = "table",
    files: dict | None = None,
    *,
    run_id: int = 0,
    agent_id: int = 0,
) -> dict:
    """Write apps/<slug>/, register a unique port, return mount info for Live App Card."""
    args = {"name": name, "kind": kind, "files": len(files or {})}
    try:
        import apps_hub
        from config import ROOT

        kind = _infer_scaffold_kind(name, kind)
        slug = _slugify(name)
        app_id = slug
        base = app_id
        n = 2
        while True:
            existing = None
            try:
                for a in (apps_hub.registry().get("apps") or []):
                    if a.get("id") == app_id:
                        existing = a
                        break
            except Exception:
                existing = None
            if not existing:
                break
            app_id = f"{base}-{n}"
            n += 1

        root = ROOT / "apps" / app_id
        root.mkdir(parents=True, exist_ok=True)
        payload = files if isinstance(files, dict) and files else _default_scaffold_files(name, kind)
        written = []
        for rel, content in payload.items():
            rel_s = str(rel).replace("\\", "/").lstrip("/")
            if ".." in rel_s or rel_s.startswith("/") or ":" in rel_s:
                continue
            path = root / rel_s
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(content), encoding="utf-8")
            written.append(rel_s)

        port = apps_hub.next_free_port()
        entry = {
            "id": app_id,
            "name": (name or app_id)[:80],
            "port": port,
            "health": "/",
            "url": f"http://127.0.0.1:{port}/",
            "cwd": f"apps/{app_id}",
            "start": ["python", "-m", "http.server", str(port)],
            "kind": "sidecar",
            "open": "card",
            "scaffold": True,
        }
        reg = apps_hub.register_app(entry)
        if not reg.get("ok"):
            out = {"ok": False, "error": reg.get("error") or "register failed"}
            _audit("app_scaffold", args, out, ok=False, run_id=run_id, agent_id=agent_id)
            return out
        if kind != "timer":
            apps_hub.set_app_state(app_id, {"rows": [
                {"part": "NMD-PHY-44G", "qty": "120", "unit": "18.40", "lead": "6"},
                {"part": "NMD-PLL-22", "qty": "80", "unit": "12.75", "lead": "4"},
            ]})
        out = {
            "ok": True,
            "app_id": app_id,
            "name": entry["name"],
            "port": port,
            "cwd": str(root),
            "files": written,
            "url": entry["url"],
            "health": "scaffolding",
            "card": {
                "kind": "app_card",
                "app_id": app_id,
                "name": entry["name"],
                "port": port,
                "health": "scaffolding",
                "slug": app_id,
            },
        }
        _audit("app_scaffold", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("app_scaffold", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def git_status(*, run_id: int = 0, agent_id: int = 0) -> dict:
    return run_command("git status", run_id=run_id, agent_id=agent_id)


def git_diff(path: str = "", *, run_id: int = 0, agent_id: int = 0) -> dict:
    path = (path or "").replace("\\", "/").strip()
    if path and (".." in path.split("/") or any(c in path for c in '|;&`"\'<>\n')):
        return {"ok": False, "error": "invalid path", "exit_code": -1, "stdout": "", "stderr": ""}
    cmd = f"git diff -- {path}" if path else "git diff"
    return run_command(cmd, run_id=run_id, agent_id=agent_id)


def memory_add(fact: str, project: str = "general", *, run_id: int = 0, agent_id: int = 0) -> dict:
    """Remember one durable fact.

    Two faults fixed here, both of which made this the most misleading call in the
    tool set:

    `project` defaulted to "" and carry_pack's predicate is `(?='' OR project=?)`
    against the *caller's* project, so every fact written by the model landed in a
    drawer chat could never open. The one tool the assistant has for deliberately
    remembering something wrote to nowhere.

    And the return value of add_memory was discarded in favour of a hardcoded
    `{"ok": True}`, so a refusal - a fail-closed secret gate, a classifier reject,
    a disk error - was reported to both the model and the user as success.
    """
    args = {"fact": (fact or "")[:500], "project": project}
    try:
        import memory_index

        res = memory_index.add_memory(
            kind="memory",
            title=(fact or "fact")[:48].replace("\n", " "),
            body=fact,
            project=(project or "general"),
            source="agent",
        )
        ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
        out = res if isinstance(res, dict) else {"ok": True}
        _audit("memory_add", args, out, ok=ok, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("memory_add", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def memory_search(query: str, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"query": query}
    try:
        import memory_index

        hits = memory_index.search(query, k=8) or []
        out = {"ok": True, "hits": hits}
        _audit("memory_search", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("memory_search", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def memory_forget(memory_id: int, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"id": memory_id}
    try:
        import memory_index

        memory_index.delete_memory(int(memory_id))
        out = {"ok": True}
        _audit("memory_forget", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("memory_forget", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def web_search(query: str, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"query": query}
    try:
        import web_ask

        got = web_ask.run(web_ask.clean_query(query), max_results=5)
        out = {"ok": got["ok"], "query": got["query"], "read_at": got["read_at"], "results": got["results"],
               "snippets": [{"excerpt": f"{r['title']}\n{r['url']}\n{r['snippet']}"[:600], "url": r["url"]} for r in got["results"]]}
        if not got["ok"]:
            out["error"] = got["error"]
        _audit("web_search", args, out, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("web_search", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def rag_list_spaces(*, run_id: int = 0, agent_id: int = 0) -> dict:
    args: dict = {}
    try:
        from rag import store as rag_store
        from rag.agents import seed_rag_agents

        seed_rag_agents()
        spaces = rag_store.list_spaces()
        out = {"ok": True, "spaces": spaces}
        _audit("rag_list_spaces", args, {"ok": True, "n": len(spaces)}, ok=True, run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("rag_list_spaces", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def rag_ingest(space_id: int = 0, path: str = "", paths: list | None = None, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"space_id": space_id, "path": path, "paths": paths}
    try:
        from rag import ingest as rag_ingest_mod
        from rag import store as rag_store

        sid = int(space_id or 0)
        if sid <= 0:
            sp = rag_store.create_space("Agent RAG")
            sid = int(sp["id"])
        plist = list(paths or [])
        if path:
            plist.append(path)
        if not plist:
            out = {"ok": False, "error": "path or paths required"}
            _audit("rag_ingest", args, out, ok=False, run_id=run_id, agent_id=agent_id)
            return out
        out = rag_ingest_mod.ingest_paths(sid, plist, force=True)
        out["space_id"] = sid
        _audit("rag_ingest", args, {"ok": out.get("ok"), "job_id": out.get("job_id")}, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("rag_ingest", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


# The knowledge space the person chose for the chat being answered on this thread.
_chat_space = threading.local()


def set_chat_space(space_id: int) -> None:
    _chat_space.id = int(space_id or 0)


def _pick_space(space_id: int) -> tuple[int, dict | None]:
    """The space to read: the one named, the one chosen for this chat, or the only one there is.

    With several spaces and none chosen, taking the first would answer from the wrong files,
    so the names go back instead and the person picks.
    """
    from rag import store as rag_store

    sid = int(space_id or 0) or int(getattr(_chat_space, "id", 0) or 0)
    if sid > 0:
        return sid, None
    spaces = rag_store.list_spaces(limit=50)
    if len(spaces) == 1:
        return int(spaces[0]["id"]), None
    if not spaces:
        return 0, {"ok": False, "error": "no RAG spaces"}
    return 0, {"ok": False, "error": "No knowledge space is chosen for this chat. Ask the person which one to use.",
               "spaces": [{"id": s["id"], "name": s["name"]} for s in spaces]}


def sheet_query(operation: str = "sum", column: str = "", group_by: str = "", filters: list | None = None, months: list | None = None,
                top: int = 0, lowest: bool = False, file: str = "", sheet: str = "", *, run_id: int = 0, agent_id: int = 0) -> dict:
    """Work out one figure or ranking over every row of a sheet attached to this chat."""
    import chat_files

    args = {"operation": operation, "column": column, "group_by": group_by, "filters": filters, "months": months, "file": file, "sheet": sheet}
    sheets = [s for s in chat_files.turn_sheets()
              if (not file or file.casefold() in s.file.casefold()) and (not sheet or sheet.casefold() == s.name.casefold())]
    if not sheets:
        out = {"ok": False, "error": "no such sheet", "sheets": [s.where for s in chat_files.turn_sheets()]}
    else:
        out = {"ok": False, "error": ""}
        for s in sheets:
            try:
                r = chat_files.calculate(s, operation or "sum", column, filters=filters, group_by=group_by,
                                         months=[str(m) for m in months or []] or None, top=int(top or 0), lowest=bool(lowest))
                r["groups"] = r["groups"][:200] if "groups" in r else None
                out = {"ok": True, "in_words": chat_files.say(r if r["groups"] is not None else {k: v for k, v in r.items() if k != "groups"}), "rows_used": r["rows_used"], "rows_total": r["rows_total"]}
                break
            except (ValueError, TypeError, AttributeError) as e:
                out["error"] = out["error"] or str(e)[:300]
    _audit("sheet_query", args, {"ok": out["ok"]}, ok=out["ok"], run_id=run_id, agent_id=agent_id)
    return out


def rag_search(query: str, space_id: int = 0, depth: str = "high", *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"query": query, "space_id": space_id, "depth": depth}
    try:
        from rag import retrieve as rag_retrieve

        sid, out = _pick_space(space_id)
        if out:
            _audit("rag_search", args, out, ok=False, run_id=run_id, agent_id=agent_id)
            return out
        out = rag_retrieve.search(sid, query, depth=depth or "high", top_k=8, debug=False)
        _audit("rag_search", args, {"ok": out.get("ok"), "trace_id": out.get("trace_id")}, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("rag_search", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def rag_answer(query: str, space_id: int = 0, depth: str = "high", chat_id: int = 0, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"query": query, "space_id": space_id, "depth": depth, "chat_id": chat_id}
    try:
        from rag import answer as rag_answer_mod

        sid, out = _pick_space(space_id)
        if out:
            _audit("rag_answer", args, out, ok=False, run_id=run_id, agent_id=agent_id)
            return out
        out = rag_answer_mod.answer(sid, query, depth=depth or "high", chat_id=int(chat_id or 0), use_llm=True)
        _audit("rag_answer", args, {"ok": out.get("ok"), "trace_id": out.get("trace_id")}, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
        return out
    except Exception as e:
        out = {"ok": False, "error": str(e)[:300]}
        _audit("rag_answer", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out


def dms_query(object_type: str = "", filters: dict | None = None, limit: int = 20, *, run_id: int = 0, agent_id: int = 0) -> dict:
    """O5 — read DMS objects via the Cortex Agent SDK sidecar (PII-scoped)."""
    args = {"object_type": object_type, "filters": filters or {}, "limit": limit}
    if not cortex_client or not hasattr(cortex_client, "query_objects"):
        out = {"ok": False, "error": "cortex sidecar unavailable"}
        _audit("dms_query", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out
    out = cortex_client.query_objects(object_type, filters or {}, limit=limit)
    _audit("dms_query", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def dms_action(action_id: str = "", params: dict | None = None, confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0) -> dict:
    """O5 — invoke a registered DMS action type (governed F8 path, ledgered).

    Denials come back with a verdict (rbac / confirm_required / unregistered)
    instead of raising — the agent loop can surface "needs human confirm".
    """
    args = {"action_id": action_id, "confirmed": bool(confirmed)}
    if not cortex_client or not hasattr(cortex_client, "call_action"):
        out = {"ok": False, "error": "cortex sidecar unavailable"}
        _audit("dms_action", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out
    out = cortex_client.call_action(
        action_id, params or {}, confirmed=bool(confirmed), run_id=f"agent{agent_id}r{run_id}" if run_id else None
    )
    _audit("dms_action", args, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def constructor_ghost(nodes: list | None = None, edges: list | None = None, *, run_id: int = 0, agent_id: int = 0) -> dict:
    """Compile a Constructor canvas via the Cortex sidecar (no LLM)."""
    args = {"nodes": nodes or [], "edges": edges or []}
    if not cortex_client or not hasattr(cortex_client, "constructor_ghost"):
        out = {"ok": False, "error": "cortex sidecar unavailable"}
        _audit("constructor_ghost", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out
    out = cortex_client.constructor_ghost(args["nodes"], args["edges"]) or {"ok": False, "error": "offline"}
    if "ok" not in out:
        out = {"ok": True, **out}
    _audit("constructor_ghost", args, {"ok": out.get("ok")}, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def constructor_recommend(nodes: list | None = None, edges: list | None = None, *, run_id: int = 0, agent_id: int = 0) -> dict:
    args = {"nodes": nodes or [], "edges": edges or []}
    if not cortex_client or not hasattr(cortex_client, "constructor_recommend"):
        out = {"ok": False, "error": "cortex sidecar unavailable"}
        _audit("constructor_recommend", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out
    out = cortex_client.constructor_recommend(args["nodes"], args["edges"]) or {"ok": False, "error": "offline"}
    if "ok" not in out:
        out = {"ok": True, **out}
    _audit("constructor_recommend", args, {"ok": out.get("ok")}, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def auto_caller_pick(goal: str = "", top_k: int = 5, *, run_id: int = 0, agent_id: int = 0) -> dict:
    """Ask Cortex MCP auto-caller which first-party tools match a goal."""
    args = {"goal": goal, "top_k": int(top_k or 5)}
    if not cortex_client or not hasattr(cortex_client, "mcp_call"):
        out = {"ok": False, "error": "cortex sidecar unavailable"}
        _audit("auto_caller_pick", args, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out
    raw = cortex_client.mcp_call("auto_caller.pick", args) or {}
    out = raw.get("result") if isinstance(raw.get("result"), dict) else raw
    if not isinstance(out, dict):
        out = {"ok": False, "error": "bad_mcp_payload"}
    if "ok" not in out:
        out = {"ok": bool(raw.get("ok", True)), **out}
    _audit("auto_caller_pick", args, {"ok": out.get("ok")}, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out



def desktop_observe(*, run_id: int = 0, agent_id: int = 0) -> dict:
    """See the screen: cursor, foreground app, windows, screenshot meta."""
    import desktop_control

    out = desktop_control.observe()
    # Never put megabyte screenshots into the audit log
    audit_out = {k: v for k, v in out.items() if k != "screenshot"}
    if isinstance(out.get("screenshot"), dict):
        audit_out["screenshot"] = {
            k: out["screenshot"].get(k)
            for k in ("ok", "width", "height", "bytes", "png_omitted")
        }
    _audit("desktop_observe", {}, audit_out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def desktop_plan(goal: str = "", tokens_left: int = 0, prefer: str = "", *, run_id: int = 0, agent_id: int = 0) -> dict:
    """Chill plan: pick Word vs ChatGPT vs Claude vs tutorial from what is open."""
    import desktop_playbook

    out = desktop_playbook.plan_task(
        goal,
        tokens_left=int(tokens_left) if tokens_left else None,
        prefer=prefer or None,
    )
    _audit("desktop_plan", {"goal": goal[:200]}, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def desktop_click(x: int = 0, y: int = 0, button: str = "left", confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0) -> dict:
    import desktop_control

    out = desktop_control.click(int(x), int(y), button=button or "left", confirmed=bool(confirmed))
    _audit("desktop_click", {"x": x, "y": y, "confirmed": confirmed}, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def desktop_type(text: str = "", confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0) -> dict:
    import desktop_control

    out = desktop_control.type_text(text or "", confirmed=bool(confirmed))
    _audit("desktop_type", {"chars": len(text or ""), "confirmed": confirmed}, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def desktop_scroll(dy: int = -3, confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0) -> dict:
    import desktop_control

    out = desktop_control.scroll(int(dy), confirmed=bool(confirmed))
    _audit("desktop_scroll", {"dy": dy, "confirmed": confirmed}, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def desktop_drag(x1: int = 0, y1: int = 0, x2: int = 0, y2: int = 0, confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0) -> dict:
    import desktop_control

    out = desktop_control.drag(int(x1), int(y1), int(x2), int(y2), confirmed=bool(confirmed))
    _audit("desktop_drag", {"confirmed": confirmed}, out, ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def _browser_slim(out: dict) -> dict:
    """Audit view: action codes only. Page text and typed input stay out of the log."""
    return {
        "ok": bool(out.get("ok")),
        "error": out.get("error") or "",
        "performed": bool(out.get("performed")),
    }


# Extra keys are ignored on purpose. A model cannot pass host=true to widen
# access. The agent loop may also inject apply=false; confirmed is the gate.
def browser_status(*, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.status()
    _audit("browser_status", {}, _browser_slim(out), ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def browser_navigate(url: str = "", submit: bool = False, confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.navigate(url or "", submit=submit is True, confirmed=confirmed)
    _audit(
        "browser_navigate",
        {"submit": submit is True, "confirmed": confirmed is True},
        _browser_slim(out),
        ok=bool(out.get("ok")),
        run_id=run_id,
        agent_id=agent_id,
    )
    return out


def browser_snapshot(*, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.snapshot()
    _audit("browser_snapshot", {}, _browser_slim(out), ok=bool(out.get("ok")), run_id=run_id, agent_id=agent_id)
    return out


def browser_click(ref: str = "", confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.click(ref or "", confirmed=confirmed)
    _audit(
        "browser_click",
        {"ref": ref, "confirmed": confirmed is True},
        _browser_slim(out),
        ok=bool(out.get("ok")),
        run_id=run_id,
        agent_id=agent_id,
    )
    return out


def browser_type(ref: str = "", text: str = "", confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.type_text(ref or "", text or "", confirmed=confirmed)
    _audit(
        "browser_type",
        {"ref": ref, "chars": len(text or ""), "confirmed": confirmed is True},
        _browser_slim(out),
        ok=bool(out.get("ok")),
        run_id=run_id,
        agent_id=agent_id,
    )
    return out


def browser_select(ref: str = "", option: str = "", confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.select_option(ref or "", option or "", confirmed=confirmed)
    _audit(
        "browser_select",
        {"ref": ref, "confirmed": confirmed is True},
        _browser_slim(out),
        ok=bool(out.get("ok")),
        run_id=run_id,
        agent_id=agent_id,
    )
    return out


def browser_submit(ref: str = "", confirmed: bool = False, *, run_id: int = 0, agent_id: int = 0, **_extra) -> dict:
    import browser_mcp

    out = browser_mcp.submit(ref or "", confirmed=confirmed)
    _audit(
        "browser_submit",
        {"ref": ref, "confirmed": confirmed is True},
        _browser_slim(out),
        ok=bool(out.get("ok")),
        run_id=run_id,
        agent_id=agent_id,
    )
    return out


TOOLS: dict[str, Callable[..., dict]] = {
    "vault_read": vault_read,
    "vault_write": vault_write,
    "audit_append": audit_append,
    "session_summarize": session_summarize,
    "web_search": web_search,
    "fs_read": fs_read,
    "fs_write": fs_write,
    "fs_patch": fs_patch,
    "fs_search": fs_search,
    "fs_glob": fs_glob,
    "app_scaffold": app_scaffold,
    "run_command": run_command,
    "git_status": git_status,
    "git_diff": git_diff,
    "memory_add": memory_add,
    "memory_search": memory_search,
    "memory_forget": memory_forget,
    "rag_list_spaces": rag_list_spaces,
    "rag_ingest": rag_ingest,
    "rag_search": rag_search,
    "rag_answer": rag_answer,
    "sheet_query": sheet_query,
    "dms_query": dms_query,
    "dms_action": dms_action,
    "constructor_ghost": constructor_ghost,
    "constructor_recommend": constructor_recommend,
    "auto_caller_pick": auto_caller_pick,
    "desktop_observe": desktop_observe,
    "desktop_plan": desktop_plan,
    "desktop_click": desktop_click,
    "desktop_type": desktop_type,
    "desktop_scroll": desktop_scroll,
    "desktop_drag": desktop_drag,
    "browser_status": browser_status,
    "browser_navigate": browser_navigate,
    "browser_snapshot": browser_snapshot,
    "browser_click": browser_click,
    "browser_type": browser_type,
    "browser_select": browser_select,
    "browser_submit": browser_submit,
    # Handled specially in agent_runtime (needs parent run context); stub keeps schema discovery working
    "subagent_dispatch": lambda prompt="", text="", agent_id=0, run_id=0, **kw: {
        "ok": False,
        "error": "subagent_dispatch must run inside agent_runtime",
    },
}


def tool_schemas(names: list[str] | None = None) -> list[dict]:
    """JSON schemas for LLM tool-calling loop."""
    catalog = {
        "vault_read": {"description": "Search vault notes", "params": ["query", "path"]},
        "vault_write": {"description": "Save note to vault", "params": ["title", "body", "category"]},
        "web_search": {"description": "Search the web", "params": ["query"]},
        "session_summarize": {"description": "Summarize chat session", "params": ["session_id"]},
        "fs_read": {"description": "Read workspace file", "params": ["path"]},
        "fs_write": {"description": "Write workspace file", "params": ["path", "content"]},
        "fs_patch": {"description": "Patch workspace file", "params": ["path", "old", "new"]},
        "fs_search": {"description": "Search workspace files", "params": ["query"]},
        "fs_glob": {"description": "Glob workspace paths", "params": ["pattern"]},
        "app_scaffold": {
            "description": "Scaffold a small shared app under apps/<slug>, register a unique port, return Live App Card payload",
            "params": ["name", "kind", "files"],
        },
        "run_command": {"description": "Run allowlisted shell command", "params": ["cmd", "cwd"]},
        "git_status": {"description": "Git status in workspace", "params": []},
        "git_diff": {"description": "Git diff for path", "params": ["path"]},
        "memory_add": {"description": "Remember a fact", "params": ["fact"]},
        "memory_search": {"description": "Search memories", "params": ["query"]},
        "rag_list_spaces": {"description": "List RAG knowledge spaces", "params": []},
        "rag_ingest": {"description": "Ingest path(s) into a RAG space", "params": ["space_id", "path", "paths"]},
        "rag_search": {"description": "Hybrid search a RAG space", "params": ["query", "space_id", "depth"]},
        "rag_answer": {"description": "Answer from a RAG space with citations", "params": ["query", "space_id", "depth", "chat_id"]},
        "sheet_query": {"description": "Work out a total, average, count, highest or lowest over EVERY row of a sheet attached to this chat. "
                        "operation: sum|avg|count|max|min. filters: [{\"column\",\"op\": =|!=|>|>=|<|<=|contains,\"value\"}]. months: [\"2026-03\"]. "
                        "group_by: a column name or \"month\". top: how many groups to list, largest first (lowest=true for smallest first).",
                        "params": ["operation", "column", "group_by", "filters", "months", "top", "lowest", "file", "sheet"]},
        "dms_query": {"description": "Read DMS warehouse objects (inventory/suppliers/locations/shipments/transactions/alerts) via Cortex; PII columns are never returned", "params": ["object_type", "filters", "limit"]},
        "dms_action": {"description": "Invoke a governed DMS action type (e.g. export_pptx); may return confirm_required — ask the human, then retry with confirmed=true", "params": ["action_id", "params", "confirmed"]},
        "constructor_ghost": {"description": "Compile a Constructor canvas via Cortex (no LLM run)", "params": ["nodes", "edges"]},
        "constructor_recommend": {"description": "Rank live Constructor coordination patterns via Cortex", "params": ["nodes", "edges"]},
        "auto_caller_pick": {"description": "Ask Cortex which first-party tools match a goal; WhatsApp send stays parked", "params": ["goal", "top_k"]},
        "desktop_observe": {"description": "See the desktop: cursor position, foreground app, open windows, screenshot", "params": []},
        "desktop_plan": {"description": "Plan a human-style action path (Word vs ChatGPT vs Claude vs tutorial) from what is already open", "params": ["goal", "tokens_left", "prefer"]},
        "desktop_click": {"description": "Click at screen x,y (needs confirmed=true)", "params": ["x", "y", "button", "confirmed"]},
        "desktop_type": {"description": "Type/paste text into the focused app (needs confirmed=true)", "params": ["text", "confirmed"]},
        "desktop_scroll": {"description": "Scroll the focused window (needs confirmed=true)", "params": ["dy", "confirmed"]},
        "desktop_drag": {"description": "Drag cursor from x1,y1 to x2,y2 (needs confirmed=true)", "params": ["x1", "y1", "x2", "y2", "confirmed"]},
        "browser_status": {"description": "Report whether host browser control is enabled. Does not launch a driver.", "params": []},
        "browser_navigate": {"description": "Open an http(s) URL in the host browser when AIRGPT_BROWSER_MCP=1. A new origin, including the first page, and submit=true need confirmed=true. Same-origin navigation does not.", "params": ["url", "submit", "confirmed"]},
        "browser_snapshot": {"description": "Read the accessibility tree and element refs. Host-only. No cookies.", "params": []},
        "browser_click": {"description": "Click an element ref from browser_snapshot (needs confirmed=true)", "params": ["ref", "confirmed"]},
        "browser_type": {"description": "Fill an element ref (needs confirmed=true). Typed text is not written to the audit log.", "params": ["ref", "text", "confirmed"]},
        "browser_select": {"description": "Choose a dropdown option by its visible label (needs confirmed=true)", "params": ["ref", "option", "confirmed"]},
        "browser_submit": {"description": "Activate a submit control (needs confirmed=true)", "params": ["ref", "confirmed"]},
        "subagent_dispatch": {
            "description": "Queue an isolated child subagent (deep mode only, max 2)",
            "params": ["prompt", "agent_id"],
        },
    }
    keys = names or list(catalog.keys())
    return [{"name": k, **catalog[k]} for k in keys if k in catalog]

def run_tool(name: str, params: dict | None = None, *, run_id: int = 0, agent_id: int = 0) -> dict:
    fn = TOOLS.get(name)
    if not fn:
        out = {"ok": False, "error": f"unknown tool: {name}"}
        _audit(name or "unknown", params or {}, out, ok=False, run_id=run_id, agent_id=agent_id)
        return out
    params = params or {}
    return fn(**params, run_id=run_id, agent_id=agent_id)
