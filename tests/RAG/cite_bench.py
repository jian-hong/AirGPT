"""Sentence-citation bench. No model call and no network.

Synthetic answers, not the paraphrase pack: each case is a sentence, the
chunks it cites, and the value it states. A kept marker must point at a
chunk that contains that value. Cosine runs only when this file passes an
in-process embedder; those passes are counted separately and are not
reported for the lexical cases.

    python tests/RAG/cite_bench.py
    python tests/RAG/cite_bench.py --out /tmp/cite_bench.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rag.cite_ground import ground  # noqa: E402


def _same(texts: list[str]) -> list[list[float]]:
    """Every text gets the same vector, so the cosine this process computes is 1."""
    return [[1.0, 0.0] for _ in texts]


def _orthogonal(texts: list[str]) -> list[list[float]]:
    rows = []
    for i, _text in enumerate(texts):
        vec = [0.0] * len(texts)
        vec[i] = 1.0
        rows.append(vec)
    return rows


def cases() -> list[dict]:
    gold_chunk = {"path": "policy.txt", "heading": "Retention", "text": "The retention period for the Halvorsen account is ZQ-4471."}
    other_chunk = {"path": "fees.txt", "heading": "Fees", "text": "The support tier for the Halvorsen account is SP-306005."}
    return [
        {
            "id": "gold_lexical",
            "answer": "The retention period for the Halvorsen account is ZQ-4471 [1].",
            "chunks": [gold_chunk, other_chunk],
            "gold": "ZQ-4471",
            "gold_in_corpus": True,
        },
        {
            "id": "wrong_chunk_lexical",
            "answer": "The fee is 99 [1].",
            "chunks": [gold_chunk],
            "gold": "99",
            "gold_in_corpus": False,
        },
        {
            "id": "cosine_same_text",
            "answer": "Desk inventory is 14 [1].",
            "chunks": [{"path": "desks.md", "heading": "Count", "text": "Desk inventory is 14."}],
            "gold": "14",
            "gold_in_corpus": True,
            "embed": "same",
        },
        {
            "id": "cosine_orthogonal",
            "answer": "Desk inventory is 14 [1].",
            "chunks": [{"path": "desks.md", "heading": "Count", "text": "Desk inventory is 14."}],
            "gold": "14",
            # Orthogonal vectors are a measured reject, not a miss against the lexical gold rate.
            "gold_in_corpus": False,
            "embed": "orthogonal",
        },
    ]


def _embed_for(kind: str | None):
    if kind == "same":
        return _same
    if kind == "orthogonal":
        return _orthogonal
    return None


def run() -> dict:
    """Score the synthetic pack. ``bad_citations`` counts kept markers whose chunk lacks the gold value."""
    rows = []
    bad = 0
    gold_supported = 0
    gold_cited_ok = 0
    for case in cases():
        embed = _embed_for(case.get("embed"))
        result = ground(case["answer"], case["chunks"], embed=embed, allow_cortex=False)
        kept = list(result["kept_indexes"])
        missed = []
        for n in kept:
            text = str(case["chunks"][n - 1].get("text") or "")
            if case["gold"] not in text:
                missed.append(n)
        bad += len(missed)
        if case["gold_in_corpus"]:
            gold_supported += 1
            if any(case["gold"] in str(case["chunks"][n - 1].get("text") or "") for n in kept):
                gold_cited_ok += 1
        cosine_measured = bool(result["cosine_measured"])
        if result["scorer"] == "cosine" and not cosine_measured:
            bad += 1  # a cosine label without a measured cosine is a failed case
        rows.append({
            "id": case["id"],
            "scorer": result["scorer"],
            "embedder": result["embedder"],
            "cosine_measured": cosine_measured,
            "kept_indexes": kept,
            "unsupported": "unsupported" in result["answer"],
            "gold": case["gold"],
            "gold_in_corpus": case["gold_in_corpus"],
            "bad_markers": missed,
            "network": False,
            "model_call": False,
        })
    return {
        "bench": "cite_bench",
        "model_call": False,
        "network": False,
        "bad_citations": bad,
        "gold_supported": gold_supported,
        "gold_cited_ok": gold_cited_ok,
        "cosine_measured_cases": sum(1 for r in rows if r["cosine_measured"]),
        "cosine_unmeasured_passes": sum(
            1 for r in rows if r["scorer"] == "cosine" and not r["cosine_measured"]
        ),
        "cases": rows,
        "note": (
            "Synthetic sentences only. No model was called and no network was used. "
            "cosine_measured is true only for cases whose vectors were dotted in this process. "
            "Lexical cases are not reported as cosine."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Citation grounding bench (no model, no network).")
    parser.add_argument("--out", default="", help="Write the JSON here. Does not touch results/*_latest.json.")
    args = parser.parse_args(argv)
    payload = run()
    text = json.dumps(payload, indent=2)
    if args.out:
        dest = Path(args.out)
        if dest.name.endswith("_latest.json"):
            print("refusing to write a *_latest.json; that name is reserved for the CI benches", file=sys.stderr)
            return 2
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text + "\n", encoding="utf-8")
    print(text)
    if payload["bad_citations"] or payload["cosine_unmeasured_passes"]:
        return 1
    if payload["gold_supported"] and payload["gold_cited_ok"] < payload["gold_supported"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
