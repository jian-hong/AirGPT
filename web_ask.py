"""Web search for a chat turn: only when asked, with the exact words shown.

Nothing here runs unless the caller passes the person's own switch or button press.
`clean_query` is what will be sent, and it is shown to the person before `run` sends it.
"""
from __future__ import annotations

import datetime as dt
import re

QUERY_MAX = 160

_MARKERS = re.compile(r"\[/?(?:USER_QUESTION_(?:START|END)|SECURITY_NOTE:[^\]]*|Skill:[^\]]*)\]", re.I)
_LEAD = re.compile(
    r"^\s*(?:(?:hi|hello|hey|ok|okay|please|pls|kindly)[,!\s]+)*"
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:(?:please\s+)?(?:search|look)\s+(?:(?:on|in)\s+)?(?:the\s+)?(?:web|internet|online)\s*(?:for|about|to\s+find)?\s+)?", re.I)
# A document number such as INV-204, PO 88123 or SO/2026/0041 means something only to its owner.
_DOC_NO = re.compile(
    r"\b(?:(?:inv|invoice|po|so|do|qt|quo|quotation|order|ref|receipt|grn|dn|cn|bill|acc|acct|account)s?\s*"
    r"(?:no\.?|number|#)?\s*[:#/\-]?\s*)(?=[A-Z0-9/\-]*\d)[A-Z0-9][A-Z0-9/\-]{1,}\b", re.I)
_CODE = re.compile(r"\b[A-Z]{2,5}[-/]\d[\dA-Z/\-]*\b|\b\d{7,}\b")
_MONEY = re.compile(r"(?:\b(?:RM|MYR|SGD|USD|CNY|RMB)|S\$|US\$|A\$|HK\$|[$\u20ac\u00a3\u00a5])\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|m|mil|million|thousand)\b)?", re.I)


def clean_query(text: str) -> str:
    """The words that go to the search engine: no internal markers, no personal numbers."""
    q = _MARKERS.sub(" ", text or "")
    q = re.sub(r"https?://\S+", " ", q)
    try:
        import pii_guard

        q, _found = pii_guard.redact(q)
        q = re.sub(r"[\[<{]{1,2}[A-Z_]+(?:[_:#]?\d+)?[\]>}]{1,2}", " ", q)
    except Exception:
        q = re.sub(r"\b[\w.%+-]+@[\w.-]+\.\w{2,}\b", " ", q)
    private = bool(_DOC_NO.search(q))
    q = _CODE.sub(" ", _DOC_NO.sub(" ", q))
    if private:  # an amount beside a document number is that document's amount
        q = _MONEY.sub(" ", q)
    q = _LEAD.sub("", q)
    q = re.sub(r"\s+([,.;:?!])", r"\1", re.sub(r"\s+", " ", q))
    q = re.sub(r"(?:[,;:]\s*)+(?=[,;:.?!]|$)", "", q).strip(" ,;:-")
    if len(q) > QUERY_MAX:
        q = q[:QUERY_MAX].rsplit(" ", 1)[0]
    return q


def exact(text: str) -> str:
    """Words the person typed or accepted for the search, sent as they are."""
    return re.sub(r"\s+", " ", _MARKERS.sub(" ", text or "")).strip()[:QUERY_MAX]


def run(query: str, *, max_results: int = 6) -> dict:
    """{"query", "ok", "error", "read_at", "results": [{title, url, snippet}]}. Never raises."""
    out = {"query": query, "ok": False, "error": "", "read_at": dt.date.today().isoformat(), "results": []}
    if not query:
        out["error"] = "there was nothing left to search for once private details were taken out"
        return out
    try:
        from rag import websearch

        got = websearch.search_web(query, max_results=max_results)
    except Exception as e:
        got = {"ok": False, "error": str(e)[:160]}
    if not got.get("ok"):
        out["error"] = "the search engine could not be reached" if "fetch failed" in str(got.get("error")) else str(got.get("error") or "no results")[:160]
        return out
    seen = set()
    for r in got.get("results") or []:
        url = str(r.get("url") or "")
        if not re.match(r"https?://[^\s/]+", url) or url in seen:
            continue
        seen.add(url)
        out["results"].append({"title": str(r.get("title") or url)[:200], "url": url, "snippet": str(r.get("snippet") or "")[:400]})
    out["ok"] = bool(out["results"])
    if not out["ok"]:
        out["error"] = "no results"
    return out
