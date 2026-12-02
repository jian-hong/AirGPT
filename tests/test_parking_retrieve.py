"""Parking-lot retrieval lane: P29 codec, P31 sniff window, P33 tuner, P35 hop and weights."""
from __future__ import annotations

import random
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rag import embed, evaluate, ingest, retrieve  # noqa: E402
import rag.store as store  # noqa: E402

WIN = 256 * 1024
_KO8 = "김민수입니다오늘"  # 8 Hangul syllables, no ASCII, no BOM when encoded UTF-16


@pytest.fixture
def rag_space(tmp_path, monkeypatch):
    embed.reset_embedder_cache()
    monkeypatch.setattr(store, "RAG_DIR", tmp_path / "rag")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "rag" / "rag.db")
    monkeypatch.setattr(store, "BLOB_DIR", tmp_path / "rag")
    store.init()
    sid = int(store.create_space("park", depth_default="high")["id"])
    retrieve._script_cache.clear()

    def put(files: dict[str, str]) -> int:
        paths = []
        for name, body in files.items():
            p = tmp_path / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
            paths.append(p)
        out = ingest.ingest_paths(sid, paths, force=True)
        assert out.get("chunks", 0) >= 1, out
        retrieve._script_cache.clear()
        return sid

    yield put
    retrieve._script_cache.clear()
    embed.reset_embedder_cache()


def test_hash_dense_weight_and_bridge_weight_stay_put(monkeypatch):
    monkeypatch.setattr(embed, "backend_name", lambda: "hash")
    assert retrieve.DENSE_WEIGHT_HASH == 0.6
    assert retrieve.dense_weight() == 0.6
    assert retrieve.DENSE_WEIGHT_MODEL == 1.0
    assert retrieve.BRIDGE_WEIGHT == 5.0
    monkeypatch.setattr(embed, "backend_name", lambda: "model")
    assert retrieve.dense_weight() == 1.0


def test_lowercase_latin_name_does_not_start_a_hop(rag_space):
    sid = rag_space({
        "hq.md": "The headquarters city for the Halvorsen account is Tromso.\n",
        "ret.md": "The retention period for the Halvorsen account is ZQ-4401.\n",
    })
    hq = "The headquarters city for the Halvorsen account is Tromso."
    low = "what is the retention period for the account whose headquarters city is tromso?"
    cap = "What is the retention period for the account whose headquarters city is Tromso?"
    _hits, notes = retrieve.bridge_hops(sid, low, [hq], max_hops=1, started=time.monotonic())
    assert notes == []
    _hits, notes = retrieve.bridge_hops(sid, cap, [hq], max_hops=1, started=time.monotonic())
    assert notes and "Halvorsen" in notes[0] and "Tromso" in notes[0]


def test_plain_questions_do_not_grow_a_script_anchor():
    assert retrieve._unseg_value_anchors("华兴盛客户的保留期限是什么？") == []
    assert retrieve._unseg_value_anchors("アカサタのお客様の保存期間は何ですか？") == []
    assert retrieve._unseg_value_anchors("ระยะเวลาการเก็บรักษาของลูกค้า สมชายมา คืออะไร") == []
    assert retrieve._unseg_value_anchors("what is the retention period for halvorsen") == []


@pytest.mark.parametrize("label,files,query,anchor,bridge", [
    (
        "zh",
        {
            "hq.md": "华兴盛客户的总部城市是青岛。\n",
            "ret.md": "华兴盛客户的保留期限是七年。\n",
        },
        "总部城市是青岛的客户的保留期限是什么？",
        "青岛",
        "华兴盛",
    ),
    (
        "ja",
        {
            "hq.md": "アカサタのお客様の本社はトロムソです。\n",
            "ret.md": "アカサタのお客様の保存期間は七年です。\n",
        },
        "本社はトロムソのお客様の保存期間は何ですか？",
        "トロムソ",
        "アカサタ",
    ),
    (
        "th",
        {
            "hq.md": "สำนักงานใหญ่ของลูกค้า สมชายมา คือเชียงใหม่\n",
            "ret.md": "ระยะเวลาการเก็บรักษาของลูกค้า สมชายมา คือเจ็ดปี\n",
        },
        "สำนักงานใหญ่คือเชียงใหม่ ของลูกค้า ระยะเวลาการเก็บรักษาคืออะไร",
        "เชียงใหม่",
        "สมชายมา",
    ),
])
def test_cjk_or_thai_name_starts_one_hop(rag_space, label, files, query, anchor, bridge):
    sid = rag_space(files)
    hq = files["hq.md"].strip()
    _hits, notes = retrieve.bridge_hops(sid, query, [hq], max_hops=1, started=time.monotonic())
    assert notes, (label, notes)
    assert anchor in notes[0] and bridge in notes[0], (label, notes)


def test_own_chunk_words_cannot_be_tuned():
    chunk = "The retention period for invoices is seven years."
    questions = [
        {"query": chunk, "expect_path": "a.txt", "chunk_text": chunk},
        {"query": "retention period invoices seven years", "expect_path": "a.txt", "chunk_text": chunk},
    ]
    for knob in ("depth", "fusion_weight"):
        out = evaluate.tune_retrieval(1, questions, knob=knob)
        assert out["ok"] is False
        assert out["picked"] is None
        assert out["reason"] == "settings cannot be told apart"


def test_reworded_questions_pick_a_depth_or_a_weight(rag_space):
    chunk = "The retention period for invoices is seven years."
    sid = rag_space({"a.txt": chunk + "\n"})
    questions = [
        {"query": chunk, "expect_path": "a.txt", "chunk_text": chunk},
        {"query": "how long are invoices kept", "expect_path": "a.txt", "chunk_text": chunk},
    ]
    depth = evaluate.tune_retrieval(sid, questions, knob="depth")
    assert depth["ok"] is True
    assert depth["picked"] in ("basic", "high", "max")
    weight = evaluate.tune_retrieval(sid, questions, knob="fusion_weight")
    assert weight["ok"] is True
    assert weight["picked"] in (0.25, 0.6, 1.0)
    assert retrieve.DENSE_WEIGHT_HASH == 0.6
    assert retrieve.BRIDGE_WEIGHT == 5.0


def test_short_korean_utf16_without_bom_is_accepted(tmp_path):
    assert len([c for c in _KO8 if "\uac00" <= c <= "\ud7a3"]) >= 8
    for enc in ("utf-16-le", "utf-16-be"):
        raw = _KO8.encode(enc)
        assert ingest._east_asian_codec(raw)[0] == enc
        p = tmp_path / f"{enc}.txt"
        p.write_bytes(raw)
        assert ingest.looks_binary(p) is False
        assert ingest.unreadable_reason(p) == ""


def test_shorter_korean_utf16_without_bom_stays_refused(tmp_path):
    raw = "환불정책".encode("utf-16-le")
    assert ingest._east_asian_codec(raw)[0] == ""
    p = tmp_path / "short.txt"
    p.write_bytes(raw)
    assert ingest.looks_binary(p) is True


def test_random_buffers_of_the_same_length_are_still_refused(tmp_path):
    n = len(_KO8.encode("utf-16-le"))
    rng = random.Random(7)
    refused = 0
    sample = 200
    for i in range(2000):
        buf = bytes(rng.randrange(256) for _ in range(n))
        codec, _note = ingest._east_asian_codec(buf)
        assert not str(codec).startswith("utf-16")
        if i >= sample:
            continue
        p = tmp_path / f"r{i}.txt"
        p.write_bytes(buf)
        if ingest.looks_binary(p):
            refused += 1
        else:
            # A legacy single-byte decode can still call a short random buffer
            # text. The Hangul shortcut must not be what did it.
            assert not str(codec).startswith("utf-16")
    assert refused >= 180


def _write(tmp_path, name, data) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_sniff_reads_a_capped_start_and_end(tmp_path):
    size = 3 * 1024 * 1024
    p = _write(tmp_path, "three.txt", b"A" * size)
    parts = ingest._sample_bytes(p, size)
    assert len(parts) == 2
    assert sum(len(x) for x in parts) <= 2 * WIN
    assert sum(len(x) for x in parts) < size
    assert ingest.looks_binary(p) is False


def test_odd_first_window_does_not_mark_a_text_file_binary(tmp_path):
    rng = random.Random(3)
    odd = bytes(rng.randrange(256) for _ in range(WIN))
    sentence = b"The Penang warehouse stores 4500 pallets of rice.\n"
    tail = sentence * ((WIN // len(sentence)) + 2)
    blob = odd + (sentence * 50) + tail
    assert WIN < len(blob) <= 4 * 1024 * 1024
    assert ingest.looks_binary(_write(tmp_path, "odd-then-text.txt", blob)) is False
    # The end window is the one that decides: text then junk stays binary.
    junk_tail = tail + odd
    assert ingest.looks_binary(_write(tmp_path, "text-then-odd.txt", junk_tail)) is True
    assert ingest.looks_binary(_write(tmp_path, "both-odd.txt", odd + odd)) is True


def test_sniff_boundaries(tmp_path):
    sentence = b"The Penang warehouse stores 4500 pallets of rice.\n"
    text_256 = (sentence * ((WIN // len(sentence)) + 2))[:WIN]
    assert len(text_256) == WIN
    p = _write(tmp_path, "exact.txt", text_256)
    parts = ingest._sample_bytes(p, WIN)
    assert parts == [text_256]
    assert ingest.looks_binary(p) is False
    rng = random.Random(5)
    rand_256 = bytes(rng.randrange(256) for _ in range(WIN))
    assert ingest.looks_binary(_write(tmp_path, "exact-rand.txt", rand_256)) is True
    # One byte over the window is still text when the file is text.
    assert ingest.looks_binary(_write(tmp_path, "just-over.txt", text_256 + b"A")) is False
    four = 4 * 1024 * 1024
    big = (sentence * ((four // len(sentence)) + 2))[:four]
    assert len(big) == four
    p4 = _write(tmp_path, "four.txt", big)
    parts4 = ingest._sample_bytes(p4, four)
    assert sum(len(x) for x in parts4) <= 2 * WIN
    assert ingest.looks_binary(p4) is False
    p4b = _write(tmp_path, "four-plus.txt", big + b"A")
    parts_plus = ingest._sample_bytes(p4b, four + 1)
    assert len(parts_plus) == 3
    assert all(len(x) <= 64 * 1024 for x in parts_plus)
    assert ingest.looks_binary(p4b) is False
