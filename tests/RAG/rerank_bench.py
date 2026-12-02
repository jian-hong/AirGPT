"""Record whether a rerank model is present. Does not load or download one.

When the model is absent the artifact says so and does not claim a quality
gain. This script does not write ``tests/RAG/results/*_latest.json`` (that
set is regenerated in CI). Pass ``--out`` to write a small JSON elsewhere.

    python tests/RAG/rerank_bench.py
    python tests/RAG/rerank_bench.py --out /tmp/rerank_blend.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rag.rerank import measure_payload  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Honest rerank measurement (no model download).")
    parser.add_argument("--out", default="", help="Write the JSON here. Does not touch results/*_latest.json.")
    args = parser.parse_args(argv)
    payload = measure_payload()
    text = json.dumps(payload, indent=2)
    if args.out:
        dest = Path(args.out)
        if dest.name.endswith("_latest.json"):
            print("refusing to write a *_latest.json; that name is reserved for the CI benches", file=sys.stderr)
            return 2
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text + "\n", encoding="utf-8")
    print(text)
    if payload.get("claimed_gain"):
        print("refusing to claim a quality gain", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
