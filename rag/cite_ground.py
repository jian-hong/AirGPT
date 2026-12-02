"""Optional sentence-level citation grounding.

Enable with AIRGPT_CITE_GROUND=1. Default off: callers that check the flag
leave the answer text and the citation list untouched.

When the flag is on, each answer sentence is scored against the chunks its
``[n]`` markers name (at most four kept). The accept threshold starts at
0.63 and, only when nothing clears it, is multiplied by 0.8 while it stays
above 0.3. A sentence that never clears the bar loses its markers and is
marked ``(unsupported)``.

Scorers, in order:

1. Cosine, when an embedder supplied for this call returns vectors for the
   sentence and the chunk text together, or when every cited chunk already
   carries a 64-d vector (the offline hash space) and the sentence is hashed
   with the same function. The cosine is the dot product this process
   computed. A pass is recorded as cosine only in that case.
2. Cortex embeddings, only when the caller sets ``allow_cortex`` (the flag
   path does). The sidecar is not spawned. A failure is lexical, and the
   result says the cosine was not measured.
3. Lexical overlap otherwise: the share of the sentence's content tokens
   that appear in the chunk, in ``[0, 1]``, judged with the same thresholds.
   The result's ``scorer`` is ``lexical`` and ``cosine_measured`` is false.
"""
from __future__ import annotations

import math
import os
import re
import time
from typing import Any, Callable

# Descent: 0.63, 0.504, 0.4032, 0.32256. The next product is below 0.3.
_THRESHOLD_START = 0.63
_THRESHOLD_FLOOR = 0.3
_THRESHOLD_DECAY = 0.8
_MAX_CHUNKS = 4

_CITE = re.compile(r"\[(\d+)\]")
_SENTENCE_END = re.compile(r"\n+|(?<=[.!?])\s+|(?<=[。！？؟])\s*")
_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_\-./]{1,}")
_STOP = frozenset(
    "the a an of for to in on and or is are was were be as at by from with that this it "
    "offline extractive answer turn llm on fuller grounded reply sources".split()
)
_FOOTER_MARKS = (
    "(Offline extractive answer, turn LLM ON for a fuller grounded reply. Sources:",
    "(The AI model could not be reached, so this short answer is taken straight from your documents. Sources:",
)
_SOURCE_ITEM = re.compile(r"\[(\d+)\]\s*([^,\)]*)")
_MARKER_TAIL = re.compile(r"^(?:\s*\[\d+\])+(?:\s*\([^)]*\))?\s*$")

EmbedFn = Callable[[list[str]], list[list[float]] | None]


def cite_ground_enabled() -> bool:
    raw = (os.environ.get("AIRGPT_CITE_GROUND") or "0").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def threshold_schedule() -> list[float]:
    """Thresholds that are actually tried, highest first. Each step multiplies by 0.8."""
    thr = _THRESHOLD_START
    out: list[float] = []
    while thr > _THRESHOLD_FLOOR:
        out.append(thr)
        thr *= _THRESHOLD_DECAY
    return out


def accept_indexes(scores: list[float], *, limit: int = _MAX_CHUNKS) -> list[int]:
    """Indexes whose score clears the threshold, at most ``limit``.

    The threshold starts at 0.63. It drops (×0.8) only when no score clears
    the current bar, and it stops once the next bar would be at or below 0.3.
    A score of 0.31 therefore fails. Ties keep the earlier index.
    """
    if not scores or limit <= 0:
        return []
    thr = _THRESHOLD_START
    while thr > _THRESHOLD_FLOOR:
        picked = [i for i, s in enumerate(scores) if float(s) >= thr - 1e-12]
        if picked:
            picked.sort(key=lambda i: (-float(scores[i]), i))
            return picked[:limit]
        thr *= _THRESHOLD_DECAY
    return []


def lexical_overlap(sentence: str, chunk: str) -> float:
    """Share of the sentence's content tokens found in the chunk, in [0, 1].

    Citation markers are ignored. This is not a cosine. Callers that use it
    record ``scorer="lexical"`` and ``cosine_measured=False``.
    """
    left = _content_tokens(_strip_markers(sentence))
    if not left:
        return 0.0
    right = set(_content_tokens(chunk))
    return len(left & right) / len(left)


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity. 0 when either vector is empty or the lengths differ."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        na += fx * fx
        nb += fy * fy
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return float(dot / (math.sqrt(na) * math.sqrt(nb)))


def _content_tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN.findall(text or "") if t.lower() not in _STOP}


def _strip_markers(text: str) -> str:
    return _CITE.sub(" ", text or "")


def _chunk_text(chunk: dict[str, Any]) -> str:
    return str(chunk.get("text") or chunk.get("excerpt") or "")


def _split_sentences(text: str) -> list[str]:
    """Split on sentence ends. A piece that is only ``[n]`` markers is glued back."""
    if not text:
        return []
    parts: list[str] = []
    blocks = text.split("```")
    for i, block in enumerate(blocks):
        if i % 2 == 1:
            parts.append("```" + block + "```")
            continue
        bits = [b for b in _SENTENCE_END.split(block) if b]
        parts.extend(bits)
    glued: list[str] = []
    for part in parts:
        if glued and _MARKER_TAIL.match(part):
            glued[-1] = glued[-1].rstrip() + " " + part.lstrip()
        else:
            glued.append(part)
    return glued


def _peel_footer(text: str) -> tuple[str, str]:
    """Separate the extractive ``Sources:`` footer so it is not scored as a claim."""
    idx = -1
    for mark in _FOOTER_MARKS:
        at = text.find(mark)
        if at != -1 and (idx == -1 or at < idx):
            idx = at
    if idx == -1:
        return text, ""
    return text[:idx].rstrip(), text[idx:]


def _footer_labels(footer: str) -> dict[int, str]:
    labels: dict[int, str] = {}
    for m in _SOURCE_ITEM.finditer(footer or ""):
        # The closing ".)" leaves a period on the last label. Strip that, not a dot inside "file.txt".
        labels[int(m.group(1))] = m.group(2).strip().removesuffix(".")
    return labels


def _rewrite_footer(footer: str, kept: list[int], labels: dict[int, str]) -> str:
    if not footer:
        return ""
    parts = [f"[{i}] {labels[i]}" for i in kept if i in labels and labels[i]]
    src = ", ".join(parts) if parts else "(none)"
    rewritten, n = re.subn(r"Sources:.*\)\s*$", f"Sources: {src}.)", footer, count=1, flags=re.S)
    if n:
        return rewritten
    return footer


def _valid_matrix(rows: Any, n: int) -> list[list[float]] | None:
    if not isinstance(rows, list) or len(rows) != n or n == 0:
        return None
    out: list[list[float]] = []
    dim = None
    for row in rows:
        if not isinstance(row, list) or not row:
            return None
        try:
            vec = [float(x) for x in row]
        except (TypeError, ValueError):
            return None
        if dim is None:
            dim = len(vec)
        elif len(vec) != dim:
            return None
        out.append(vec)
    return out


def _hash_vectors(sentences: list[str], chunks: list[dict[str, Any]]) -> tuple[list[list[float]], list[list[float]]] | None:
    """Cosine inputs when every chunk carries a 64-d vector. None otherwise."""
    if not chunks:
        return None
    try:
        from rag.embed import DEFAULT_DIM, _hash_embed
    except Exception:
        return None
    chunk_vecs: list[list[float]] = []
    for chunk in chunks:
        raw = chunk.get("vector")
        if not isinstance(raw, list) or len(raw) != DEFAULT_DIM:
            return None
        try:
            chunk_vecs.append([float(x) for x in raw])
        except (TypeError, ValueError):
            return None
    sent_vecs = [_hash_embed(_strip_markers(s), dim=DEFAULT_DIM) for s in sentences]
    return sent_vecs, chunk_vecs


_CORTEX_DOWN_UNTIL = 0.0


def _cortex_vectors(texts: list[str]) -> list[list[float]] | None:
    """Embeddings from Cortex. None when the sidecar is down. Does not spawn it.

    A failed probe is remembered for 30s so one answer that grounds twice does
    not wait on the network twice.
    """
    global _CORTEX_DOWN_UNTIL
    now = time.monotonic()
    if now < _CORTEX_DOWN_UNTIL:
        return None
    try:
        import cortex_client
    except Exception:
        _CORTEX_DOWN_UNTIL = now + 30.0
        return None
    try:
        vecs = cortex_client.embed_texts(texts)
    except Exception:
        vecs = None
    if not vecs:
        _CORTEX_DOWN_UNTIL = time.monotonic() + 30.0
        return None
    return vecs


def _score_rows(
    sentences: list[str],
    chunks: list[dict[str, Any]],
    *,
    embed: EmbedFn | None,
    allow_cortex: bool,
) -> tuple[str, str, bool, str, list[list[float]]]:
    """Return scorer, embedder, cosine_measured, note, and a score per sentence per chunk."""
    n_sent = len(sentences)
    n_chunk = len(chunks)
    lexical_rows = [
        [lexical_overlap(s, _chunk_text(c)) for c in chunks] for s in sentences
    ]
    if n_sent == 0 or n_chunk == 0:
        return "lexical", "", False, "", lexical_rows

    if embed is not None:
        try:
            raw = embed([_strip_markers(s) for s in sentences] + [_chunk_text(c) for c in chunks])
        except Exception:
            raw = None
        matrix = _valid_matrix(raw, n_sent + n_chunk)
        if matrix is not None:
            rows = [
                [cosine(matrix[i], matrix[n_sent + j]) for j in range(n_chunk)]
                for i in range(n_sent)
            ]
            return "cosine", "caller", True, "", rows
        note = "embedder returned no vectors; lexical overlap was used"
        return "lexical", "", False, note, lexical_rows

    hashed = _hash_vectors(sentences, chunks)
    if hashed is not None:
        sent_vecs, chunk_vecs = hashed
        rows = [
            [cosine(sent_vecs[i], chunk_vecs[j]) for j in range(n_chunk)]
            for i in range(n_sent)
        ]
        return "cosine", "hash", True, "", rows

    if allow_cortex:
        raw = _cortex_vectors([_strip_markers(s) for s in sentences] + [_chunk_text(c) for c in chunks])
        matrix = _valid_matrix(raw, n_sent + n_chunk)
        if matrix is not None:
            rows = [
                [cosine(matrix[i], matrix[n_sent + j]) for j in range(n_chunk)]
                for i in range(n_sent)
            ]
            return "cosine", "cortex", True, "", rows
        note = "Cortex embeddings were unavailable; lexical overlap was used and cosine was not measured"
        return "lexical", "", False, note, lexical_rows

    return "lexical", "", False, "", lexical_rows


def _mark_unsupported(sentence: str) -> str:
    stripped = _CITE.sub("", sentence)
    stripped = re.sub(r"[ \t]{2,}", " ", stripped).rstrip()
    if "(unsupported)" in stripped:
        return stripped
    return stripped + " (unsupported)"


def ground(
    answer: str,
    chunks: list[dict[str, Any]] | None = None,
    *,
    embed: EmbedFn | None = None,
    allow_cortex: bool = False,
) -> dict[str, Any]:
    """Score each sentence against the chunks its markers name.

    ``allow_cortex`` must be set by the flag path. This function does not
    read ``AIRGPT_CITE_GROUND`` so tests can call it directly. It does not
    open a network connection unless ``allow_cortex`` is true and no vectors
    are already available.
    """
    chunks = list(chunks or [])
    original = answer or ""
    body, footer = _peel_footer(original)
    sentences = _split_sentences(body)
    labels = _footer_labels(footer)
    for i, chunk in enumerate(chunks, start=1):
        labels.setdefault(i, _path_label(chunk))

    had_markers = False
    stripped_any = False
    # Score only after we know whether any in-range marker exists, so a
    # marker-free answer does not call Cortex.
    cited_sentences: list[tuple[int, list[int]]] = []
    for si, sentence in enumerate(sentences):
        indexes = []
        for m in _CITE.finditer(sentence):
            n = int(m.group(1))
            if 1 <= n <= len(chunks) and n not in indexes:
                indexes.append(n)
        if indexes:
            had_markers = True
            cited_sentences.append((si, indexes))

    scorer = ""
    embedder = ""
    cosine_measured = False
    note = ""
    score_rows: list[list[float]] = []
    if had_markers:
        scorer, embedder, cosine_measured, note, score_rows = _score_rows(
            sentences, chunks, embed=embed, allow_cortex=allow_cortex,
        )
    elif "(unsupported)" in body:
        # A second pass over an answer that already lost its markers must
        # still report that citations were stripped, or the list would grow back.
        had_markers = True
        stripped_any = True

    kept: list[int] = []
    seen: set[int] = set()
    new_sentences: list[str] = []
    details: list[dict[str, Any]] = []
    for si, sentence in enumerate(sentences):
        indexes = next((ids for s, ids in cited_sentences if s == si), [])
        if not indexes:
            new_sentences.append(sentence)
            continue
        scores = [score_rows[si][n - 1] if score_rows else 0.0 for n in indexes]
        chosen_local = accept_indexes(scores)
        chosen = [indexes[j] for j in chosen_local]
        if not chosen:
            stripped_any = True
            new_sentences.append(_mark_unsupported(sentence))
            details.append({
                "sentence": sentence,
                "scores": scores,
                "kept": [],
                "unsupported": True,
                "scorer": scorer,
            })
            continue
        drop = [n for n in indexes if n not in chosen]
        if drop:
            stripped_any = True
        rewritten = sentence
        for n in drop:
            rewritten = re.sub(rf"\s*\[{n}\]", "", rewritten)
        new_sentences.append(rewritten)
        for n in chosen:
            if n not in seen:
                seen.add(n)
                kept.append(n)
        details.append({
            "sentence": sentence,
            "scores": scores,
            "kept": chosen,
            "unsupported": False,
            "scorer": scorer,
        })

    new_body = _join_sentences(body, sentences, new_sentences)
    new_footer = _rewrite_footer(footer, kept, labels) if had_markers else footer
    if new_body and new_footer:
        new_answer = new_body.rstrip() + "\n\n" + new_footer.lstrip()
    else:
        new_answer = new_body + new_footer

    filtered = [chunks[n - 1] for n in kept] if had_markers else list(chunks)
    return {
        "answer": new_answer,
        "citations": filtered,
        "kept_indexes": kept,
        "had_markers": had_markers,
        "stripped": stripped_any,
        "scorer": scorer if had_markers else "",
        "embedder": embedder,
        "cosine_measured": cosine_measured,
        "cortex": "soft-fail" if (allow_cortex and had_markers and scorer == "lexical" and embed is None and not cosine_measured and "Cortex" in note) else "",
        "note": note,
        "sentences": details,
    }


def _path_label(chunk: dict[str, Any]) -> str:
    path = str(chunk.get("path") or "").replace("\\", "/")
    name = path.rsplit("/", 1)[-1] if path else ""
    return name or "source"


def _join_sentences(body: str, old: list[str], new: list[str]) -> str:
    """Put rewritten sentences back into the body, preserving separators."""
    if not old:
        return body
    out = body
    # Replace left to right so earlier sentences are not re-matched.
    cursor = 0
    pieces: list[str] = []
    for src, dst in zip(old, new):
        at = out.find(src, cursor)
        if at == -1:
            return "".join(new)
        pieces.append(out[cursor:at])
        pieces.append(dst)
        cursor = at + len(src)
    pieces.append(out[cursor:])
    return "".join(pieces)


def apply_pair(
    text: str,
    citations: list[dict[str, Any]] | None = None,
    chunks: list[dict[str, Any]] | None = None,
    *,
    allow_cortex: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """Flag off: the same text and the same citation list.

    Flag on: grounded text. When the text had citation markers, evidence
    citations whose index is no longer kept are removed. Web citations stay.
    ``chunks`` is the list ``[n]`` indexes (evidence hits). It defaults to
    the non-web citations.
    """
    citations = list(citations or [])
    if not cite_ground_enabled():
        return text, citations
    if chunks is None:
        chunks = [c for c in citations if not c.get("web")]
    result = ground(text, chunks, allow_cortex=allow_cortex)
    if not result["had_markers"]:
        return result["answer"], citations
    keep = set(result["kept_indexes"])
    web = [c for c in citations if c.get("web")]
    evid = [c for c in citations if not c.get("web")]
    kept_evid = [c for i, c in enumerate(evid, start=1) if i in keep]
    return result["answer"], web + kept_evid


__all__ = [
    "accept_indexes",
    "apply_pair",
    "cite_ground_enabled",
    "cosine",
    "ground",
    "lexical_overlap",
    "threshold_schedule",
]
