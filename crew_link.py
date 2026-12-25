"""AirGPT's link to Netie Crew, the one place that runs helpers, approvals and schedules.

AirGPT shows and sends; it keeps no helper, no schedule and no approval of its own
(PRODUCT_ROLES.md: no second orchestrator). Every call below is one named operation on Crew,
never an open proxy: a path from the browser is matched here, and only the fields listed
here are passed on.

Crew is found at AIRGPT_CREW_URL (environment or env.local), else http://127.0.0.1:8020.
Only this PC or a private network address is accepted, and redirects are not followed.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

DEFAULT_URL = "http://127.0.0.1:8020"
DEFAULT_HELPER = "My assistant"
TEXT_CHARS = 8000
_ID = r"([0-9a-f]{6,40})"
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_TAILNET = ipaddress.ip_network("100.64.0.0/10")


class CrewError(Exception):
    """Something the person can read. ``status`` is what AirGPT answers with."""

    def __init__(self, message: str, status: int = 502, state: str = "") -> None:
        super().__init__(message)
        self.status, self.state = status, state


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


# No proxy: this address is on this PC or the private network, and must not leave it.
_open = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({})).open


def url() -> str:
    from settings import _parse_env

    raw = (os.environ.get("AIRGPT_CREW_URL") or _parse_env().get("AIRGPT_CREW_URL") or DEFAULT_URL).strip().rstrip("/")
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    near = host == "localhost" or host.endswith((".ts.net", ".local"))
    try:
        ip = ipaddress.ip_address(host)
        near = ip.is_loopback or (ip.is_private and not ip.is_unspecified and not ip.is_link_local) or ip in _TAILNET
    except ValueError:
        pass
    if parts.scheme not in ("http", "https") or not near or parts.username or parts.path or parts.query:
        raise CrewError("AIRGPT_CREW_URL must be an address on this PC or your private network, such as http://127.0.0.1:8020.", 400, "bad_url")
    return raw


def call(method: str, path: str, body: dict | None = None, timeout: float = 12.0) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url() + "/crew" + path, data=data, method=method, headers={"Accept": "application/json", "Content-Type": "application/json"})
    try:
        with _open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        try:
            said = json.loads(e.read().decode("utf-8")).get("detail")
        except Exception:
            said = None
        if e.code in (401, 403) and method == "GET":
            raise CrewError("This Crew asks people to sign in. AirGPT does not hold its password, so open Crew itself.", 409, "signin") from None
        words = said if isinstance(said, str) else f"Crew answered with an error ({e.code})."
        raise CrewError(words, e.code if 400 <= e.code < 500 else 502, "refused") from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise CrewError("Netie Crew is not running.", 503, "off") from None
    except ValueError:
        raise CrewError("Something else is answering on Crew's port.", 502, "not_crew") from None


def needs() -> int | None:
    """How many things in Crew stand still until this person answers: Crew's own count. None when it cannot say."""
    try:
        got = call("GET", "/suite", timeout=2.0)
    except CrewError:
        return None
    apps = got.get("apps") if isinstance(got, dict) else None
    n = next((a.get("needs") for a in apps if isinstance(a, dict) and a.get("id") == "crew"), None) if isinstance(apps, list) else None
    return n if type(n) is int and 0 <= n < 100_000 else None


# -- what the page asks for -------------------------------------------------------------------


def _on_this_pc(address: str) -> bool:
    host = (urlsplit(address).hostname or "").lower()
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def state() -> dict[str, Any]:
    """Can helpers work right now, and if not, the one thing to do about it. ``here``: Crew is on this PC."""
    try:
        here = url()
    except CrewError as e:
        return {"state": e.state, "message": str(e), "url": "", "here": False}
    out: dict[str, Any] = {"state": "ready", "message": "", "url": here, "here": _on_this_pc(here)}
    try:
        health = call("GET", "/health")
        if not isinstance(health, dict) or "chosen" not in health:
            raise CrewError("Something else is answering on Crew's port.", 502, "not_crew")
        try:
            call("GET", "/questions")
        except CrewError as e:
            if e.status == 404:
                raise CrewError("This Crew runs in its operator mode. Start it from the Apps page, or with CREW_AUDIENCE=customer.", 409, "operator") from None
            raise
        chosen = health.get("chosen") or {}
        # Crew's own status page says a model is ready when one is only configured. Jobs go
        # through OpenVault, so ask whether that is open too.
        armed = bool(chosen) and (chosen.get("path") == "direct" or bool(call("GET", "/freeroute").get("armed")))
        if not armed:
            out.update(state="no_model", message="Helpers have no AI model to work with. Open OpenVault and unlock it, or add a key in Crew.")
        out["schedules_on"] = bool(call("GET", "/bots/status").get("routines_on"))
    except CrewError as e:
        out.update(state=e.state or "off", message=str(e))
    return out


def _helper(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row.get(k) for k in ("id", "name", "job", "color", "last_message", "last_at", "busy", "now", "needs_you", "questions", "routines")}


#: Crew's states of a job that is still on somebody's desk. The ones that wait for the person come first.
_OPEN_JOBS = ("needs_you", "ready", "plan", "failed", "working", "checking", "planning", "waiting")
_JOB_PAGE = re.compile(r"[a-z]{2,20}/[A-Za-z0-9_-]{1,64}")
JOBS_SHOWN = 5


def _job(row: Any) -> dict[str, Any] | None:
    """One line of Crew's board: what it is, how far it is and which page of Crew it opens."""
    if not isinstance(row, dict) or row.get("state") not in _OPEN_JOBS:
        return None
    key, title, far = row.get("id"), row.get("title"), row.get("progress")
    if not (isinstance(key, str) and re.fullmatch(r"[\w-]{1,64}", key) and isinstance(title, str) and title.strip()):
        return None
    done, of = (far.get("done"), far.get("all")) if isinstance(far, dict) else (0, 0)
    if not (type(done) is int and type(of) is int and 0 <= done <= of < 100):
        done = of = 0
    said = {k: row[k][:200] if isinstance(row.get(k), str) else "" for k in ("now", "why")}
    page = row.get("open")
    return {"id": key, "title": title[:200], "state": row["state"], **said, "done": done, "of": of,
            "open": page if isinstance(page, str) and _JOB_PAGE.fullmatch(page) else "jobs"}


def jobs() -> dict[str, Any] | None:
    """The jobs that are not finished. None when this Crew has no board."""
    try:
        got = call("GET", "/jobs")
    except CrewError:
        return None
    rows = got.get("jobs") if isinstance(got, dict) else None
    if not isinstance(rows, list):
        return None
    shown = sorted((j for j in map(_job, rows) if j), key=lambda j: _OPEN_JOBS.index(j["state"]))
    return {"shown": shown[:JOBS_SHOWN], "all": len(rows), "needs_you": sum(j["state"] == "needs_you" for j in shown)}


def overview() -> dict[str, Any]:
    out = state()
    out.update(helpers=[], schedules=[], asks=[], questions=[], jobs=None)
    if out["state"] not in ("ready", "no_model"):
        return out
    rows = call("GET", "/bots")
    out["helpers"] = [_helper(r) for r in rows]
    names = {r["id"]: r["name"] for r in rows}
    timed = [r["id"] for r in rows if r.get("routines")]
    stuck = [r["id"] for r in rows if r.get("needs_you")]
    with ThreadPoolExecutor(max_workers=6) as pool:
        plans = pool.map(lambda i: (i, call("GET", f"/bots/{i}/routines")), timed)
        chats = pool.map(lambda i: (i, call("GET", f"/bots/{i}/chat")), stuck)
        board = pool.submit(jobs)
        out["schedules"] = [{**p, "helper_id": i, "helper": names[i]} for i, plan in plans for p in plan]
        out["asks"] = [{**a, "helper_id": i, "helper": names[i]} for i, chat in chats for a in chat.get("asks") or []]
        try:
            out["search"] = bool((call("GET", "/web/state").get("search") or {}).get("ready"))
        except CrewError:
            out["search"] = False
        out["jobs"] = board.result()
    out["schedules"].sort(key=lambda p: (not p["enabled"], p["next_run"] or ""))
    out["questions"] = [q for q in call("GET", "/questions") if q.get("space_id") in names and q.get("state") == "open"]
    return out


_ZH_DAY = {"一": "mon", "二": "tue", "三": "wed", "四": "thu", "五": "fri", "六": "sat", "日": "sun", "天": "sun"}
_ZH_NUM = {c: i for i, c in enumerate("零一二三四五六七八九十")} | {"十一": 11, "十二": 12, "两": 2}
_MS_DAY = {"isnin": "mon", "selasa": "tue", "rabu": "wed", "khamis": "thu", "jumaat": "fri", "sabtu": "sat", "ahad": "sun"}


def when(text: str) -> dict[str, Any] | None:
    """A repeating time in Chinese or Malay. Crew reads English well enough by itself."""
    t = str(text or "").strip()
    zh = re.search(r"(每天|每日|天天|每个?工作日|每个?(?:周|星期|礼拜)([一二三四五六日天]))", t)
    if zh:
        days = [_ZH_DAY[zh.group(2)]] if zh.group(2) else list(_DAYS[:5]) if "工作日" in zh.group(1) else []
        c = re.search(r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)?\s*(\d{1,2}|十[一二]?|[一二两三四五六七八九])\s*(?:[:：](\d{2})|[点點时時]\s*(半|(\d{1,2})分?)?)", t[zh.end():])
        if not c:
            return {"at": "09:00", "days": days}
        hour = int(c.group(2)) if c.group(2).isdigit() else _ZH_NUM[c.group(2)]
        if c.group(1) in ("下午", "傍晚", "晚上") and hour < 12:
            hour += 12
        minute = int(c.group(3) or c.group(5) or (30 if c.group(4) == "半" else 0))
        return {"at": f"{hour:02d}:{minute:02d}", "days": days} if hour < 24 and minute < 60 else None
    ms = re.search(r"\bsetiap\s+(hari\s+)?(" + "|".join(_MS_DAY) + r"|hari(?:\s+(?:bekerja|minggu))?|pagi|petang|malam)\b", t, re.I)
    if ms:
        word = ms.group(2).lower()
        days = [_MS_DAY[word]] if word in _MS_DAY else list(_DAYS[:5]) if "bekerja" in word else ["sun"] if "minggu" in word else []
        c = re.search(r"\b(?:pukul|jam)\s+(\d{1,2})(?:[.:](\d{2}))?\s*(pagi|tengah\s*hari|petang|malam)?", t, re.I)
        if not c:
            part = re.search(r"\b(petang|malam)\b", t[ms.start():], re.I)
            return {"at": {"petang": "17:00", "malam": "20:00"}[part.group(1).lower()] if part else "09:00", "days": days}
        hour, part = int(c.group(1)), (c.group(3) or "").lower()
        if part in ("petang", "malam") and hour < 12:
            hour += 12
        return {"at": f"{hour:02d}:{int(c.group(2) or 0):02d}", "days": days} if hour < 24 and int(c.group(2) or 0) < 60 else None
    return None


def _words(body: dict, key: str, what: str, limit: int = TEXT_CHARS, need: bool = True) -> str:
    v = body.get(key)
    v = v.strip() if isinstance(v, str) else ""
    if need and not v:
        raise CrewError(f"Please write {what}.", 400)
    if len(v) > limit:
        raise CrewError(f"That is too long. The limit here is {limit} characters.", 400)
    return v


def _plan(body: dict) -> dict[str, Any]:
    """One schedule, only the fields Crew takes. Crew checks the time, the days and the zone."""
    days = body.get("days")
    text = _words(body, "instruction", "what should be done", 4000)
    return {
        "name": _words(body, "name", "a name", 60, need=False) or " ".join(text.split())[:48].strip(),
        "instruction": text,
        "at": str(body.get("at") or ""),
        "days": [str(d) for d in days][:7] if isinstance(days, list) else [],
        "tz": str(body["tz"])[:64] if body.get("tz") else None,
    }


# Crew keeps time by day and hour. Other rhythms would quietly become "every day".
_NOT_BY_DAY = re.compile(
    r"\b(?:every|each)\s+(?:\d+\s+|few\s+|other\s+|half\s+)?(?:hours?|minutes?|mins?|months?|quarters?|years?)\b|\bevery\s+(?:other|\d+)\s+(?:days?|weeks?)\b"
    r"|\b(?:hourly|monthly|quarterly|yearly|fortnightly)\b|\bsetiap\s+(?:\d+\s+)?(?:jam|minit|bulan|tahun)\b|每(?:隔|个?小时|个?月|季|年|\d+\s*(?:分钟|小时|天))", re.I)
_TIME_WORDS = re.compile(
    # English
    r"\b(?:every|each)\s+(?:single\s+)?(?:(?:mon|tues|wednes|thurs|fri|satur|sun|week)?day|morning|evening|afternoon|night|week|weekend)s?(?:\s*(?:,|and|&)\s*(?:mon|tues|wednes|thurs|fri|satur|sun)days?)*(?:\s+(?:morning|evening|afternoon|night)s?)?"
    r"|\b(?:daily|weekly)\b(?=\s*(?:at\b|\d|,|$))"
    r"|\b(?:at|by|around)\s+\d{1,2}(?:[:.]\d{2}\s*(?:[ap]\.?m\b\.?)?|\s*[ap]\.?m\b\.?|(?=\s*(?:,|$)))|\b\d{1,2}(?:[:.]\d{2})?\s*[ap]m\b"
    # Malay
    r"|\bsetiap\s+(?:hari(?:\s+(?:bekerja|minggu))?|pagi|petang|malam|isnin|selasa|rabu|khamis|jumaat|sabtu|ahad)(?:\s+(?:pagi|petang|malam))?|\b(?:pukul|jam)\s+\d{1,2}(?:[.:]\d{2})?(?:\s*(?:pagi|tengah\s*hari|petang|malam))?"
    # Chinese
    r"|(?:每天|每日|天天|每个?工作日|每个?(?:周|星期|礼拜)[一二三四五六日天])(?:的?(?:凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)?\s*(?:\d{1,2}[:：]\d{2}|[\d一二两三四五六七八九十]{1,2}[点點时時]\s*(?:半|\d{1,2}分?)?)|的?(?:早上|上午|中午|下午|晚上))?", re.I)
_ONLINE = re.compile(r"https?://|\bwww\.|\b[a-z0-9-]+\.(?:com|org|net|io|ai|sg|my|cn|gov|edu)\b|\b(?:news|headlines?|internet|online|web(?:site|page)?s?|google|search|look\s+up|weather|stock\s+prices?|exchange\s+rates?|berita|laman|cuaca|cari)\b|新闻|上网|网上|网站|网页|搜索|天气|股价|汇率", re.I)


def task(text: str) -> str:
    """The work without its timetable: the clock is kept apart, and a run is told only what to do."""
    bare = re.sub(r"\s+", " ", _TIME_WORDS.sub(" ", text)).strip(" ,，、:：;.-")
    return bare[:1].upper() + bare[1:] if len(bare) > 3 else text.strip()


def _title(text: str, limit: int = 40) -> str:
    text = text.split("\n", 1)[0]
    return text if len(text) <= limit else (text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]).rstrip(" ,，.")


def propose(body: dict) -> dict[str, Any]:
    need = _words(body, "need", "what should be done", 2000)
    got = call("POST", "/bots/propose", {"need": need})
    plans, work = got.setdefault("routines", []), task(need)
    t, mine = when(need), next((r for r in plans if r.get("yours")), None)
    if t and mine is None:
        mine = {"yours": True}
        plans.insert(0, mine)
    if mine:
        # Crew misses Chinese times and reads "8 malam" as 08:00, so our reading wins there.
        mine.update({"name": _title(work), "instruction": work, **(t or {})})
    uses = got.get("uses") or []
    if not got.get("kind"):
        got["name"] = _title(work)
        # Crew leaves the internet out for "tell me the news", and such a helper can only say so.
        if _ONLINE.search(need) and "web" not in uses:
            uses.append("web")
    got["uses"] = uses
    got["note"] = "Schedules run on days of the week at one time. Please check the time and days below." if _NOT_BY_DAY.search(need) else ""
    return got


def create(body: dict) -> dict[str, Any]:
    plans = body.get("routines") if isinstance(body.get("routines"), list) else []
    return call("POST", "/bots", {
        "name": _words(body, "name", "a name", 60),
        "job": _words(body, "job", "the job", 4000, need=False),
        "kind": body.get("kind") or None,
        "uses": [str(u) for u in body["uses"]][:40] if isinstance(body.get("uses"), list) else None,
        "routines": [{**_plan(p), "enabled": True} for p in plans[:10] if isinstance(p, dict)],
    })


def hand(body: dict) -> dict[str, Any]:
    """Something from a chat goes to a helper: now, or on a schedule."""
    text = _words(body, "text", "what should be done", 4000)
    plan = _plan({**body["schedule"], "name": _title(task(text)), "instruction": task(text)}) if isinstance(body.get("schedule"), dict) else None
    rows = call("GET", "/bots")
    wanted = str(body.get("helper_id") or "")
    if wanted:
        helper = next((r for r in rows if r["id"] == wanted), None)
        if helper is None:
            raise CrewError("That helper is gone. Pick another one.", 404)
    else:
        helper = next((r for r in rows if r["name"] == DEFAULT_HELPER), None) or call("POST", "/bots", {"name": DEFAULT_HELPER, "job": "Help one person with their daily work. Short, clear answers."})
    if plan:
        made = call("POST", f"/bots/{helper['id']}/routines", plan)
        return {"helper": _helper(helper), "schedule": made}
    return {"helper": _helper(helper), **_say(helper["id"], text)}


def _say(helper_id: str, text: str) -> dict[str, Any]:
    got = call("POST", f"/spaces/{helper_id}/messages", {"text": text})
    if got.get("error"):
        raise CrewError(str(got["error"])[:300], 409)
    return {"run_id": got.get("run_id")}


def _answer(qid: str, body: dict) -> Any:
    picks = body.get("picks")
    return call("POST", f"/questions/{qid}/answer", {
        "picks": [str(p) for p in picks][:4] if isinstance(picks, list) else [],
        "other": _words(body, "other", "", 1000, need=False) or None, "skip": body.get("skip") is True})


def _yes_no(body: dict, key: str) -> bool:
    if not isinstance(body.get(key), bool):
        raise CrewError(f"{key} must be true or false.", 400)
    return body[key]


ROUTES: tuple[tuple[str, str, Any], ...] = (
    ("GET", r"", lambda b: overview()),
    ("GET", r"/state", lambda b: state()),
    ("GET", r"/kinds", lambda b: [{k: x.get(k) for k in ("id", "name", "starters", "uses", "routines")} for x in call("GET", "/bots/kinds")]),
    ("POST", r"/propose", propose),
    ("POST", r"/hand", hand),
    ("POST", r"/helpers", create),
    ("GET", rf"/helpers/{_ID}", lambda b, i: {**call("GET", f"/bots/{i}/chat"), "url": url()}),
    ("DELETE", rf"/helpers/{_ID}", lambda b, i: call("DELETE", f"/bots/{i}")),
    ("POST", rf"/helpers/{_ID}/say", lambda b, i: _say(i, _words(b, "text", "a message"))),
    ("POST", rf"/runs/{_ID}/stop", lambda b, i: call("POST", f"/runs/{i}/cancel", {})),
    ("POST", rf"/helpers/{_ID}/schedules", lambda b, i: call("POST", f"/bots/{i}/routines", _plan(b))),
    ("PATCH", rf"/helpers/{_ID}/schedules/{_ID}", lambda b, i, r: call("PATCH", f"/bots/{i}/routines/{r}", {"enabled": _yes_no(b, "enabled")})),
    ("DELETE", rf"/helpers/{_ID}/schedules/{_ID}", lambda b, i, r: call("DELETE", f"/bots/{i}/routines/{r}")),
    ("POST", rf"/helpers/{_ID}/schedules/{_ID}/run", lambda b, i, r: call("POST", f"/bots/{i}/routines/{r}/run", {})),
    ("POST", rf"/asks/{_ID}", lambda b, i: call("POST", f"/confirms/{i}", {"approved": _yes_no(b, "approved")})),
    ("POST", rf"/questions/{_ID}", lambda b, i: _answer(i, b)),
)


def handle(method: str, path: str, raw: bytes = b"") -> tuple[int, Any]:
    """One request under /api/crew. The caller has already checked that it comes from this PC."""
    rest = path[len("/api/crew"):].rstrip("/")
    for verb, pattern, run in ROUTES:
        m = re.fullmatch(pattern, rest) if verb == method else None
        if not m:
            continue
        try:
            body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return 400, {"ok": False, "error": "The request is not valid JSON."}
        try:
            return 200, run(body, *m.groups())
        except CrewError as e:
            return e.status, {"ok": False, "error": str(e), "state": e.state}
    return 404, {"ok": False, "error": "not found"}
