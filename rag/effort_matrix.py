"""Effort by retrieval depth: the bridge-hop cap each depth actually uses.

The numbers are the ``max_hops`` table in ``rag.retrieve._search`` (basic, high,
max). This module does not score a question and does not call a model. If that
table changes, ``rows()`` changes with it.
"""
from __future__ import annotations

import ast
import inspect

from rag import retrieve

_DEPTHS = ("basic", "high", "max")


def _hop_dict_from_source(src: str) -> dict[str, int]:
    """The dict literal assigned to ``max_hops`` and then indexed by depth."""
    tree = ast.parse(src)
    found: dict[str, int] | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "max_hops" not in names:
            continue
        val = node.value
        if isinstance(val, ast.Subscript):
            val = val.value
        if not isinstance(val, ast.Dict):
            continue
        out: dict[str, int] = {}
        for key, value in zip(val.keys, val.values):
            if key is None:
                continue
            k = ast.literal_eval(key)
            v = ast.literal_eval(value)
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                out[k] = v
        if out:
            found = out
    if not found:
        raise RuntimeError("rag.retrieve._search has no max_hops depth table")
    return found


def bridge_hops_by_depth() -> dict[str, int]:
    """Bridge hops keyed by depth, read from the retrieve function that uses them."""
    return _hop_dict_from_source(inspect.getsource(retrieve._search))


def rows() -> list[dict[str, object]]:
    """Three rows, one per depth, carrying only the hop cap retrieve uses."""
    hops = bridge_hops_by_depth()
    missing = [d for d in _DEPTHS if d not in hops]
    if missing:
        raise RuntimeError("retrieve bridge hops missing " + ", ".join(missing))
    return [{"depth": d, "bridge_hops": int(hops[d])} for d in _DEPTHS]
