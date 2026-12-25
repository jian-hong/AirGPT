"""Which menu this PC shows: "business" (chat, files, projects, apps, settings) or "full".

New installs start with the business menu. An install that was already in use keeps the
full menu it had. One switch in Settings, General changes it; the choice is a small file
in the data folder, so it is not lost with a browser profile.
"""
from __future__ import annotations

import json

import db

CHOICES = ("business", "full")


def _file():
    return db.DATA_DIR / "menu_profile.json"


def _in_use() -> bool:
    """Has anyone used this install before? A page visit registers a device."""
    if not db.DB_PATH.is_file():
        return False
    try:
        with db._lock, db._connect() as conn:
            return any(conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in ("messages", "chat_sessions", "devices"))
    except Exception:
        return True  # cannot tell: change nothing for the person


def get() -> str:
    try:
        saved = json.loads(_file().read_text(encoding="utf-8")).get("menu")
        if saved in CHOICES:
            return saved
    except (OSError, ValueError, AttributeError):
        pass
    return set_("full" if _in_use() else "business")


def set_(menu: str) -> str:
    if menu not in CHOICES:
        raise ValueError("menu must be business or full")
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"menu": menu}) + "\n", encoding="utf-8")
    return menu
