"""SEC-BASE-01: a joined guest is refused on every host-only prefix, over HTTP.

`clipdrop._HOST_ONLY_PREFIXES` is the deny-list that keeps a joined guest (a device
that scanned the QR and typed the passcode, so it holds a valid token) away from the
host's machine. Before this file, most entries were only proved by a static check that
the string is still in clipdrop.py and by a count. Neither notices if the gate in
`Handler._gate` is reordered, short-circuited, or skipped for one method.

This file starts the real `clipdrop.Handler` on 127.0.0.1 port 0, arms a passcode,
joins a guest, and sends GET and POST for every prefix (read at test time) as that
guest: tunnel `Host`, `CF-Connecting-IP`, and the real join token. Each must answer
403 with body exactly {"error": "host only"}.

Every host-control module the handlers import lazily is replaced in `sys.modules` by a
recorder before the server starts, and the module-level side effects (input notes,
Netie account, licence, export, restore, public tunnel) are swapped too. So a refusal
is proved by "the handler never ran", and the file is safe to run against code that
has a hole. A positive control proves the recorders are wired: the local host reaches
the stubbed `desktop_control.click` exactly once.

Harness: `GuestBoundaryBase` from test_guest_boundary.py (scratch data dir, auth files
inside it, server on 127.0.0.1 port 0, recorders for input_notes, netie_id,
app_license and _export_package).
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import clipdrop  # noqa: E402
from test_guest_boundary import HOST_ONLY_BODY, GuestBoundaryBase, _Recorder  # noqa: E402

METHODS = ("GET", "POST")

# Host-control modules the route handlers import inside the route. A recorder in
# sys.modules wins over the real file for every `import X` that runs after setUp.
HOST_CONTROL_MODULES = (
    "desktop_control",
    "desktop_playbook",
    "terminal_pty",
    "browser_mcp",
    "workspace_api",
)

# Representative subpath per prefix, checked against the handlers in clipdrop.py.
# A prefix not listed here gets the prefix itself, or prefix + "x" when it ends in "/".
# "/api/terminal/run" (named in the ticket) has no handler; "/api/terminal/exec" is
# the route that runs a command, so it is the one sent.
REPRESENTATIVE: dict[str, dict[str, str]] = {
    "/api/desktop": {"POST": "/api/desktop/act", "GET": "/api/desktop/observe"},
    "/api/terminal/": {"POST": "/api/terminal/exec", "GET": "/api/terminal/exec"},
    "/api/fs/": {"POST": "/api/fs/write", "GET": "/api/fs/tree"},
    "/api/workspace": {"POST": "/api/workspace/open", "GET": "/api/workspace/open"},
    "/api/git/": {"POST": "/api/git/checkout", "GET": "/api/git/checkout"},
    "/api/import": {"POST": "/api/import", "GET": "/api/import"},
    "/api/export": {"POST": "/api/export", "GET": "/api/export"},
    "/api/input-notes": {"POST": "/api/input-notes/start", "GET": "/api/input-notes/start"},
}

# A body that would drive the route if the gate let it through. Recorders catch it.
BODIES: dict[str, dict] = {
    "/api/desktop/act": {"kind": "click", "x": 1, "y": 1, "confirmed": True},
    "/api/terminal/exec": {"cmd": "echo SEC-BASE-01"},
    "/api/fs/write": {"path": "sec_base_01.txt", "content": "x"},
    "/api/git/checkout": {"branch": "sec-base-01"},
    "/api/restart-tunnel": {"confirm_public": True},
}


def _path_for(prefix: str, method: str) -> str:
    sent = REPRESENTATIVE.get(prefix, {}).get(method)
    if sent:
        return sent
    return prefix + "x" if prefix.endswith("/") else prefix


# The 27 prefixes on the list at master e9fc76b. The sweep covers this baseline AND the
# live list, so a new prefix is covered by construction and a prefix dropped from the
# list is still sent, and fails, instead of quietly leaving the sweep. Opening one of
# these to guests is a PRD decision (DR-0003), and it must change this line on purpose.
BASELINE_PREFIXES: tuple[str, ...] = (
    "/api/fs/", "/api/terminal/", "/api/workspace", "/api/git/", "/api/agents/",
    "/api/cortex/", "/api/workflows", "/api/invoke/", "/api/openide/", "/api/openvault/",
    "/api/openforge/", "/api/rag", "/api/github", "/api/engine", "/api/desktop",
    "/api/admin", "/api/audit", "/api/netie", "/api/input-notes", "/api/restart-tunnel",
    "/api/bundle", "/api/optimizers/", "/api/space/", "/api/agents", "/api/export",
    "/api/import", "/api/push/",
)


def swept_prefixes() -> list[str]:
    live = list(clipdrop._HOST_ONLY_PREFIXES)
    return live + [p for p in BASELINE_PREFIXES if p not in live]


def request_plan() -> list[tuple[str, str, str]]:
    """(prefix, method, path) for every live and baseline prefix, both methods."""
    return [(p, m, _path_for(p, m)) for p in swept_prefixes() for m in METHODS]


class GuestHostOnlyHttpTest(GuestBoundaryBase):
    def setUp(self):
        # Recorders go in before the server starts (super().setUp starts it).
        self.modules = {name: _Recorder() for name in HOST_CONTROL_MODULES}
        mods = mock.patch.dict(sys.modules, self.modules)
        mods.start()
        self.addCleanup(mods.stop)

        self.restore_calls: list[int] = []
        self.tunnel_calls: list[int] = []

        def _fake_restore(_blob):
            self.restore_calls.append(1)
            return 200, {"ok": True}

        def _fake_tunnel():
            self.tunnel_calls.append(1)

        for name, fake in (("_restore_package", _fake_restore), ("enable_public_tunnel", _fake_tunnel)):
            p = mock.patch.object(clipdrop, name, fake)
            p.start()
            self.addCleanup(p.stop)

        super().setUp()
        self._arm()

    # ----- helpers -----------------------------------------------------------------
    def _sweep(self) -> list[tuple[str, str, str, int, dict]]:
        out = []
        for prefix, method, path in request_plan():
            body = BODIES.get(path, {}) if method == "POST" else None
            code, _h, payload = self._call(method, path, self._guest(), body)
            out.append((prefix, method, path, code, payload))
        return out

    def _host_control_calls(self) -> dict[str, list]:
        calls = {name: rec.calls for name, rec in self.modules.items()}
        calls["input_notes"] = self.notes.calls
        calls["netie_id"] = self.netie.calls
        calls["app_license"] = self.lic.calls
        calls["_export_package"] = self.export_calls
        calls["_restore_package"] = self.restore_calls
        calls["enable_public_tunnel"] = self.tunnel_calls
        return calls

    # ----- tests -------------------------------------------------------------------
    def test_joined_guest_is_refused_on_every_host_only_prefix(self):
        results = self._sweep()
        self.assertEqual(len(results), 2 * len(swept_prefixes()))
        for prefix, method, path, code, payload in results:
            with self.subTest(prefix=prefix, method=method, path=path):
                self.assertEqual(code, 403, f"{method} {path}: {payload}")
                self.assertEqual(payload, HOST_ONLY_BODY, f"{method} {path}")

    def test_no_host_control_module_ran_for_a_guest(self):
        self._sweep()
        ran = {name: calls for name, calls in self._host_control_calls().items() if calls}
        self.assertEqual(ran, {}, "a host-control recorder was called for a guest request")

    def test_every_host_only_prefix_was_exercised(self):
        results = self._sweep()
        sent = {(prefix, method) for prefix, method, _p, _c, _b in results}
        self.assertEqual(len(BASELINE_PREFIXES), 27)
        for prefix in (*clipdrop._HOST_ONLY_PREFIXES, *BASELINE_PREFIXES):
            for method in METHODS:
                with self.subTest(prefix=prefix, method=method):
                    self.assertIn((prefix, method), sent, "no request sent for this prefix")
        # The path sent for a prefix must be one that prefix actually matches, so a
        # stale representative subpath cannot cover a prefix by name only.
        for prefix, method, path, _c, _b in results:
            with self.subTest(prefix=prefix, method=method, path=path):
                self.assertTrue(path == prefix or path.startswith(prefix), path)
                self.assertTrue(clipdrop._is_host_only_path(path, method), path)

    def test_local_host_reaches_the_stubbed_desktop_handler(self):
        """Positive control: the recorders are wired, so zero calls above is real."""
        rec = self.modules["desktop_control"]
        rec._returns["click"] = {"ok": False, "error": "confirm_required"}
        body = {"kind": "click", "x": 1, "y": 1, "confirmed": False}
        code, _h, payload = self._call("POST", "/api/desktop/act", self._host(), body)
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload, {"ok": False, "error": "confirm_required"})
        self.assertEqual(rec.names(), ["click"])
        self.assertEqual(rec.calls[0][1], (1, 1))
        self.assertEqual(rec.calls[0][2], {"button": "left", "confirmed": False})


if __name__ == "__main__":
    unittest.main()
