"""Host notification queue for an event the caller already classified.

AirGPT does not decide that work is done or that approval is needed. It stores
a title for one of two metadata values and nothing else.

Design credit: Orca companion and Rakazo expo-push (burst cooldown and a permission-free local queue; no upstream lines copied).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

FLAG = "AIRGPT_PUSH"
WINDOW_S = 30.0
_ON = frozenset({"1", "true", "yes", "on"})
_TITLES = {
    "waiting": "Waiting on you",
    "finished": "Agent finished",
}
_QUEUE_NAME = "push_queue.json"

_lock = threading.Lock()
_clock = time.monotonic
_last: dict[str, float] = {}


def enabled() -> bool:
    """True only when AIRGPT_PUSH is explicitly on. Default is off."""
    return (os.environ.get(FLAG) or "").strip().lower() in _ON


def set_clock(clock) -> None:
    """Tests inject a clock. Production uses a monotonic clock. Never sleeps."""
    global _clock
    _clock = clock


def reset() -> None:
    """Drop the in-memory cooldown. The queue file is left for the data dir."""
    with _lock:
        _last.clear()


def _queue_path() -> Path:
    override = (os.environ.get("AIRGPT_DATA_DIR") or "").strip()
    if override:
        root = Path(override).expanduser()
    else:
        from config import DATA_DIR

        root = Path(DATA_DIR)
    return root / _QUEUE_NAME


def _read_titles() -> list[str]:
    path = _queue_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    titles = data.get("titles") if isinstance(data, dict) else None
    if not isinstance(titles, list):
        return []
    return [item for item in titles if isinstance(item, str)]


def _write_titles(titles: list[str]) -> None:
    path = _queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"titles": titles}), encoding="utf-8")
    os.replace(tmp, path)


def notify(data: object) -> tuple[int, dict]:
    """Store one title for a closed kind, or refuse. Extra fields are ignored.

    The response is built here. The caller's object is never returned or written.
    """
    if not enabled():
        return 403, {"sent": False, "reason": "flag_off"}
    kind = data.get("kind") if isinstance(data, dict) else None
    title = _TITLES.get(kind) if isinstance(kind, str) else None
    if title is None:
        return 400, {"sent": False, "reason": "unknown_kind"}
    with _lock:
        now = float(_clock())
        prev = _last.get(kind)
        if prev is not None and (now - prev) < WINDOW_S:
            return 200, {"sent": False, "reason": "cooldown"}
        titles = _read_titles()
        titles.append(title)
        _write_titles(titles)
        _last[kind] = now
    return 200, {"sent": True, "title": title}


def pending() -> dict:
    """Stored titles and nothing else."""
    with _lock:
        return {"titles": _read_titles()}
