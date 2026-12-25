"""AIRGPT-UI-03 phase 1: styles moved out of index.html, results unchanged.

Structural checks read the files and GET the page. They do not need a browser.
tests/ui/test_css_extraction.spec.ts is the Playwright screenshot gate.
Offline clipdrop.Handler, no model call.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

from tests.ui.pw_sync import playwright_sync_api_available  # noqa: E402

PAGE = (ROOT / "index.html").read_text(encoding="utf-8")
TOKENS = (ROOT / "ui" / "tokens.css").read_text(encoding="utf-8")
BASE = (ROOT / "ui" / "base.css").read_text(encoding="utf-8")
COMPONENTS = (ROOT / "ui" / "components.css").read_text(encoding="utf-8")

# Exact edits applied to the first style block. Counts are part of the gate.
REPLACEMENTS = [
    ("--bg:#0a0a0a", "--bg:var(--airgpt-background)", 1),
    ("--surface:rgba(17,17,17,.72)", "--surface:var(--airgpt-card)", 1),
    ("--line:rgba(255,255,255,.12)", "--line:var(--airgpt-border)", 1),
    ("--muted:#8a8a8a", "--muted:var(--airgpt-muted)", 1),
    ("--accent:#ffffff", "--accent:var(--airgpt-accent)", 1),
    ("--warn:#e8b84a", "--warn:var(--airgpt-warning)", 1),
    ("--fail:#e06c6c", "--fail:var(--airgpt-destructive)", 1),
    ("--ok:#3dd68c", "--ok:var(--airgpt-success)", 2),
    ('--mono:"IBM Plex Mono",ui-monospace,monospace', "--mono:var(--airgpt-font-mono)", 1),
    ('--sans:"DM Sans",system-ui,-apple-system,sans-serif', "--sans:var(--airgpt-font)", 1),
    ("--topbar-h:52px", "--topbar-h:var(--airgpt-topbar-height)", 1),
    ("--radius:8px", "--radius:var(--airgpt-radius)", 1),
    ("--composer-radius:26px", "--composer-radius:var(--airgpt-radius-composer)", 1),
    ("--composer-top-radius:16px", "--composer-top-radius:var(--airgpt-radius-composer-top)", 1),
    ("--bump-height:34px", "--bump-height:var(--airgpt-bump-height)", 1),
    ("--bg:#0b0b0c", "--bg:var(--airgpt-background)", 1),
    ("--surface:rgba(18,18,20,.82)", "--surface:var(--airgpt-card)", 1),
    ("--line:rgba(212,196,168,.14)", "--line:var(--airgpt-border)", 1),
    ("--muted:#9a958c", "--muted:var(--airgpt-muted)", 1),
    ("--accent:#e8e0d4", "--accent:var(--airgpt-accent)", 1),
    ("--warn:#d4a574", "--warn:var(--airgpt-warning)", 1),
    ("--bg:#f5f4ef", "--bg:var(--airgpt-background)", 1),
    ("--surface:#ffffff", "--surface:var(--airgpt-card)", 1),
    ("--line:rgba(0,0,0,.1)", "--line:var(--airgpt-border)", 1),
    ("--muted:#555555", "--muted:var(--airgpt-muted)", 1),
    ("--accent:#1a1a1a", "--accent:var(--airgpt-accent)", 1),
    ("--ok:#167a4c", "--ok:var(--airgpt-success)", 1),
    ("--warn:#8a6200", "--warn:var(--airgpt-warning)", 1),
    ("--fail:#b42318", "--fail:var(--airgpt-destructive)", 1),
    ("outline:2px solid rgba(120,200,255,.6)", "outline:2px solid var(--airgpt-ring)", 1),
    (
        "font-family:var(--sans);font-size:14px;overflow:hidden",
        "font-family:var(--sans);font-size:var(--airgpt-text-base);overflow:hidden",
        1,
    ),
    (
        "font:inherit;font-size:11px;cursor:pointer;font-weight:500",
        "font:inherit;font-size:var(--airgpt-text-xs);cursor:pointer;font-weight:500",
        2,
    ),
    (
        "border-radius:var(--radius);background:transparent;color:var(--text);font-size:16px;cursor:pointer;padding:0",
        "border-radius:var(--radius);background:transparent;color:var(--text);font-size:var(--airgpt-text-lg);cursor:pointer;padding:0",
        1,
    ),
    ("padding:36px 16px;font-size:13px", "padding:36px 16px;font-size:var(--airgpt-text-md)", 1),
    (
        "border-radius:10px;font-size:12px;line-height:1.45;max-width:min(640px,calc(100vw - 32px))",
        "border-radius:10px;font-size:var(--airgpt-text-sm);line-height:1.45;max-width:min(640px,calc(100vw - 32px))",
        1,
    ),
    (
        "width:36px;height:36px",
        "width:var(--airgpt-control-height);height:var(--airgpt-control-height)",
        5,
    ),
    (
        "min-width:36px;min-height:36px",
        "min-width:var(--airgpt-control-height);min-height:var(--airgpt-control-height)",
        3,
    ),
    (
        ".composer button{width:40px;height:40px",
        ".composer button{width:var(--airgpt-control-height-lg);height:var(--airgpt-control-height-lg)",
        3,
    ),
]

CLASS_FOR_STYLE = {
    "display:none": "ag-hide",
    "border-top:0;padding-top:0": "ag-section-flush",
    "margin-bottom:8px": "ag-mb-8",
    "margin-top:10px": "ag-mt-10",
    "margin:0 0 8px": "ag-m-008",
}
# Scripts show these by clearing element.style.display. A class would stay hidden.
KEEP_DISPLAY_NONE_IDS = ("projectsSection", "tunnelPasscodeBtn", "ghDisconnectBtn")


UI03_COMMIT = "0898d9eb6727b7bf9e4ae34400cbb37b1bda44af"


def _git_show(ref: str) -> str | None:
    try:
        data = subprocess.check_output(
            ["git", "show", f"{ref}:index.html"],
            cwd=ROOT,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return None
    return data.decode("utf-8")


def base_index() -> str:
    for ref in ("767a79a1083257bf4ab3cdaec35d8b87201bd7a6",):
        text = _git_show(ref)
        if text and "<style" in text.lower():
            return text
    raise AssertionError("base index.html with style blocks is not in git")


def style_blocks(html: str) -> list[str]:
    blocks = []
    low = html.lower()
    i = 0
    while True:
        start = low.find("<style", i)
        if start < 0:
            break
        gt = html.find(">", start)
        end = low.find("</style>", gt)
        blocks.append(html[gt + 1 : end])
        i = end + len("</style>")
    return blocks


def script_tags(html: str) -> list[str]:
    return re.findall(r"<script\b[^>]*>.*?</script>", html, flags=re.I | re.S)


def html_outside_scripts(html: str) -> str:
    return re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.I | re.S)


def test_no_style_tags_in_index():
    assert re.findall(r"<style[ >]", PAGE, flags=re.I) == []


def test_link_order_matches_the_old_cascade():
    tokens = PAGE.find('href="/ui/tokens.css"')
    base = PAGE.find('href="/ui/base.css"')
    phone = PAGE.find('href="/ui/phone.css"')
    touch = PAGE.find('href="/ui/touch.css"')
    icons = PAGE.find('href="/ui/icons.css"')
    components = PAGE.find('href="/ui/components.css"')
    assert -1 not in (tokens, base, phone, touch, icons, components)
    assert tokens < base < phone < touch < icons < components


def test_extracted_css_contains_the_old_rules():
    blocks = style_blocks(base_index())
    assert len(blocks) == 2
    expected = blocks[0]
    for old, new, count in REPLACEMENTS:
        assert expected.count(old) == count, old
        expected = expected.replace(old, new)
    assert BASE == expected
    assert COMPONENTS.startswith(blocks[1])
    # Every old rule selector still occurs in the linked sheets.
    for block, sheet in ((blocks[0], BASE), (blocks[1], COMPONENTS)):
        for sel in re.findall(r"([^{}]+)\{", block):
            sel = sel.strip()
            if not sel or sel.startswith("/*"):
                continue
            assert sel in sheet or sel in BASE or sel in COMPONENTS


def test_tokens_are_defined_and_used():
    literals = {
        "--airgpt-background:#0a0a0a;",
        "--airgpt-card:rgba(17,17,17,.72);",
        "--airgpt-muted:#8a8a8a;",
        "--airgpt-accent:#ffffff;",
        "--airgpt-border:rgba(255,255,255,.12);",
        "--airgpt-ring:rgba(120,200,255,.6);",
        "--airgpt-success:#3dd68c;",
        "--airgpt-warning:#e8b84a;",
        "--airgpt-destructive:#e06c6c;",
        "--airgpt-radius:8px;",
        "--airgpt-font:\"DM Sans\",system-ui,-apple-system,sans-serif;",
        "--airgpt-text-xs:11px;",
        "--airgpt-text-sm:12px;",
        "--airgpt-text-md:13px;",
        "--airgpt-text-base:14px;",
        "--airgpt-text-lg:16px;",
        "--airgpt-control-height:36px;",
        "--airgpt-control-height-lg:40px;",
        "--airgpt-topbar-height:52px;",
        "--airgpt-bump-height:34px;",
    }
    for item in literals:
        assert item in TOKENS
    assert "body.theme-light" in TOKENS and "--airgpt-background:#f5f4ef;" in TOKENS
    assert "body.theme-classyblack" in TOKENS and "--airgpt-background:#0b0b0c;" in TOKENS
    used = {
        "--bg:var(--airgpt-background)",
        "--surface:var(--airgpt-card)",
        "--line:var(--airgpt-border)",
        "--muted:var(--airgpt-muted)",
        "--accent:var(--airgpt-accent)",
        "--ok:var(--airgpt-success)",
        "--warn:var(--airgpt-warning)",
        "--fail:var(--airgpt-destructive)",
        "--sans:var(--airgpt-font)",
        "--radius:var(--airgpt-radius)",
        "var(--airgpt-ring)",
        "var(--airgpt-text-base)",
        "var(--airgpt-control-height)",
        "var(--airgpt-topbar-height)",
    }
    for item in used:
        assert item in BASE


def test_repeated_inline_styles_use_matching_classes():
    outside = html_outside_scripts(PAGE)
    # Sample: the class declaration equals the old inline declaration.
    assert ".ag-mb-8{margin-bottom:8px}" in COMPONENTS
    assert ".ag-section-flush{border-top:0;padding-top:0}" in COMPONENTS
    assert ".ag-mt-10{margin-top:10px}" in COMPONENTS
    assert ".ag-m-008{margin:0 0 8px}" in COMPONENTS
    assert ".ag-hide{display:none}" in COMPONENTS
    assert 'class="hint ag-mb-8"' in outside
    assert 'class="settings-section ag-section-flush"' in outside
    assert 'class="sc-connect-actions ag-mt-10"' in outside
    assert 'class="hint ag-m-008"' in outside
    for value, cls in CLASS_FOR_STYLE.items():
        found = re.findall(r'style="' + re.escape(value) + r'"', outside)
        if value == "display:none":
            assert len(found) == len(KEEP_DISPLAY_NONE_IDS)
            for el_id in KEEP_DISPLAY_NONE_IDS:
                assert f'id="{el_id}"' in outside
                assert f'id="{el_id}" style="display:none"' in outside or (
                    f'id="{el_id}"' in outside and 'style="display:none"' in outside
                )
            continue
        assert found == [], value
        assert cls in outside


def _without_legal_gate(script: str) -> str:
    """The guest lane inserted the clickwrap into the existing boot script."""
    start = script.find("/* ---- LEGAL-02: first-run clickwrap")
    boot = script.find("async function bootApp(force){")
    if start >= 0 and boot > start:
        script = script[:start] + script[boot:]
    return script.replace("  await ensureLegalGate();\n", "")


def test_scripts_and_onclick_are_unchanged():
    # This checks that the UI-03 commit moved styles only. It compares that commit with its
    # parent: comparing with today's page would forbid every later script change.
    old = base_index()
    moved = _git_show(UI03_COMMIT)
    assert moved, "the UI-03 commit is not in git"
    old_scripts = script_tags(old)
    new_scripts = [_without_legal_gate(s) for s in script_tags(moved)]
    assert new_scripts == old_scripts
    old_clicks = re.findall(r'onclick\s*=\s*(?:"[^"]*"|\'[^\']*\')', old)
    new_clicks = re.findall(r'onclick\s*=\s*(?:"[^"]*"|\'[^\']*\')', moved)
    assert new_clicks == old_clicks
    assert len(new_clicks) > 100


def test_every_onclick_names_a_function_the_page_defines():
    """The move compared the scripts with the page before it. The page has changed since, so what
    is checked now is the part that breaks: a button whose function is gone."""
    code = PAGE + "".join(p.read_text(encoding="utf-8") for p in sorted((ROOT / "ui").glob("*.js")))
    code += "".join(p.read_text(encoding="utf-8") for p in sorted((ROOT / "OpenIDE" / "ui").glob("*.js")))
    clicks = re.findall(r'\bonclick="([^"]*)"', html_outside_scripts(PAGE))
    assert len(clicks) > 100
    missing = set()
    for raw in clicks:
        for name in re.findall(r"(?<![\w.$])([A-Za-z_]\w*)\s*\(", raw):
            if name in {"if", "setTimeout", "confirm"}:
                continue
            if not re.search(r"function\s+" + name + r"\b|\b" + name + r"\s*=", code):
                missing.add(name)
    assert missing == set()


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


def test_served_page_has_no_style_tags_and_ships_the_sheets(airgpt_url):
    with urlopen(airgpt_url + "/", timeout=20) as res:
        body = res.read().decode("utf-8")
        assert res.status == 200
    assert len(re.findall(r"<style[ >]", body, flags=re.I)) == 0
    for path in ("/ui/tokens.css", "/ui/base.css", "/ui/components.css"):
        with urlopen(airgpt_url + path, timeout=20) as res:
            text = res.read().decode("utf-8")
            assert res.status == 200
            assert len(text) > 50
    assert "--airgpt-background:#0a0a0a" in urlopen(airgpt_url + "/ui/tokens.css", timeout=20).read().decode()


@pytest.mark.skipif(
    not playwright_sync_api_available(),
    reason="playwright.sync_api not installed (tests/playwright is not the SDK)",
)
def test_browser_style_count_and_handlers(airgpt_url):
    """Same structural checks as the Playwright spec, when the SDK is installed."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            html = page.request.get(airgpt_url).text()
            assert len(re.findall(r"<style[ >]", html)) == 0
            page.goto(airgpt_url, wait_until="domcontentloaded", timeout=20000)
            missing = page.evaluate(
                """() => [...document.querySelectorAll('[onclick]')]
                  .flatMap(e => {
                    const raw = e.getAttribute('onclick') || '';
                    const names = [];
                    const re = /([A-Za-z_]\\w*)\\s*\\(/g;
                    let m;
                    while ((m = re.exec(raw))) {
                      if (raw[m.index - 1] === '.') continue;
                      if (m[1] === 'if') continue;
                      names.push(m[1]);
                    }
                    return names.filter(fn => typeof window[fn] !== 'function');
                  })"""
            )
            assert missing == []
        finally:
            browser.close()
