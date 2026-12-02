"""Offline Apps hub fixture: OpenForge is stopped and AirGPT cannot start it."""

STOPPED_OPENFORGE = {
    "id": "openforge",
    "name": "OpenForge",
    "port": 8765,
    "url": "http://127.0.0.1:8765/",
    "kind": "detect",
    "open": "browser",
    "running": False,
    "healthy": False,
    "managed": False,
    "can_start": False,
    "launch_hint": "python -m openforge",
}


def stopped_openforge_status():
    return {
        "ok": True,
        "version": 0,
        "apps": [dict(STOPPED_OPENFORGE)],
        "port_conflicts_in_registry": [],
        "note": "stub: one stopped app",
    }
