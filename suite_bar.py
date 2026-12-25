"""The Netie apps of this install, for the switcher at the top left (GET /suite.json).

The contract is docs/SUITE.md in the Netie Crew repo. One file lists the apps, and an owner fills it on Crew's page
"Netie apps". It is AIRGPT_SUITE_FILE (environment or env.local), else suite.json in AirGPT's data folder; the Crew that
AirGPT starts is told to use the same one (apps_hub.py). suite_list.py reads and checks it: a copy, never edited here.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import crew_link
import suite_list

HERE = "airgpt"
NOTHING: dict[str, Any] = {"here": HERE, "apps": []}
_health = suite_list.Health()


def file() -> Path:
    from config import DATA_DIR
    from settings import _parse_env

    raw = (os.environ.get("AIRGPT_SUITE_FILE") or _parse_env().get("AIRGPT_SUITE_FILE") or "").strip()
    return Path(raw).expanduser() if raw else DATA_DIR / "suite.json"


def answer(host: bool) -> dict[str, Any]:
    """What the page gets. Whoever is not on this PC sees what the owner opened to viewers, and no number."""
    apps = suite_list.read(file()).apps
    up = _health.look([a for a in apps if a.id != HERE])
    ask = host and any(a.id == "crew" for a in apps) and up.get("crew") is not False
    needs = {"crew": crew_link.needs()} if ask else {}
    return {"here": HERE, "apps": suite_list.public(apps, up, here=HERE, needs=needs, viewer=not host)}
