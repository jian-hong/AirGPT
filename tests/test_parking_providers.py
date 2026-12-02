"""Parking-lot provider lane: per-provider records, shared cooldown, 401 vs 403, labels.

P27: the summary string stays, and each provider also has a record (name, status,
short reason) so a later refusal is not lost when the summary is cut at 280 characters.
The refused-key reason is stored on the server for the existing 180s cooldown.
Saving a key clears that provider. key_vault matches the page: OpenFree, no D:\\ path.

P31: 401 may say key refused. A 403 status is forbidden, not key refused.
"""
from __future__ import annotations

import inspect
import json
import os
import sys
from pathlib import Path
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import ai_engine  # noqa: E402
import key_vault  # noqa: E402


def _http_error(code: int, msg: str | None = None) -> urllib.error.HTTPError:
    if msg is None:
        msg = {401: "Unauthorized", 403: "Forbidden", 429: "Too Many Requests"}.get(code, "err")
    return urllib.error.HTTPError("https://x", code, msg, {}, None)


class ProviderRecordsTest(unittest.TestCase):
    def setUp(self):
        ai_engine._provider_cooldown.clear()
        ai_engine._provider_reason.clear()
        ai_engine._LAST_PROVIDER_ROWS.clear()
        self.env = {"GROQ_API_KEY": "gsk_bad", "GOOGLE_API_KEY": "AIza_bad"}
        p = mock.patch.object(ai_engine, "load_env", lambda: dict(self.env))
        p.start()
        self.addCleanup(p.stop)
        reach = mock.patch.object(ai_engine, "_endpoint_reachable", lambda u: False)
        reach.start()
        self.addCleanup(reach.stop)
        self.addCleanup(ai_engine._provider_cooldown.clear)
        self.addCleanup(ai_engine._provider_reason.clear)

    def _fail(self, by_url):
        def post(url, headers, body, timeout=12):
            raise by_url(url)
        return mock.patch.object(ai_engine, "_http_post", post)

    def test_two_stub_failures_keep_both_reasons_past_the_summary_cut(self):
        long = "x" * 400

        def by_url(url):
            if "groq" in url:
                raise _http_error(429, long)
            raise _http_error(401)

        with self._fail(by_url):
            with self.assertRaises(RuntimeError) as cm:
                ai_engine._standard_llm("hi", "")
        summary = ai_engine.provider_error_summary()
        self.assertLessEqual(len(summary), ai_engine.PROVIDER_SUMMARY_CHARS)
        self.assertEqual(ai_engine.PROVIDER_SUMMARY_CHARS, 280)
        self.assertIn("No text LLM available", str(cm.exception))
        self.assertNotIn("Google(", summary)
        rows = ai_engine.last_provider_outcomes()
        self.assertGreaterEqual(len(rows), 2)
        self.assertTrue(any(r["name"].startswith("groq") and r["status"] == "rate limited" for r in rows))
        google = [r for r in rows if r["name"] == "Google"]
        self.assertEqual(len(google), 1)
        self.assertEqual(google[0]["status"], "key refused")
        self.assertIn("key refused", google[0]["reason"])
        for row in rows:
            self.assertEqual(set(row), {"name", "status", "reason"})

    def test_refused_reason_is_shared_for_the_existing_cooldown_and_a_saved_key_clears_it(self):
        def post(url, headers, body, timeout=12):
            raise _http_error(401)
        with mock.patch.object(ai_engine, "_http_post", post):
            with self.assertRaises(RuntimeError):
                ai_engine._standard_llm("hi", "")
            with self.assertRaises(RuntimeError) as cm:
                ai_engine._standard_llm("hi", "")
        second = str(cm.exception)
        self.assertIn("groq-oss-120b(key refused)", second)
        label = "groq-oss-120b"
        left = ai_engine._provider_cooldown[label] - time.monotonic()
        self.assertLessEqual(left, 180.0)
        self.assertGreater(left, 170.0)
        self.assertEqual(ai_engine._provider_reason[label], "key refused")
        cleared = ai_engine.clear_cooldown_for_keys({"GROQ_API_KEY": "gsk_new"})
        self.assertIn(label, cleared)
        self.assertNotIn(label, ai_engine._provider_cooldown)
        self.assertNotIn(label, ai_engine._provider_reason)
        self.assertFalse(ai_engine._provider_hot(label))

    def test_401_may_say_key_refused_and_403_is_forbidden(self):
        self.assertEqual(ai_engine._failure_reason("HTTP Error 401: Unauthorized"), "key refused")
        self.assertEqual(ai_engine._failure_reason("HTTP Error 403: Forbidden"), "forbidden")
        self.assertEqual(ai_engine._failure_reason("key refused"), "key refused")
        self.assertEqual(ai_engine._failure_reason("connection refused"), "unreachable")
        page = (Path(__file__).resolve().parents[1] / "index.html").read_text(encoding="utf-8")
        card = page[page.index("function sendFailureCopy"):page.index("function paintSendFailure")]
        refused_line = card.split("const refused=", 1)[1].split(";", 1)[0]
        self.assertNotIn("403", refused_line)
        self.assertNotIn("forbidden", refused_line)
        self.assertNotEqual(ai_engine._failure_reason("HTTP Error 403: Forbidden"), "key refused")

        def post(url, headers, body, timeout=12):
            raise _http_error(403)
        with mock.patch.object(ai_engine, "_http_post", post):
            with self.assertRaises(RuntimeError) as first:
                ai_engine._standard_llm("hi", "")
            with self.assertRaises(RuntimeError) as second:
                ai_engine._standard_llm("hi", "")
        self.assertIn("403", str(first.exception))
        self.assertIn("groq-oss-120b(cooldown, forbidden)", str(second.exception))
        self.assertNotIn("key refused", str(second.exception))
        self.assertEqual(ai_engine._provider_reason["groq-oss-120b"], "forbidden")
        rows = [r for r in ai_engine.last_provider_outcomes() if r["name"] == "groq-oss-120b"]
        self.assertTrue(rows)
        self.assertEqual(rows[0]["status"], "forbidden")
        self.assertNotEqual(rows[0]["status"], "key refused")


class KeyVaultLabelsTest(unittest.TestCase):
    def test_labels_match_the_page_and_the_env_file_is_unchanged(self):
        src = inspect.getsource(key_vault._env_raw)
        self.assertIn("ENV_FILE", src)
        self.assertIn("read_text", src)
        with mock.patch("openvault_bridge.keyvault_snapshot", return_value={"ok": False}), \
             mock.patch("openvault_bridge.ping", return_value={"ok": False}):
            snap = key_vault.snapshot(include_status=False)
        blob = json.dumps(snap)
        self.assertNotIn("FreeRouter", blob)
        self.assertNotIn("D:\\\\", blob)
        self.assertNotIn("D:/", blob)
        labels = {p["id"]: p["label"] for p in snap["providers"]}
        self.assertEqual(labels["omniroute"], "OpenFree")
        self.assertEqual(labels["openvault_mesh"], "OpenVault")

    def test_openvault_payload_is_relabelled_without_a_drive_path(self):
        ov = {
            "ok": True,
            "providers": [{
                "id": "omniroute",
                "label": "FreeRouter",
                "group": "gateway",
                "env_key": "OMNIROUTE_API_KEY",
                "free_note": "FreeRouter (was OpenFree) Repo: D:\\OpenVault.",
                "steps": ["Tap Enable FreeRouter"],
                "signup": "file:///D:/OpenVault/README.md",
            }],
            "policy": "fall back to FreeRouter",
        }
        with mock.patch("openvault_bridge.keyvault_snapshot", return_value=ov):
            snap = key_vault.snapshot(include_status=False)
        blob = json.dumps(snap)
        self.assertNotIn("FreeRouter", blob)
        self.assertNotIn("D:\\\\", blob)
        self.assertNotIn("D:/", blob)
        card = {p["id"]: p for p in snap["providers"]}["omniroute"]
        self.assertEqual(card["label"], "OpenFree")
        self.assertIn("OpenFree", card["free_note"])
        self.assertEqual(card["steps"], ["Tap Enable OpenFree"])


if __name__ == "__main__":
    unittest.main()
