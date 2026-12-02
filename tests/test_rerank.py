"""Blended rerank: flag off keeps RRF order, the window is 64, exact-term rank 1 is not dropped."""
from __future__ import annotations

import rag.rerank as rerank


def _hits(n: int, text: str = "noise") -> list[dict]:
    return [{"doc_id": str(i), "text": f"{text}-{i}", "score": float(n - i)} for i in range(n)]


def test_flag_off_keeps_order_and_scores(monkeypatch):
    monkeypatch.setenv("AIRGPT_RERANK", "0")
    hits = _hits(5)
    called = {"n": 0}

    def scorer(pairs):
        called["n"] += 1
        return [1.0] * len(pairs)

    out = rerank.rerank_hits("Halvorsen retention", hits, top_n=1, protect_doc_ids=["4"], scorer=scorer)
    assert called["n"] == 0
    assert [h["doc_id"] for h in out] == ["0", "1", "2", "3", "4"]
    assert [h["score"] for h in out] == [h["score"] for h in hits]
    assert out[0] is hits[0]


def test_missing_model_keeps_rrf_order(monkeypatch):
    monkeypatch.setenv("AIRGPT_RERANK", "1")
    monkeypatch.setattr(rerank, "_LOAD_FAILED", True)
    monkeypatch.setattr(rerank, "_MODEL", None)
    hits = _hits(4)
    out = rerank.rerank_hits("q", hits, top_n=2, protect_doc_ids=["3"])
    assert [h["doc_id"] for h in out] == ["0", "1"]
    assert all(h.get("reranked") is False for h in out)


def test_blend_math_and_logit_normalization():
    # Already on [0, 1]: blend is 0.3 * lexical + 0.7 * model, and the
    # second normalize leaves those values alone.
    plain = rerank.blend_scores([1.0, 0.0], [0.0, 1.0])
    assert plain == [0.3, 0.7]
    # Raw logits are mapped onto [0, 1] before the weights, so -4 does not
    # drag the lexical hit below zero.
    scaled = rerank.blend_scores([1.0, 0.0], [-4.0, 8.0])
    assert scaled == [0.3, 0.7]
    flat = rerank.normalize_rerank_scores([5.0, 5.0])
    assert flat == [1.0, 1.0]


def test_window_is_64_and_tail_is_not_promoted(monkeypatch):
    monkeypatch.setenv("AIRGPT_RERANK", "1")
    hits = _hits(70)
    seen = {}

    def scorer(pairs):
        seen["n"] = len(pairs)
        # Later pairs in the window score higher. The tail is not in `pairs`.
        return [float(i) for i in range(len(pairs))]

    out = rerank.rerank_hits("q", hits, scorer=scorer)
    assert seen["n"] == rerank.RERANK_WINDOW == 64
    assert out[0]["doc_id"] == "63"
    assert [h["doc_id"] for h in out[64:]] == [str(i) for i in range(64, 70)]
    assert out[0]["reranked"] is True
    assert out[64]["reranked"] is False


def test_exact_term_first_is_not_dropped(monkeypatch):
    monkeypatch.setenv("AIRGPT_RERANK", "1")
    hits = _hits(8)
    hits[7]["text"] = "Halvorsen retention period ZQ-4471"
    hits[7]["doc_id"] = "exact"

    def scorer(pairs):
        # The exact-term chunk gets a terrible logit; every other chunk looks perfect.
        return [-8.0 if "ZQ-4471" in pair[1] else 9.0 for pair in pairs]

    out = rerank.rerank_hits(
        "Halvorsen retention",
        hits,
        top_n=1,
        protect_doc_ids=["exact"],
        scorer=scorer,
    )
    assert any(h["doc_id"] == "exact" for h in out)
    # Without the guard the blend ranks the exact hit last (lexical 1.0 is
    # only 0.3 of the score; the logit winner is 0.7). top_n=1 would drop it.
    bare = rerank.blend_scores([1.0, 0.0], [-8.0, 9.0])
    assert bare[0] < bare[1]


def test_name_channel_first_outside_the_window_is_not_dropped(monkeypatch):
    monkeypatch.setenv("AIRGPT_RERANK", "1")
    hits = _hits(70, text="zzzz")
    hits[-1]["doc_id"] = "named"
    hits[-1]["name_rank"] = 1
    seen = {"ids": []}

    def scorer(pairs):
        seen["ids"] = [text for _q, text in pairs]
        return [0.0 if text == "zzzz-69" else 1.0 for _q, text in pairs]

    out = rerank.rerank_hits("q", hits, top_n=3, scorer=scorer)
    assert any("zzzz-69" == text or text.endswith("69") for text in seen["ids"])
    assert any(h["doc_id"] == "named" for h in out)


def test_measure_payload_does_not_claim_a_gain_when_the_model_is_absent(monkeypatch):
    monkeypatch.delenv("AIRGPT_RERANK_LOCAL", raising=False)
    payload = rerank.measure_payload()
    assert payload["model_present"] is False
    assert payload["quality_gain"] is None
    assert payload["claimed_gain"] is False
    assert payload["compared"] is False
    assert payload["window"] == 64
    assert "not downloaded" in payload["note"] or "absent" in payload["note"]
