"""Optional blended rerank after RRF (feature-flagged).

Enable with AIRGPT_RERANK=1. Default off. A missing cross-encoder leaves
the RRF order unchanged (no model download is attempted by the bench).

When the flag is on and a scorer is available, only the first
``RERANK_WINDOW`` (64) candidates are scored. The published blend is

    sim = tk_weight * lexical_sim + vt_weight * model_sim

with tk_weight 0.3 and vt_weight 0.7. Model scores are rescaled onto
[0, 1] before the blend when they fall outside that range (raw logits
must not swamp the lexical term). The blended scores are then rescaled
the same way. A chunk the exact-term channel or the name channel ranked
first is pulled into the window if it would otherwise sit past it, and
is pinned into the returned prefix so the blend cannot drop it.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

_MODEL: Any | None = None
_LOAD_FAILED = False
_MODEL_NAME = os.environ.get("AIRGPT_RERANK_MODEL") or "BAAI/bge-reranker-v2-m3"

# RAGFlow's published hybrid weights (token 0.3, vector/model 0.7) and the
# fixed candidate window in dataset search (64).
TK_WEIGHT = 0.3
VT_WEIGHT = 0.7
RERANK_WINDOW = 64

_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_\-./]{1,}")
_STOP = frozenset(
    "the a an of for to in on and or is are was were be as at by from with that this it".split()
)

Scorer = Callable[[list[tuple[str, str]]], list[float]]


def rerank_enabled() -> bool:
    raw = (os.environ.get("AIRGPT_RERANK") or "0").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def model_files_present() -> bool:
    """True only when a local rerank directory is already on disk.

    Never imports sentence-transformers and never contacts a model hub.
    The default model name is not treated as present.
    """
    local = (os.environ.get("AIRGPT_RERANK_LOCAL") or "").strip()
    if not local:
        return False
    path = Path(local)
    if not path.is_dir():
        return False
    return (path / "config.json").is_file()


def _get_model() -> Any | None:
    global _MODEL, _LOAD_FAILED
    if _LOAD_FAILED:
        return None
    if _MODEL is not None:
        return _MODEL
    try:
        from sentence_transformers import CrossEncoder

        _MODEL = CrossEncoder(_MODEL_NAME)
        return _MODEL
    except Exception as exc:
        log.debug("reranker unavailable (%s); keeping RRF order", exc)
        _LOAD_FAILED = True
        return None


def _doc_text(hit: dict[str, Any]) -> str:
    text = str(hit.get("text") or hit.get("excerpt") or "").strip()
    if text:
        return text
    parts = [hit.get("heading"), hit.get("path"), hit.get("title")]
    return " ".join(str(p) for p in parts if p).strip()


def _hit_id(hit: dict[str, Any], index: int) -> str:
    if hit.get("doc_id") is not None and str(hit.get("doc_id")) != "":
        return str(hit.get("doc_id"))
    if hit.get("chunk_id") is not None and str(hit.get("chunk_id")) != "":
        return str(hit.get("chunk_id"))
    return f"#{index}"


def lexical_similarity(query: str, doc: str) -> float:
    """Share of the query's content tokens that appear in the document, in [0, 1]."""
    q = {t.lower() for t in _TOKEN.findall(query or "") if t.lower() not in _STOP}
    if not q:
        return 0.0
    d = {t.lower() for t in _TOKEN.findall(doc or "")}
    return len(q & d) / len(q)


def normalize_rerank_scores(scores: list[float]) -> list[float]:
    """Rescale onto [0, 1].

    Values already inside [0, 1] are kept (a calibrated score must not be
    collapsed). A spread under 1e-3 is clamped per element. Anything else
    is min-max mapped. Empty input is returned as a new empty list.
    """
    if not scores:
        return []
    vals = [float(s) for s in scores]
    lo = min(vals)
    hi = max(vals)
    if lo >= 0.0 and hi <= 1.0:
        return vals
    span = hi - lo
    if span < 1e-3:
        out: list[float] = []
        for s in vals:
            if s < 0.0:
                out.append(0.0)
            elif s > 1.0:
                out.append(1.0)
            else:
                out.append(s)
        return out
    inv = 1.0 / span
    return [(s - lo) * inv for s in vals]


def blend_scores(
    lexical: list[float],
    model: list[float],
    *,
    tk_weight: float = TK_WEIGHT,
    vt_weight: float = VT_WEIGHT,
) -> list[float]:
    """``tk * lexical + vt * model``, then normalize.

    Model scores are normalized onto [0, 1] first when they are not already
    on that scale, so a raw logit cannot erase the lexical term. The blend
    itself is normalized again (a no-op when every blend value is in [0, 1]).
    """
    n = min(len(lexical), len(model))
    if n == 0:
        return []
    model_n = normalize_rerank_scores([float(x) for x in model[:n]])
    mixed = [
        float(tk_weight) * float(lexical[i]) + float(vt_weight) * model_n[i]
        for i in range(n)
    ]
    return normalize_rerank_scores(mixed)


def _protected_ids(hits: list[dict[str, Any]], protect_doc_ids: Any) -> set[str]:
    ids: set[str] = set()
    for raw in protect_doc_ids or []:
        if raw is not None and str(raw) != "":
            ids.add(str(raw))
    for i, hit in enumerate(hits):
        if hit.get("exact_rank") == 1 or hit.get("name_rank") == 1:
            ids.add(_hit_id(hit, i))
    return ids


def _pull_protected(
    window: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    protected: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Move protected tail hits into the window so the scorer can see them.

    An unprotected window slot is swapped back onto the tail. The window
    grows only when every slot is itself protected.
    """
    if not protected or not tail:
        return window, tail
    have = {_hit_id(h, i) for i, h in enumerate(window)}
    incoming: list[dict[str, Any]] = []
    for i, h in enumerate(tail):
        hid = _hit_id(h, RERANK_WINDOW + i)
        if hid in protected and hid not in have:
            incoming.append(h)
            have.add(hid)
    if not incoming:
        return window, tail
    incoming_set = {id(h) for h in incoming}
    tail = [h for h in tail if id(h) not in incoming_set]
    for h in incoming:
        swap_at = None
        for i in range(len(window) - 1, -1, -1):
            if _hit_id(window[i], i) not in protected:
                swap_at = i
                break
        if swap_at is None:
            window.append(h)
        else:
            displaced = window[swap_at]
            window[swap_at] = h
            tail.insert(0, displaced)
    return window, tail


def _pin_protected(
    ranked: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    protected: set[str],
    top_n: int | None,
) -> list[dict[str, Any]]:
    """Return the reranked window, then the untouched tail, without dropping a protected hit."""
    merged = list(ranked) + list(tail)
    if top_n is None:
        chosen = merged
    else:
        chosen = merged[: max(0, int(top_n))]
    chosen_ids = {_hit_id(h, i) for i, h in enumerate(chosen)}
    for h in ranked:
        hid = _hit_id(h, 0)
        if hid in protected and hid not in chosen_ids:
            chosen.insert(0, h)
            chosen_ids.add(hid)
    if top_n is not None:
        limit = max(0, int(top_n))
        while len(chosen) > limit:
            drop_at = None
            for i in range(len(chosen) - 1, -1, -1):
                if _hit_id(chosen[i], i) not in protected:
                    drop_at = i
                    break
            if drop_at is None:
                break
            del chosen[drop_at]
    return chosen


def _predict(model: Any, pairs: list[tuple[str, str]]) -> list[float]:
    if hasattr(model, "predict"):
        raw = model.predict(pairs, show_progress_bar=False)
    else:
        raw = model(pairs)
    return [float(x) for x in list(raw)]


def _mark_unranked(hits: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    out = list(hits)
    for h in out:
        h.setdefault("rerank_score", 0.0)
        h["reranked"] = False
    return out[:n]


def rerank_hits(
    query: str,
    hits: list[dict[str, Any]],
    *,
    top_n: int | None = None,
    protect_doc_ids: Any = None,
    scorer: Scorer | None = None,
) -> list[dict[str, Any]]:
    """Rerank chunk hit dicts.

    Flag off: the input list, same order, same dicts, ``top_n`` ignored.
    Flag on and no scorer: the RRF prefix of length ``top_n`` (the whole
    list when ``top_n`` is omitted), marked ``reranked`` false.
    Flag on with a scorer: blended order of the 64-candidate window.
    """
    if not hits or not rerank_enabled():
        return list(hits)

    n = int(top_n) if top_n is not None else len(hits)
    protected = _protected_ids(hits, protect_doc_ids)
    model = scorer if scorer is not None else _get_model()
    if model is None:
        return _mark_unranked(hits, n)

    window = list(hits[:RERANK_WINDOW])
    tail = list(hits[RERANK_WINDOW:])
    window, tail = _pull_protected(window, tail, protected)
    pairs = [(query, _doc_text(h) or " ") for h in window]
    try:
        raw_scores = _predict(model, pairs)
    except Exception as exc:
        log.debug("rerank predict failed (%s)", exc)
        return _mark_unranked(hits, n)
    if len(raw_scores) != len(window):
        log.debug("rerank predict length %s != window %s", len(raw_scores), len(window))
        return _mark_unranked(hits, n)

    lexical = [lexical_similarity(query, _doc_text(h)) for h in window]
    model_n = normalize_rerank_scores(raw_scores)
    blended = blend_scores(lexical, raw_scores)
    order = sorted(range(len(window)), key=lambda i: (-blended[i], i))
    ranked: list[dict[str, Any]] = []
    for i in order:
        row = dict(window[i])
        row["rerank_score"] = float(blended[i])
        row["lexical_sim"] = float(lexical[i])
        row["model_sim"] = float(model_n[i])
        row["score"] = float(blended[i])
        row["reranked"] = True
        ranked.append(row)
    tail_rows: list[dict[str, Any]] = []
    for h in tail:
        row = dict(h)
        row["reranked"] = False
        tail_rows.append(row)
    return _pin_protected(ranked, tail_rows, protected, top_n)


def measure_payload() -> dict[str, Any]:
    """Honest rerank measurement. Does not load or download a model.

    ``quality_gain`` stays null. This payload must not be read as a win.
    """
    present = model_files_present()
    if present:
        note = (
            "A local rerank directory is on disk (AIRGPT_RERANK_LOCAL). "
            "This harness did not load it and did not compare with and without rerank. "
            "No quality gain is claimed."
        )
    else:
        note = (
            "The cross-encoder is absent. It was not loaded and was not downloaded. "
            "No with/without quality comparison was run. No quality gain is claimed."
        )
    return {
        "bench": "rerank_blend",
        "model_present": present,
        "window": RERANK_WINDOW,
        "tk_weight": TK_WEIGHT,
        "vt_weight": VT_WEIGHT,
        "quality_gain": None,
        "claimed_gain": False,
        "compared": False,
        "p95_ms": None,
        "note": note,
    }


__all__ = [
    "RERANK_WINDOW",
    "TK_WEIGHT",
    "VT_WEIGHT",
    "blend_scores",
    "lexical_similarity",
    "measure_payload",
    "model_files_present",
    "normalize_rerank_scores",
    "rerank_enabled",
    "rerank_hits",
]
