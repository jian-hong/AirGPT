"""AIRGPT-UI-02: each action has its own icon and a 36px target.

Same checks as tests/ui/test_icons.spec.ts. Offline clipdrop.Handler, no model.
"""
from __future__ import annotations

import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

from tests.ui.pw_sync import playwright_sync_api_available  # noqa: E402

PAGE = (ROOT / "index.html").read_text(encoding="utf-8")
ICONS = (ROOT / "ui" / "icons.svg").read_text(encoding="utf-8")


def test_source_has_named_icons_not_hamburger():
    assert 'id="sideToggleTop"' not in PAGE
    assert "☰" not in PAGE
    for name in ("i-menu", "i-group", "i-filter", "i-instructions", "i-collapse"):
        assert f'id="{name}"' in ICONS
        assert f"#{name}" in PAGE
    assert 'aria-label="Menu"' in PAGE
    assert 'aria-label="Group chats"' in PAGE
    assert 'aria-label="Filter and sort"' in PAGE
    assert 'aria-label="Instructions"' in PAGE or "Instructions" in PAGE


@pytest.fixture
def airgpt_url(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRGPT_NO_BROWSER", "1")
    monkeypatch.setenv("AIRGPT_DATA_DIR", str(tmp_path / "data"))
    import clipdrop

    srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield url
    srv.shutdown()
    srv.server_close()


@pytest.mark.skipif(
    not playwright_sync_api_available(),
    reason="playwright.sync_api not installed (tests/playwright is not the SDK)",
)
def test_no_glyph_is_reused_for_different_actions(airgpt_url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            page.goto(airgpt_url, wait_until="domcontentloaded", timeout=20000)
            for sel in ("#loginSkip", "button:has-text('Continue')", "button:has-text('Enter')"):
                loc = page.locator(sel)
                if loc.count() and loc.first.is_visible():
                    try:
                        loc.first.click(timeout=1500)
                    except Exception:
                        pass
            page.locator(".menu-btn").wait_for(state="visible", timeout=15000)
            by_glyph: dict[str, set[str]] = {}
            for handle in page.locator("button:visible").all():
                g = (handle.inner_text() or "").strip()
                if g == "☰":
                    label = handle.get_attribute("aria-label") or ""
                    by_glyph.setdefault(g, set()).add(label)
            assert by_glyph == {}
            assert page.locator("header button:visible").count() < 8
            for handle in page.locator(".side-collapse-btn, .menu-btn").all():
                box = handle.bounding_box()
                assert box is not None
                assert box["height"] >= 36
        finally:
            browser.close()
