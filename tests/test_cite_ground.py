"""Citation grounding. Flag off leaves the citation text and list unchanged."""
from __future__ import annotations

import rag.cite_ground as cite_ground
from rag import answer
from rag.embed import _hash_embed
from tests.RAG import cite_bench


def test_flag_off_extractive_citation_text_is_unchanged(monkeypatch):
    monkeypatch.delenv("AIRGPT_CITE_GROUND", raising=False)

    def boom(texts):
        raise AssertionError("cortex was called with the flag off")

    monkeypatch.setattr(cite_ground, "_cortex_vectors", boom)
    hits = [{
        "path": "policy.txt",
        "heading": "Retention",
        "text": "The retention period for the Halvorsen account is ZQ-4471.",
    }]
    out = answer.extractive_answer("What is the retention period for the Halvorsen account?", hits)
    assert out.endswith(
        "(Offline extractive answer, turn LLM ON for a fuller grounded reply. Sources: [1] policy.txt.)"
    )
    assert "[1]" in out
    assert "ZQ-4471" in out
    assert "unsupported" not in out
    assert "policy.txt · Retention" in out


def test_flag_off_citation_list_is_unchanged(monkeypatch):
    monkeypatch.delenv("AIRGPT_CITE_GROUND", raising=False)
    text = "The fee is 99 [1]."
    cites = [{"path": "a.txt", "heading": "Fees", "text": "The retention period is ZQ-4471.", "web": False}]
    new_text, new_cites = cite_ground.apply_pair(text, cites, cites)
    assert new_text == text
    assert new_cites == cites


def test_flag_on_unsupported_sentence_loses_its_marker(monkeypatch):
    monkeypatch.setenv("AIRGPT_CITE_GROUND", "1")
    monkeypatch.setattr(cite_ground, "_cortex_vectors", lambda texts: None)
    text = "The fee is 99 [1] (a.txt)."
    cites = [{"path": "a.txt", "heading": "Fees", "text": "The retention period is ZQ-4471."}]
    new_text, new_cites = cite_ground.apply_pair(text, cites, cites, allow_cortex=True)
    assert "[1]" not in new_text
    assert "unsupported" in new_text
    assert new_cites == []
    direct = cite_ground.ground(text, cites, allow_cortex=True)
    assert direct["scorer"] == "lexical"
    assert direct["cosine_measured"] is False
    assert direct["cortex"] == "soft-fail"


def test_flag_on_supported_sentence_keeps_its_marker_and_web_citations(monkeypatch):
    monkeypatch.setenv("AIRGPT_CITE_GROUND", "1")
    monkeypatch.setattr(cite_ground, "_cortex_vectors", lambda texts: None)
    text = "The retention period is ZQ-4471 [1]."
    evid = [{"path": "policy.txt", "heading": "Retention", "text": "The retention period is ZQ-4471."}]
    cites = [{"path": "https://example.com", "web": True, "text": "web"}] + evid
    new_text, new_cites = cite_ground.apply_pair(text, cites, evid, allow_cortex=True)
    assert "[1]" in new_text
    assert "unsupported" not in new_text
    assert new_cites[0]["web"] is True
    assert new_cites[1]["path"] == "policy.txt"


def test_threshold_descends_from_063_and_stops_above_03():
    schedule = cite_ground.threshold_schedule()
    assert schedule[0] == 0.63
    assert all(schedule[i] > 0.3 for i in range(len(schedule)))
    assert schedule[-1] * 0.8 <= 0.3
    assert cite_ground.accept_indexes([0.63]) == [0]
    assert cite_ground.accept_indexes([0.50]) == [0]
    assert cite_ground.accept_indexes([0.31]) == []
    assert cite_ground.accept_indexes([schedule[-1]]) == [0]
    # A score that clears 0.63 does not pull in a weaker chunk by descending.
    assert cite_ground.accept_indexes([0.9, 0.5]) == [0]
    assert cite_ground.accept_indexes([1, 1, 1, 1, 1]) == [0, 1, 2, 3]


def test_at_most_four_chunks_and_cosine_is_only_reported_when_measured():
    sentence = "alpha token [1] [2] [3] [4] [5]."
    chunks = [{"path": f"{i}.txt", "text": "alpha token"} for i in range(1, 6)]

    def embed(texts):
        return [[1.0, 0.0] for _ in texts]

    kept = cite_ground.ground(sentence, chunks, embed=embed, allow_cortex=False)
    assert kept["scorer"] == "cosine"
    assert kept["cosine_measured"] is True
    assert kept["embedder"] == "caller"
    assert kept["kept_indexes"] == [1, 2, 3, 4]
    assert "[5]" not in kept["answer"]

    def orthogonal(texts):
        rows = []
        for i, _text in enumerate(texts):
            vec = [0.0] * len(texts)
            vec[i] = 1.0
            rows.append(vec)
        return rows

    missed = cite_ground.ground("alpha token [1].", chunks[:1], embed=orthogonal, allow_cortex=False)
    assert missed["scorer"] == "cosine"
    assert missed["cosine_measured"] is True
    assert missed["kept_indexes"] == []
    assert "unsupported" in missed["answer"]

    failed = cite_ground.ground("alpha token [1].", chunks[:1], embed=lambda texts: None, allow_cortex=False)
    assert failed["scorer"] == "lexical"
    assert failed["cosine_measured"] is False


def test_hash_chunk_vectors_use_measured_cosine_not_lexical():
    sentence = "retention period ZQ-4471"
    vec = _hash_embed(sentence)
    # The chunk text shares no content tokens with the sentence, so a lexical
    # score would reject it. The stored vector is the sentence hash, so cosine is 1.
    chunks = [{"path": "a.txt", "text": "unrelated masonry words", "vector": vec}]
    out = cite_ground.ground(f"{sentence} [1].", chunks, allow_cortex=False)
    assert out["scorer"] == "cosine"
    assert out["embedder"] == "hash"
    assert out["cosine_measured"] is True
    assert out["kept_indexes"] == [1]


def test_extractive_flag_on_keeps_a_supported_quote(monkeypatch):
    monkeypatch.setenv("AIRGPT_CITE_GROUND", "1")
    monkeypatch.setattr(cite_ground, "_cortex_vectors", lambda texts: None)
    hits = [{
        "path": "policy.txt",
        "heading": "Retention",
        "text": "The retention period for the Halvorsen account is ZQ-4471.",
    }]
    out = answer.extractive_answer("What is the retention period for the Halvorsen account?", hits)
    assert "ZQ-4471" in out
    assert "[1]" in out
    assert "unsupported" not in out
    assert out.endswith(
        "(Offline extractive answer, turn LLM ON for a fuller grounded reply. Sources: [1] policy.txt.)"
    )


def test_non_hash_vectors_are_not_reported_as_cosine():
    chunks = [{"path": "a.txt", "text": "retention period ZQ-4471", "vector": [0.1] * 384}]
    out = cite_ground.ground("retention period ZQ-4471 [1].", chunks, allow_cortex=False)
    assert out["scorer"] == "lexical"
    assert out["cosine_measured"] is False
    assert out["kept_indexes"] == [1]


def test_cite_bench_contract():
    payload = cite_bench.run()
    assert payload["model_call"] is False
    assert payload["network"] is False
    assert payload["bad_citations"] == 0
    assert payload["cosine_unmeasured_passes"] == 0
    assert payload["gold_supported"] >= 1
    assert payload["gold_cited_ok"] == payload["gold_supported"]
    scorers = {row["scorer"] for row in payload["cases"]}
    assert "lexical" in scorers
    assert "cosine" in scorers
    lexical = [row for row in payload["cases"] if row["scorer"] == "lexical"]
    assert lexical and all(row["cosine_measured"] is False for row in lexical)
    cosine_rows = [row for row in payload["cases"] if row["scorer"] == "cosine"]
    assert cosine_rows and all(row["cosine_measured"] is True for row in cosine_rows)
