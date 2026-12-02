"""P11: the effort matrix is the bridge-hop table retrieve already uses.

The UI prints the same three integers. Neither side invents a score.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from rag.effort_matrix import rows

ROOT = Path(__file__).resolve().parents[1]
RETRIEVE = ROOT / "rag" / "retrieve.py"
INSIGHTS = ROOT / "ui" / "insights_ui.js"


def hops_in_retrieve_source() -> dict[str, int]:
    text = RETRIEVE.read_text(encoding="utf-8")
    found = re.findall(r"max_hops\s*=\s*(\{[^}]+\})\s*\[", text)
    assert len(found) == 1, found
    table = ast.literal_eval(found[0])
    assert set(table) >= {"basic", "high", "max"}
    return {str(k): int(v) for k, v in table.items()}


def test_rows_match_retrieve_bridge_hops():
    table = hops_in_retrieve_source()
    got = rows()
    assert [r["depth"] for r in got] == ["basic", "high", "max"]
    assert {r["depth"]: r["bridge_hops"] for r in got} == {
        d: table[d] for d in ("basic", "high", "max")
    }
    for r in got:
        assert set(r) == {"depth", "bridge_hops"}
        assert isinstance(r["bridge_hops"], int)
        assert "score" not in r


def test_insights_ui_renders_the_same_three_rows():
    js = INSIGHTS.read_text(encoding="utf-8")
    assert "Bridge hops" in js
    assert "rag-effort" in js
    for depth, n in {r["depth"]: r["bridge_hops"] for r in rows()}.items():
        assert re.search(rf"depth:\s*'{depth}',\s*bridge_hops:\s*{n}\b", js), (depth, n)
