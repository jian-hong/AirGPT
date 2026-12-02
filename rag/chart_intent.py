"""Propose a chart from a question. Pure: no model call and no re-prompt loop.

A top-N ranking is a bar chart. A pie of that ranking hides the order, so a pie
is never proposed for it. Nothing is drawn until confirm is true.
"""
from __future__ import annotations

import re

_TOP = re.compile(r"\btop\s+(\d+)\b", re.IGNORECASE)
_BY = re.compile(r"\bby\s+([A-Za-z][A-Za-z0-9_]*)", re.IGNORECASE)
_MEASURE = re.compile(
    r"\btop\s+\d+\s+(?:(?:of|the|a|an)\s+)*([A-Za-z][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_SKIP = {"of", "the", "a", "an", "by", "in", "for", "from", "chart", "pie", "bar", "graph"}


def _clean_columns(columns) -> list[str]:
    named: list[str] = []
    seen: set[str] = set()
    for raw in columns or []:
        name = str(raw).strip()
        key = name.lower()
        if not name or key in seen or key in _SKIP:
            continue
        seen.add(key)
        named.append(name)
    return named


def _named_from_question(question: str) -> list[str]:
    named: list[str] = []
    by = _BY.search(question)
    if by and by.group(1).lower() not in _SKIP:
        named.append(by.group(1))
    measure = _MEASURE.search(question)
    if measure and measure.group(1).lower() not in _SKIP:
        word = measure.group(1)
        if word.lower() not in {n.lower() for n in named}:
            named.append(word)
    return named


def propose(question: str, columns: list | None = None, *, confirm: bool = False) -> dict:
    """Return a chart proposal. `draw` stays empty until confirm is true.

    "top 5 sales" names the sales column and proposes a bar chart. Confirming
    records that bar. It does not call a model and it does not draw a pie.
    """
    q = " ".join(str(question or "").split())
    given = _clean_columns(columns)
    named = given or _named_from_question(q)
    top = _TOP.search(q)
    ranking = top is not None
    chart = "bar" if ranking else None
    reason = "A pie of a top-5 ranking hides the order." if ranking else ""
    draw = None
    if confirm and chart and named:
        draw = {
            "type": "bar",
            "columns": list(named),
            "limit": int(top.group(1)) if top else None,
        }
    return {
        "ok": True,
        "question": q,
        "chart": chart,
        "columns": named,
        "reason": reason,
        "confirm": bool(confirm),
        "draw": draw,
    }
