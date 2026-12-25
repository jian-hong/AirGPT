"""Two or more versions of a chat from one point on, with one of them showing.

Editing a question, or asking for another answer, used to delete what was there. Now the
old rows are set aside: their session_id becomes minus the version's id, so every reader
of a chat (history for the model, export, share, search) sees only the version that is
showing, with no change of its own. Rows never change id, so order survives a swap.

A version starts after an `anchor`: the message before the first row that differs (0 for
the start of the chat). Later versions made inside a set-aside one stay with it.
"""
from __future__ import annotations

import sqlite3
import time

import db

_ready_for = ""


def _conn_ready(conn) -> None:
    global _ready_for
    where = str(db.DB_PATH) if hasattr(db, "DB_PATH") else str(db.DATA_DIR)
    if _ready_for != where:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "session_id INTEGER NOT NULL, anchor_id INTEGER NOT NULL, first_id INTEGER NOT NULL, created_at REAL NOT NULL)"
        )
        _ready_for = where


def set_aside(session_id: int, message_ids: list[int]) -> int:
    """Keep these rows of the chat as an older version. Returns the version id (0: nothing to keep)."""
    ids = sorted({int(i) for i in message_ids})
    if not ids or int(session_id) <= 0:
        return 0
    with db._lock, db._connect() as conn:
        _conn_ready(conn)
        prev = conn.execute("SELECT MAX(id) FROM messages WHERE session_id=? AND id<?", (session_id, ids[0])).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO chat_versions(session_id,anchor_id,first_id,created_at) VALUES(?,?,?,?)",
            (session_id, int(prev or 0), ids[0], time.time()),
        )
        vid = int(cur.lastrowid)
        conn.executemany("UPDATE messages SET session_id=? WHERE id=? AND session_id=?", [(-vid, i, session_id) for i in ids])
        conn.commit()
    return vid


def _points(conn, session_id: int) -> dict[int, list]:
    out: dict[int, list] = {}
    for r in conn.execute("SELECT * FROM chat_versions WHERE session_id=? ORDER BY first_id", (session_id,)):
        out.setdefault(int(r["anchor_id"]), []).append(r)
    return out


def _showing(conn, session_id: int, anchor: int) -> list[int]:
    return [int(r[0]) for r in conn.execute(
        "SELECT id FROM messages WHERE session_id=? AND id>? ORDER BY id", (session_id, anchor))]


def annotate(session_id: int, messages: list[dict]) -> list[dict]:
    """Put {"i", "n", "anchor"} on the first message of each part that has other versions."""
    here = {int(m["id"]): m for m in messages if m.get("kind") == "text"}
    with db._lock, db._connect() as conn:
        _conn_ready(conn)
        for anchor, kept in _points(conn, session_id).items():
            if anchor and not conn.execute("SELECT 1 FROM messages WHERE id=? AND session_id=?", (anchor, session_id)).fetchone():
                continue  # belongs to a part that is set aside now
            ids = _showing(conn, session_id, anchor)
            first = next((i for i in ids if i in here), 0)
            if not first:
                continue
            here[first]["version"] = {"i": 1 + sum(int(k["first_id"]) < ids[0] for k in kept), "n": len(kept) + 1, "anchor": anchor}
    return messages


def show(session_id: int, anchor: int, number: int) -> bool:
    """Bring version `number` (1 = oldest) back and set the one that is showing aside."""
    with db._lock, db._connect() as conn:
        _conn_ready(conn)
        kept = _points(conn, session_id).get(int(anchor)) or []
        ids = _showing(conn, session_id, int(anchor))
        if not kept or not ids:
            return False
        order = sorted([(int(k["first_id"]), int(k["id"])) for k in kept] + [(ids[0], 0)])
        if not 1 <= int(number) <= len(order):
            return False
        want = order[int(number) - 1][1]
        if not want:
            return True  # already showing
        cur = conn.execute(
            "INSERT INTO chat_versions(session_id,anchor_id,first_id,created_at) VALUES(?,?,?,?)",
            (session_id, int(anchor), ids[0], time.time()),
        )
        conn.executemany("UPDATE messages SET session_id=? WHERE id=?", [(-int(cur.lastrowid), i) for i in ids])
        conn.execute("UPDATE messages SET session_id=? WHERE session_id=?", (session_id, -want))
        conn.execute("DELETE FROM chat_versions WHERE id=?", (want,))
        conn.commit()
    return True


def message_ids(session_id: int) -> list[int]:
    """Rows set aside for this chat, so deleting the chat deletes them too."""
    with db._lock, db._connect() as conn:
        try:
            return [int(r[0]) for r in conn.execute(
                "SELECT id FROM messages WHERE session_id IN (SELECT -id FROM chat_versions WHERE session_id=?)", (session_id,))]
        except sqlite3.OperationalError:
            return []  # no version was ever made


def forget(session_id: int | None) -> None:
    with db._lock, db._connect() as conn:
        try:
            conn.execute("DELETE FROM chat_versions" + ("" if session_id is None else " WHERE session_id=?"),
                         () if session_id is None else (session_id,))
            conn.commit()
        except sqlite3.OperationalError:
            pass
