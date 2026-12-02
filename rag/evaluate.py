"""Offline mode benchmark — score each depth tier per task type.

Seed for adaptive routing: run a golden set against basic/high/max on the same
space and report recall@k / MRR / rounds / latency per task type, plus a
per-task recommendation. Deterministic (extractive path, no LLM required).
"""
from __future__ import annotations

import time

import random
import re
from pathlib import Path

from rag import answer, sira, store


def _score_query(space_id: int, query: str, expect_path: str, depth: str, k: int) -> dict:
    t0 = time.perf_counter()
    # Scoring measures RETRIEVAL quality (recall@k / MRR over citations) — generation
    # is irrelevant here, so skip the LLM: deterministic and dramatically faster.
    res = answer.answer(space_id, query, depth=depth, use_llm=False)
    ms = (time.perf_counter() - t0) * 1000.0
    rank = 0
    if res.get("ok") and expect_path:
        for i, c in enumerate((res.get("citations") or [])[:k], start=1):
            if expect_path in str(c.get("path") or ""):
                rank = i
                break
    return {
        "hit": 1 if rank else 0,
        "rank": rank,
        "k": k,
        "rr": (1.0 / rank) if rank else 0.0,
        "rounds": int(res.get("rounds") or 1),
        "coverage": float(res.get("coverage") or 0.0),
        "ms": ms,
    }


def _aggregate(rows: list[dict]) -> dict:
    n = max(1, len(rows))
    out = {
        "n": len(rows),
        # Kept under its old name so existing callers and the saved benchmark JSON
        # keep working, but it is success@k: the share of queries where the ONE
        # expected path appeared in the top k. With a single relevant document the
        # two are arithmetically identical, so the number was never wrong - only
        # the name, which stopped being harmless once precision-recall was asked
        # for by name. `success_at_k` below is the same value, correctly labelled.
        "recall_at_k": round(sum(r["hit"] for r in rows) / n, 3),
        "mrr": round(sum(r["rr"] for r in rows) / n, 3),
        "avg_rounds": round(sum(r["rounds"] for r in rows) / n, 2),
        "avg_coverage": round(sum(r["coverage"] for r in rows) / n, 3),
        "avg_ms": round(sum(r["ms"] for r in rows) / n, 1),
    }
    try:
        from rag import metrics as _metrics

        # Each query has exactly one relevant path and we know the rank it landed
        # at, which is enough to reconstruct the ranking these metrics need.
        scored = []
        for r in rows:
            k = int(r.get("k") or 5)
            rank = int(r.get("rank") or 0)
            ranked = [f"d{i}" for i in range(1, k + 1)]
            relevant = {f"d{rank}"} if rank else {"d_missed"}
            scored.append(_metrics.score_query(ranked, relevant, ks=(1, min(3, k), k)))
        agg = _metrics.aggregate(scored, ks=(1, min(3, k), k))
        out["retrieval"] = agg
        # Same rounding as its siblings above: success_at_k IS recall_at_k, and
        # printing 0.6667 beside 0.667 invites a reader to hunt for a difference
        # that is not there.
        out["success_at_k"] = round(float(agg.get(f"success@{k}", out["recall_at_k"])), 3)
        out["map"] = round(float(agg.get("map") or 0.0), 3)
    except Exception as exc:  # never let a reporting extra break a benchmark
        out["retrieval_error"] = f"{type(exc).__name__}: {exc}"[:160]
    return out


def benchmark_modes(
    space_id: int,
    golden: list[dict],
    *,
    depths: tuple[str, ...] = ("basic", "high", "max"),
    k: int = 5,
) -> dict:
    """golden: [{query, expect_path, task_type}] → per-depth × per-task metrics."""
    space = store.get_space(space_id)
    if not space:
        return {"ok": False, "error": "space not found"}
    if not golden:
        return {"ok": False, "error": "golden set required"}

    results: dict[str, dict] = {}
    for depth in depths:
        d = str(depth).lower()
        if d not in ("basic", "high", "max", "manual"):
            continue
        all_rows: list[dict] = []
        per_task: dict[str, list[dict]] = {}
        for g in golden[:50]:
            query = str(g.get("query") or "").strip()
            if not query:
                continue
            row = _score_query(space_id, query, str(g.get("expect_path") or ""), d, k)
            task = str(g.get("task_type") or "general")
            per_task.setdefault(task, []).append(row)
            all_rows.append(row)
        results[d] = {
            "overall": _aggregate(all_rows),
            "tasks": {task: _aggregate(rows) for task, rows in per_task.items()},
        }

    # Recommendation per task: best recall, tie-broken by MRR then latency.
    tasks: set[str] = set()
    for r in results.values():
        tasks.update(r["tasks"].keys())
    recommend: dict[str, str] = {}
    for task in tasks:
        ranked = sorted(
            results.items(),
            key=lambda kv: (
                -kv[1]["tasks"].get(task, {}).get("recall_at_k", 0.0),
                -kv[1]["tasks"].get(task, {}).get("mrr", 0.0),
                kv[1]["tasks"].get(task, {}).get("avg_ms", 1e9),
            ),
        )
        if ranked:
            recommend[task] = ranked[0][0]

    store.update_space_settings(
        space_id,
        config={
            "adaptive_recommend": recommend,
            "adaptive_benchmark_at": time.time(),
        },
    )
    return {
        "ok": True,
        "space_id": int(space_id),
        "k": int(k),
        "depths": [d for d in results],
        "results": results,
        "recommend": recommend,
    }


_STOP = {
    "the", "and", "for", "that", "this", "with", "from", "into", "are", "was", "were",
    "you", "your", "our", "has", "have", "not", "but", "all", "can", "will", "use",
    "used", "using", "how", "what", "when", "which", "where", "they", "them", "its",
}


def _task_type(path: str) -> str:
    p = (path or "").lower()
    if re.search(r"\.(py|js|ts|tsx|jsx|go|rs|java|c|h|cpp|hpp|sql|sh|ps1)$", p):
        return "code_find"
    if "chat_" in p:
        return "chat_recall"
    if "url_" in p:
        return "web_fact"
    return "doc_fact"


def autogenerate_golden(space_id: int, *, n: int = 12, seed: int = 7, hard: bool = False) -> list[dict]:
    """Build test cases from the corpus itself, expecting the source file.

    difficulty:
    - easy (default): query = heading + the chunk's rarest/most distinctive tokens
      → trivially matched by FTS/file-level search. Good smoke, saturates fast.
    - hard: DROP the heading (file-level search would trivially match it) and use
      MID-frequency body tokens (present in the target but also elsewhere), so the
      retriever must *rank* on distributed signal rather than a single rare hit.
      This is where a weak embedder / diluted fusion actually shows up.

    No LLM — deterministic, so scoring is reproducible.
    """
    store.init()
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT id, text, path, heading FROM chunks WHERE space_id=? AND kind='child' "
            "AND length(text) > 40 LIMIT 1500",
            (int(space_id),),
        ).fetchall()
    if not rows:
        return []

    # Corpus document-frequency over chunks — the difficulty lever.
    df: dict[str, int] = {}
    for r in rows:
        for t in set(sira.tokenize(str(r["text"] or ""))):
            df[t] = df.get(t, 0) + 1
    ndocs = len(rows)
    hi_ceiling = max(2, int(ndocs * 0.4))

    rng = random.Random(seed)
    by_file: dict[str, list] = {}
    for r in rows:
        by_file.setdefault(str(r["path"] or ""), []).append(r)
    picks = [rng.choice(v) for v in by_file.values()]
    rng.shuffle(picks)
    extras = [r for r in rows if r not in picks]
    rng.shuffle(extras)
    picks = (picks + extras)[: max(1, n)]

    golden: list[dict] = []
    for r in picks:
        text = str(r["text"] or "")
        heading = str(r["heading"] or "").strip()
        toks = [t for t in dict.fromkeys(sira.tokenize(text)) if len(t) >= 4 and t not in _STOP]
        if hard:
            band = [t for t in toks if 2 <= df.get(t, 0) <= hi_ceiling]
            salient = band[:6] or toks[:6]
            include_heading = False
        else:
            salient = toks[:6]
            include_heading = bool(heading and len(heading) < 60)
        if not salient:
            continue
        q = ((heading + " ") if include_heading else "") + " ".join(salient[:5])
        golden.append({
            "query": q.strip()[:160],
            "expect_path": Path(str(r["path"] or "")).name,
            "task_type": _task_type(str(r["path"] or "")),
        })
    return golden


def self_score(space_id: int, *, n: int = 12, k: int = 5, depths=("basic", "high", "max"), hard: bool = False) -> dict:
    """Auto-generate test cases from the corpus and score retrieval per mode.

    Returns per-mode metrics, per-task recommendation, and a headline recall so
    the UI can show "retrieval quality" and flag whether the RAG is world-class.
    Pass hard=True for adversarial mid-frequency queries (real discrimination).
    """
    space = store.get_space(space_id)
    if not space:
        return {"ok": False, "error": "space not found"}
    golden = autogenerate_golden(space_id, n=n, hard=hard)
    if not golden:
        return {"ok": False, "error": "no chunks to score — build the index first"}
    bench = benchmark_modes(space_id, golden, depths=tuple(depths), k=k)
    if not bench.get("ok"):
        return bench
    bench["difficulty"] = "hard" if hard else "easy"
    best = max(
        ((d, r["overall"]["recall_at_k"]) for d, r in bench["results"].items()),
        key=lambda kv: kv[1],
        default=("high", 0.0),
    )
    bench["golden_size"] = len(golden)
    bench["headline"] = {"best_mode": best[0], "best_recall_at_k": best[1]}
    bench["sample_cases"] = golden[:5]
    return bench


def _bare_token(tok: str) -> str:
    return (tok or "").strip(".,;:!?\"'()[]")


def _question_is_chunk_words(query: str, chunk_text: str) -> bool:
    """True when every content word of the question already sits in the chunk.

    Questions built from the chunk's own words score the same under every
    setting, so a tuner that picks among them is guessing. A trailing period
    is not a different word: the tokenizer keeps it on the token.
    """
    toks = []
    for t in sira.tokenize(query or ""):
        t = _bare_token(t)
        if len(t) >= 4 and t not in _STOP:
            toks.append(t)
    if not toks:
        return True
    have = {_bare_token(t) for t in sira.tokenize(chunk_text or "")}
    return all(t in have for t in toks)


def _chunk_text_for(space_id: int, expect_path: str) -> str:
    if not expect_path:
        return ""
    store.init()
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT text FROM chunks WHERE space_id=? AND kind='child' AND path LIKE ?",
            (int(space_id), f"%{expect_path}"),
        ).fetchall()
    return "\n".join(str(r["text"] or "") for r in rows)


def _tune_score(space_id: int, questions: list[dict], *, depth: str, weight: float | None, k: int) -> dict:
    from rag import retrieve

    orig = retrieve.dense_weight
    if weight is not None:
        frozen = float(weight)
        retrieve.dense_weight = lambda: frozen
    hits = 0
    rr = 0.0
    try:
        for q in questions:
            res = retrieve.search(space_id, str(q.get("query") or ""), depth=depth, top_k=k)
            rank = 0
            expect = str(q.get("expect_path") or "")
            for i, h in enumerate((res.get("hits") or [])[:k], start=1):
                if expect and expect in str(h.get("path") or ""):
                    rank = i
                    break
            if rank:
                hits += 1
                rr += 1.0 / rank
    finally:
        retrieve.dense_weight = orig
    n = max(1, len(questions))
    return {"hits": hits, "mrr": round(rr / n, 3), "n": len(questions)}


def _pick_best(scores: dict, prefer):
    def key(item):
        name, sc = item
        return (sc["hits"], sc["mrr"], 1 if name == prefer else 0)

    return max(scores.items(), key=key)[0]


def tune_retrieval(space_id: int, questions: list[dict] | None, *, knob: str = "depth", k: int = 5) -> dict:
    """Pick a fusion weight or a depth from reworded questions.

    The caller passes the questions. When every question is the space's own
    chunk text, no winner is picked: those settings cannot be told apart.
    The chosen weight is returned to the caller. It is not written back into
    retrieve.py.
    """
    knob = str(knob or "depth").lower()
    if knob not in ("depth", "fusion_weight"):
        knob = "depth"
    rows = [q for q in (questions or []) if str((q or {}).get("query") or "").strip()]
    if not rows:
        return {"ok": False, "picked": None, "knob": knob, "reason": "settings cannot be told apart"}
    reworded: list[dict] = []
    for q in rows:
        chunk = str(q.get("chunk_text") or "")
        if not chunk:
            chunk = _chunk_text_for(space_id, str(q.get("expect_path") or ""))
        if _question_is_chunk_words(str(q.get("query") or ""), chunk):
            continue
        reworded.append(q)
    if not reworded:
        return {"ok": False, "picked": None, "knob": knob, "reason": "settings cannot be told apart"}
    if len(reworded) >= 4:
        cut = len(reworded) // 2
        train, held = reworded[:cut], reworded[cut:]
    else:
        train, held = reworded, []
    if knob == "depth":
        candidates = ("basic", "high", "max")
        scores = {c: _tune_score(space_id, train, depth=c, weight=None, k=k) for c in candidates}
        picked = _pick_best(scores, "high")
    else:
        candidates = (0.25, 0.6, 1.0)
        scores = {c: _tune_score(space_id, train, depth="basic", weight=c, k=k) for c in candidates}
        picked = _pick_best(scores, 0.6)
    held_score = None
    if held:
        if knob == "depth":
            held_score = _tune_score(space_id, held, depth=str(picked), weight=None, k=k)
        else:
            held_score = _tune_score(space_id, held, depth="basic", weight=float(picked), k=k)
    return {
        "ok": True,
        "picked": picked,
        "knob": knob,
        "scores": {str(c): scores[c] for c in candidates},
        "held_out": held_score,
        "n_train": len(train),
        "n_held_out": len(held),
    }
