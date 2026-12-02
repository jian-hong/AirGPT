"""A broken import inside parking_routes must not turn the hook off."""
from __future__ import annotations

import builtins
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import clipdrop  # noqa: E402


class ParkingDispatchImportTest(unittest.TestCase):
    def test_real_stub_returns_false(self):
        self.assertIs(clipdrop._parking_dispatch(None, "/api/not-a-route", "GET"), False)

    def _import_raising(self, missing: str):
        real = builtins.__import__

        def fake(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "parking_routes":
                raise ModuleNotFoundError(f"No module named {missing!r}", name=missing)
            return real(name, globals, locals, fromlist, level)

        return fake

    def test_missing_module_is_a_noop(self):
        sys.modules.pop("parking_routes", None)
        with mock.patch("builtins.__import__", self._import_raising("parking_routes")):
            self.assertIs(clipdrop._parking_dispatch(None, "/x", "GET"), False)

    def test_inner_import_error_raises(self):
        sys.modules.pop("parking_routes", None)
        with mock.patch("builtins.__import__", self._import_raising("requests")):
            with self.assertRaises(ModuleNotFoundError) as caught:
                clipdrop._parking_dispatch(None, "/x", "GET")
        self.assertEqual(caught.exception.name, "requests")


if __name__ == "__main__":
    unittest.main()
