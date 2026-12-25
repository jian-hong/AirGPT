"""A token that is removed stays removed, whatever another request does at the same time.

Three places took a token out of the table and then saved the file without holding
`_tokens_lock`. `_load_tokens` replaces the table from the file under that lock, so a
reload by another request between the removal and the save put the token back in the
file. Two of them mattered: withdrawing a token whose guest scope could not be written
(`_bind_scope`; a token with no scope is, in its own comment, a full-access device) and
revoking one (`revoke_token`). The third, dropping an expired token in `verify_token`,
holds the lock too, but a reload there drops the expired token anyway, so there is
nothing to show. Each test lets a second thread reload the file in exactly that gap.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import auth  # noqa: E402

TOK = "tok-race-0123456789"


@pytest.fixture()
def store(monkeypatch):
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    data = Path(tmp.name)
    saved_tokens = auth._tokens
    monkeypatch.setattr(auth, "DATA_DIR", data)
    monkeypatch.setattr(auth, "TOKENS_FILE", data / "auth_tokens.json")
    monkeypatch.setattr(auth, "TOKEN_META_FILE", data / "token_meta.json")
    try:
        yield data
    finally:
        auth._tokens = saved_tokens
        auth._revoked_tokens.discard(TOK)
        tmp.cleanup()


def _write(expires_at: float) -> None:
    auth.TOKENS_FILE.write_text(json.dumps({TOK: expires_at}), encoding="utf-8")
    auth._tokens = {TOK: expires_at}


def _reload_in_the_gap(monkeypatch) -> list[threading.Thread]:
    """Make the table call a reload from another thread right after a token is removed.
    If the caller holds the lock, the reload waits its turn and finds the saved file."""
    real_load = auth._load_tokens
    threads: list[threading.Thread] = []

    class ReloadAfterPop(dict):
        def pop(self, key, *default):
            out = super().pop(key, *default)
            if not threads:
                done = threading.Event()
                t = threading.Thread(target=lambda: (real_load(), done.set()), daemon=True)
                threads.append(t)
                t.start()
                done.wait(0.5)  # times out when the caller holds the lock: correct
            return out

    def load_then_arm():
        real_load()
        if not threads:
            auth._tokens = ReloadAfterPop(auth._tokens)

    monkeypatch.setattr(auth, "_load_tokens", load_then_arm)
    auth._tokens = ReloadAfterPop(auth._tokens)
    return threads


def _on_disk() -> dict:
    return json.loads(auth.TOKENS_FILE.read_text(encoding="utf-8"))


def _settle(threads) -> None:
    for t in threads:
        t.join(5)


def test_a_withdrawn_token_without_a_scope_stays_withdrawn(store, monkeypatch):
    _write(time.time() + 3600)

    def acl_fails(_mutate):
        raise OSError("disk full")

    monkeypatch.setattr(auth, "_update_acl_map", acl_fails)
    threads = _reload_in_the_gap(monkeypatch)
    with pytest.raises(OSError):
        auth._bind_scope(TOK, {"session_id": 7})
    _settle(threads)
    assert TOK not in _on_disk(), "a token with no scope came back in the token file"
    assert TOK not in auth._tokens


def test_a_revoked_token_stays_out_of_the_file(store, monkeypatch):
    _write(time.time() + 3600)
    threads = _reload_in_the_gap(monkeypatch)
    out = auth.revoke_token(TOK)
    assert out.get("ok") is not False
    _settle(threads)
    assert TOK not in _on_disk(), "a revoked token came back in the token file"
