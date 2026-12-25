"""The page loads nothing from the internet, and the vendored copies are the pinned ones."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = ["index.html", "admin.html", "ui/onboarding.html"]


def _tool():
    spec = importlib.util.spec_from_file_location("vendor_ui", ROOT / "scripts" / "vendor_ui.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_vendored_files_match_the_recorded_hashes():
    assert _tool().problems() == []


def test_every_library_has_its_licence_and_a_notice():
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for lib in json.loads((ROOT / "ui/vendor/VENDOR.json").read_text(encoding="utf-8")):
        assert lib["notice"] in lib["files"], lib["package"]
        assert f"### {lib['package']} {lib['version']} (" in notices
        for name, digest in lib["files"].items():
            if name.endswith((".js", ".css")):
                assert digest in notices, name


def test_pages_name_no_outside_script_style_or_font():
    tag = re.compile(r"<(?:script|link|img|iframe)\b[^>]*\b(?:src|href)\s*=\s*[\"'](?:https?:)?//[^\"']+", re.I)
    for page in PAGES:
        assert tag.findall((ROOT / page).read_text(encoding="utf-8")) == [], page
    for css in (ROOT / "ui").glob("*.css"):
        assert not re.search(r"url\(\s*['\"]?(?:https?:)?//|@import", css.read_text(encoding="utf-8")), css.name
    ide = (ROOT / "OpenIDE/ui/openide.js").read_text(encoding="utf-8")
    assert "cdn." not in ide


def test_every_local_file_the_page_loads_exists():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    refs = set(re.findall(r"[\"'(](/ui/vendor/[\w./-]+\.(?:js|css))", html))
    refs |= set(re.findall(r"[\"'](/ui/vendor/[\w./-]+\.js)", (ROOT / "OpenIDE/ui/openide.js").read_text(encoding="utf-8")))
    assert len(refs) >= 7
    for r in refs:
        assert (ROOT / r.lstrip("/")).is_file(), r
