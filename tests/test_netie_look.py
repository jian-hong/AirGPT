"""AirGPT has the colours, the type and the sizes of the other Netie apps (ui/netie.css).

The values come from ui/look.css of Netie Crew. A test there holds the switcher to them, the switcher's copy here is held by
its SHA-256 (test_suite_bar.py), and this file holds ui/netie.css to that copy. So a colour that changes in Crew is noticed
here when the next copy is taken.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "ui" / "netie.css").read_text(encoding="utf-8")
BAR = (ROOT / "ui" / "netie-bar" / "netie-bar.js").read_text(encoding="utf-8")
PAGE = (ROOT / "index.html").read_text(encoding="utf-8")


def _tokens(selector: str) -> dict[str, str]:
    block = re.search(re.escape(selector) + r"\{(.*?)\n\}", CSS, re.S)
    assert block, selector
    return dict(re.findall(r"--nt-([a-z0-9-]+):([^;]+);", block[1]))


DARK = _tokens(":root")
LIGHT = {**DARK, **_tokens("body.theme-light")}


@pytest.mark.parametrize("name,ours", [("LIGHT", LIGHT), ("DARK", DARK)])
def test_the_colours_are_those_of_the_switcher(name, ours):
    theirs = dict(re.findall(r'"?([a-z0-9-]+)"?: "([^"]+)"', re.search(rf"const {name} = \{{(.*?)\}};", BAR)[1]))
    shade = theirs.pop("shade")
    assert len(theirs) > 8
    plain = {k: v.replace(" ", "") for k, v in ours.items()}
    assert {k: plain[k] for k in theirs} == {k: v.replace(" ", "") for k, v in theirs.items()}
    assert shade.replace(" ", "") in plain["shade"]


def test_the_type_is_the_same_file_under_the_same_name():
    family = re.search(r'font: 400 14px/1\.4 ("[^"]+")', BAR)[1]
    assert f"--airgpt-font:{family}," in CSS
    fonts = (ROOT / "ui/vendor/fonts/fonts.css").read_text(encoding="utf-8")
    assert fonts.count(f"font-family:{family};") == 2


def test_only_the_six_sizes_and_three_weights():
    assert set(re.findall(r"font-size:([\d.]+)px", CSS)) == {"12", "13", "14", "15", "20", "28"}
    assert set(re.findall(r"font-weight:(\d+)", CSS)) <= {"400", "500", "600"}
    assert not re.search(r"font:\s*\d+ (?!12px)", CSS)


def _light(colour: str) -> float:
    c = colour.lstrip("#")
    c = "".join(x * 2 for x in c) if len(c) == 3 else c
    parts = [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


@pytest.mark.parametrize("look", [LIGHT, DARK], ids=["light", "dark"])
def test_words_can_be_read_on_every_ground(look):
    pairs = [(ink, ground) for ink in ("ink", "mute", "main", "ask", "bad", "good") for ground in ("ground", "sheet", "lift", "raise")]
    pairs += [("on-fill", "fill"), ("on-fill", "fill-2"), ("ink", "mine"), ("ink", "soft")]
    weak = []
    for a, b in pairs:
        x, y = sorted((_light(look[a]), _light(look[b])))
        if (y + 0.05) / (x + 0.05) < 4.5:
            weak.append((a, b, round((y + 0.05) / (x + 0.05), 2)))
    assert weak == []


def test_the_look_is_there_before_the_first_picture_of_the_page():
    head = PAGE[:PAGE.index("</head>")]
    sheets = re.findall(r'<link rel="stylesheet" href="(/ui/[\w./-]+)"', head)
    assert sheets.index("/ui/netie.css") > max(sheets.index(s) for s in ("/ui/tokens.css", "/ui/base.css", "/ui/phone.css", "/ui/touch.css", "/ui/menu.css", "/ui/helpers.css"))
    assert '<script src="/ui/theme.js"></script>' in head and '<script src="/ui/netie-bar/netie-bar.js"></script>' in head
    assert PAGE.index("<script>AirTheme.put(AirTheme.chosen())</script>") < PAGE.index('id="shell"')
