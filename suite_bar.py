"""The Netie apps of this install, for the switcher at the top left (GET /suite.json).

The contract is docs/SUITE.md in the Netie Crew repo. One file lists the apps, and an owner fills it on Crew's page
"Netie apps". It is AIRGPT_SUITE_FILE (environment or env.local), else suite.json in AirGPT's data folder; the Crew that
AirGPT starts is told to use the same one (apps_hub.py). suite_list.py reads and checks it: a copy, never edited here.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import crew_link
import suite_list

HERE = "airgpt"
NOTHING: dict[str, Any] = {"here": HERE, "apps": []}
_health = suite_list.Health()


def _named() -> str:
    from settings import _parse_env

    return (os.environ.get("AIRGPT_SUITE_FILE") or _parse_env().get("AIRGPT_SUITE_FILE") or "").strip()


def file() -> Path:
    import config

    return Path(_named()).expanduser() if _named() else config.DATA_DIR / "suite.json"


def answer(host: bool) -> dict[str, Any]:
    """What the page gets. Whoever is not on this PC sees what the owner opened to viewers, and no number."""
    apps = suite_list.read(file()).apps
    up = _health.look([a for a in apps if a.id != HERE], here=next((a for a in apps if a.id == HERE), None))
    ask = host and any(a.id == "crew" for a in apps) and up.get("crew") is not False
    needs = {"crew": crew_link.needs()} if ask else {}
    return {"here": HERE, "apps": suite_list.public(apps, up, here=HERE, needs=needs, viewer=not host)}


def offered(raw: bytes) -> tuple[int, dict[str, Any]]:
    """A list that an owner sends over from Crew on another computer (#apps= in the address, ui/suite.js). It is checked like
    the file and shown; only ``keep`` writes it, and that is the person's press."""
    try:
        body = json.loads(raw.decode("utf-8"))
        lines = body["apps"] if isinstance(body["apps"], list) else []
    except (ValueError, KeyError, TypeError):
        body, lines = {}, []
    apps: list[suite_list.App] = []
    for line in lines[: suite_list.MOST_LINES]:
        try:
            app = suite_list.clean_app(line)
        except suite_list.ListError:
            continue
        if all(a.id != app.id for a in apps):
            apps.append(app)
    if len(apps) < 2:
        return 400, {"ok": False, "error": "There is no list of Netie apps in this link."}
    if body.get("keep") is True:
        if _named():
            return 409, {"ok": False, "error": "This PC takes its list from the file in AIRGPT_SUITE_FILE. Change it there."}
        path = file()
        fresh = path.with_name("suite.json.new")
        fresh.write_text(json.dumps({"apps": [{"id": a.id, "name": a.name, "url": a.url, "about": a.about, "viewers": a.viewers} for a in apps]}, indent=2) + "\n", encoding="utf-8")
        if path.exists():
            os.replace(path, path.with_name("suite.json.before"))
        os.replace(fresh, path)
        return 200, {"ok": True}
    now = [(a.id, a.name, a.url, a.about, a.viewers) for a in suite_list.read(file()).apps]
    return 200, {"ok": True, "same": now == [(a.id, a.name, a.url, a.about, a.viewers) for a in apps], "apps": [{"id": a.id, "name": a.name, "url": a.url} for a in apps]}
