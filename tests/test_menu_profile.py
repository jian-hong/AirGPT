"""New installs get the business menu; an install already in use keeps the full one."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import db
import menu_profile

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "clipdrop.db")
    return tmp_path


def test_a_new_install_starts_with_the_business_menu(fresh):
    assert menu_profile.get() == "business"
    # and stays there once it is in use
    db.init_db()
    db.register_device("127.0.0.1", "pc", "ua")
    assert menu_profile.get() == "business"


def test_an_install_in_use_keeps_the_full_menu(fresh):
    db.init_db()
    db.register_device("127.0.0.1", "pc", "ua")
    assert menu_profile.get() == "full"


def test_the_switch_is_kept_and_junk_is_refused(fresh, monkeypatch):
    import settings

    monkeypatch.setattr(settings, "ENV_FILE", fresh / "env.local")
    assert settings.update_settings({"menu": "full"})["menu"] == "full"
    assert menu_profile.get() == "full"
    assert not (fresh / "env.local").exists(), "the menu is not a key: env.local is left alone"
    with pytest.raises(ValueError):
        settings.update_settings({"menu": "other"})
    (fresh / "menu_profile.json").write_text("{broken")
    assert menu_profile.get() in menu_profile.CHOICES


def test_business_apps_say_what_they_are_for():
    apps = {a["id"]: a for a in json.loads((ROOT / "apps_registry.json").read_text(encoding="utf-8"))["apps"]}
    for i in ("crew", "dropconvert"):
        assert apps[i]["audience"] == "business" and apps[i]["about"]
    import apps_hub

    got = {a["id"]: a for a in apps_hub.status()["apps"]}
    assert got["dropconvert"]["port"] == 8790 and not got["dropconvert"]["can_start"]
    assert got["crew"]["port"] == 8020 and got["crew"]["about"]


def test_no_other_file_still_gives_ltx2_the_port_of_crew():
    for f in ("ltx2_video.py", "docs/VIDEO_LTX2_PLAN.md"):
        text = (ROOT / f).read_text(encoding="utf-8")
        assert "8021" in text
        assert not re.search(r"(?:port|PORT)\W{1,8}8020", text), f
