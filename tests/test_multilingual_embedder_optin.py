"""F25d-R opt-in multilingual embedder. Default off. The gate in
tests/RAG/multilingual_gate.py stays red on the English embedder.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rag import embed, retrieve  # noqa: E402
import rag.store as store  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_embed_flag(monkeypatch):
    monkeypatch.setattr(embed, "_env_local_value", lambda key: "")
    embed.reset_embedder_cache()
    yield
    embed.reset_embedder_cache()


@pytest.fixture
def space(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "RAG_DIR", tmp_path / "rag")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "rag" / "rag.db")
    monkeypatch.setattr(store, "BLOB_DIR", tmp_path / "rag")
    store.init()
    sid = int(store.create_space("ml", depth_default="basic")["id"])
    f = tmp_path / "a.txt"
    f.write_text("The retention period for invoices is seven years.\n", encoding="utf-8")
    from rag import ingest

    ingest.ingest_paths(sid, [f])
    return sid


def test_flag_off_leaves_retrieval_on_the_hash_embedder(space, monkeypatch):
    monkeypatch.delenv("AIRGPT_MULTILINGUAL_EMBEDDER", raising=False)
    embed.reset_embedder_cache()
    calls = {"n": 0}

    def _no_load():
        calls["n"] += 1
        return lambda text: [9.0]

    monkeypatch.setattr(embed, "_load_multilingual_model", _no_load)
    assert embed.multilingual_requested() is False
    assert embed.multilingual_refusal() == ""
    vec = embed.embed_text("retention period invoices")
    assert len(vec) == embed.DEFAULT_DIM
    assert calls["n"] == 0
    out = retrieve.search(space, "retention period invoices", depth="basic", top_k=3)
    assert out["ok"] is True
    assert "refusal" not in out
    assert calls["n"] == 0


def test_flag_on_without_a_model_returns_the_named_refusal(monkeypatch):
    monkeypatch.setenv("AIRGPT_MULTILINGUAL_EMBEDDER", "1")
    embed.reset_embedder_cache()
    monkeypatch.setattr(embed, "_load_multilingual_model", lambda: None)
    assert embed.multilingual_refusal() == embed.MULTILINGUAL_EMBEDDER_REFUSAL
    out = retrieve.search(1, "what is the refund policy", depth="basic")
    assert out["ok"] is False
    assert out["refusal"] == "multilingual_embedder_unavailable"
    assert out["error"] == out["refusal"]


def test_flag_on_with_a_stub_model_embeds_and_searches(space, monkeypatch):
    monkeypatch.setenv("AIRGPT_MULTILINGUAL_EMBEDDER", "1")
    embed.reset_embedder_cache()

    def _stub(_text):
        return [0.25] * embed.DEFAULT_DIM

    monkeypatch.setattr(embed, "_load_multilingual_model", lambda: _stub)
    assert embed.multilingual_refusal() == ""
    assert embed.embed_text("退款政策") == [0.25] * embed.DEFAULT_DIM
    assert embed.backend_name() == "model"
    assert retrieve.dense_weight() == 1.0
    assert retrieve.DENSE_WEIGHT_HASH == 0.6
    assert retrieve.DENSE_WEIGHT_MODEL == 1.0
    out = retrieve.search(space, "retention period invoices", depth="basic", top_k=3)
    assert out["ok"] is True
    assert out.get("refusal") in (None, "")
