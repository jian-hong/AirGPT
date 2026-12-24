"""AIRGPT-UI-01: a stopped app states why Open is missing, in visible text.

The Playwright spec lives at tests/ui/test_apps_hub_disabled.spec.ts (same checks).
This module is what CI and a local pytest run can execute. The browser case
starts clipdrop.Handler on loopback with apps_hub.status stubbed; no model call.
"""
from __future__ import annotations

import os
import re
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
from tests.ui.stub_apps import stopped_openforge_status  # noqa: E402

PAGE = (ROOT / "index.html").read_text(encoding="utf-8")


def test_source_shows_reason_not_a_disabled_open():
    assert "function appsHubBlockedHtml" in PAGE
    assert "Check again" in PAGE
    assert "Not running, and AirGPT cannot start it" in PAGE
    assert "ah-blocked-reason" in PAGE
    assert 'disabled title="Not running, and AirGPT cannot start it' not in PAGE


def test_scanning_times_out_to_a_visible_reason():
    start = PAGE.find("async function openModelMenuFull")
    assert start != -1
    nxt = PAGE.find("\nfunction showPricingModal", start)
    body = PAGE[start:nxt if nxt != -1 else start + 4000]
    assert "Scan again" in body
    assert "No local models found. Add a model or check Ollama" in body
    assert "10000" in body or "10 * 1000" in body or "10e3" in body


@pytest.fixture
def apps_hub_url(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRGPT_NO_BROWSER", "1")
    monkeypatch.setenv("AIRGPT_DATA_DIR", str(tmp_path / "data"))
    import apps_hub
    import clipdrop

    monkeypatch.setattr(apps_hub, "status", stopped_openforge_status)
    # The first-run legal gate covers the whole page. This test is about the hub,
    # so start as a user who already accepted (tests/test_legal_* cover the gate).
    real_status = clipdrop._legal_status
    monkeypatch.setattr(
        clipdrop, "_legal_status",
        lambda is_host: {**real_status(is_host), "accepted": True},
    )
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
def test_stopped_app_explains_itself(apps_hub_url):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            page.goto(apps_hub_url, wait_until="domcontentloaded", timeout=20000)
            for sel in ("#loginSkip", "button:has-text('Continue')", "button:has-text('Enter')"):
                loc = page.locator(sel)
                if loc.count() and loc.first.is_visible():
                    try:
                        loc.first.click(timeout=1500)
                    except Exception:
                        pass
            page.locator("#navLocalPorts").wait_for(state="visible", timeout=15000)
            page.get_by_role("button", name=re.compile(r"Apps")).click()
            card = page.locator('.apps-hub-card[data-app="openforge"]')
            expect(card).to_be_visible(timeout=15000)
            expect(card.locator("button:disabled")).to_have_count(0)
            expect(card.get_by_text(re.compile(r"not running", re.I))).to_be_visible()
            card.get_by_role("button", name="Check again").click()
            expect(card.locator(".ah-dot")).to_have_attribute("title", re.compile(r".+"))
        finally:
            browser.close()
