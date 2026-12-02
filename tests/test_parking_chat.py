"""Parking-lot chat lane: busy send, queued attachments, failed edit, read-aloud, plan banner.

P28: a second send while a chat is generating is stored and later sent as a new
question. It does not run beside the first send, and it does not replace that turn.
A queued line keeps the attachment ids staged with it. A failed edit that attached
a new file removes that file row, so a reload still shows Edit and Try again.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import clipdrop  # noqa: E402
import db  # noqa: E402
from test_chat_seams import SeamsBase  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class BusySendIsANewQuestion(SeamsBase):
    def test_queued_line_waits_and_does_not_replace_the_answered_turn(self):
        # Answered question, an edit that stops before any text, and a line typed
        # while that edit is running. The line must arrive later as its own question.
        sid = self.new_chat()
        # The file is already in the chat, ahead of the answered turn, so the edit
        # is still of the last question. The queued line is what carries its id.
        staged = self.file_row(sid, "notes.txt", "QUEUED-FILE")
        kept, _ = self.turn(sid, "kept question", "kept answer")
        started = threading.Event()
        order: list[tuple] = []

        def hang(question, mode, history, abort, **kw):
            names = [f["name"] for f in (kw.get("attachments") or [])]
            order.append(("start", question, names))
            if question == "edited":
                started.set()
                while not abort.is_set():
                    time.sleep(0.02)
                order.append(("end", question, names))
                return
                yield  # pragma: no cover
            order.append(("end", question, names))
            yield {"type": "token", "text": "ok"}
            yield {"type": "done", "analysis": "Answer to: " + question[:30], "model": "stand-in"}

        clipdrop._chat_stream_events = hang
        edit_out: dict = {}
        plain_out: dict = {}

        def run_edit():
            edit_out["r"] = self.post("/api/chat/stream", {
                "session_id": sid, "text": "edited", "replace_msg_id": kept["id"],
            })

        def run_plain():
            plain_out["r"] = self.post("/api/chat/stream", {
                "session_id": sid, "text": "queued line", "attachment_ids": [staged["id"]],
            })

        t_edit = threading.Thread(target=run_edit)
        t_edit.start()
        self.assertTrue(started.wait(5), "the edit never reached the model")
        t_plain = threading.Thread(target=run_plain)
        t_plain.start()
        pending = None
        for _ in range(100):
            pending = (clipdrop._pending_plain_sends.get(sid) or [None])[0]
            if pending:
                break
            time.sleep(0.02)
        self.assertIsNotNone(pending, "the second send was not stored")
        self.assertEqual(pending["text"], "queued line")
        self.assertEqual(pending["attachment_ids"], [staged["id"]])
        self.assertEqual(pending["replace_msg_id"], 0)
        self.assertEqual([step[0:2] for step in order], [("start", "edited")])
        runs = list(clipdrop._chat_streams.items())
        self.assertTrue(runs, "the edit was not on the running list")
        self.post("/api/chat/cancel", {"stream_id": runs[0][0]})
        t_edit.join(10)
        t_plain.join(10)
        self.assertEqual(edit_out["r"][0], 200)
        self.assertEqual(plain_out["r"][0], 200)
        self.assertEqual(
            [step[0:2] for step in order],
            [("start", "edited"), ("end", "edited"), ("start", "queued line"), ("end", "queued line")],
        )
        self.assertEqual(order[-1][2], ["notes.txt"])
        texts = [m["text"] for m in self.rows(sid) if m["kind"] == "text"]
        self.assertEqual(texts, ["kept question", "kept answer", "queued line", "Answer to: queued line"])
        self.assertNotIn("edited", texts)
        queued = [m for m in self.rows(sid) if m["text"] == "queued line"][0]
        self.assertEqual(json.loads(queued["attachment_ids"]), [staged["id"]])
        self.assertIsNotNone(db.get_message(staged["id"]))
        self.assertIsNotNone(db.get_message(kept["id"]))

    def test_two_plain_sends_do_not_run_beside_each_other(self):
        sid = self.new_chat()
        release = threading.Event()
        started = threading.Event()
        order: list[str] = []

        def slow(question, mode, history, abort, **kw):
            order.append("start:" + question)
            if question == "first":
                started.set()
                release.wait(5)
            order.append("end:" + question)
            yield {"type": "done", "analysis": "Answer to: " + question, "model": "stand-in"}

        clipdrop._chat_stream_events = slow
        first: dict = {}
        second: dict = {}
        t1 = threading.Thread(target=lambda: first.update(r=self.post(
            "/api/chat/stream", {"session_id": sid, "text": "first"})))
        t1.start()
        self.assertTrue(started.wait(5))
        t2 = threading.Thread(target=lambda: second.update(r=self.post(
            "/api/chat/stream", {"session_id": sid, "text": "second"})))
        t2.start()
        time.sleep(0.3)
        self.assertEqual(order, ["start:first"])
        release.set()
        t1.join(10)
        t2.join(10)
        self.assertEqual(order, ["start:first", "end:first", "start:second", "end:second"])
        self.assertEqual(
            [m["text"] for m in self.rows(sid)],
            ["first", "Answer to: first", "second", "Answer to: second"],
        )


class FailedEditDropsTheNewFile(SeamsBase):
    def broken(self, question, mode, history, abort, **kw):
        yield {"type": "error", "text": "No text LLM available"}

    def test_failed_edit_removes_the_new_file_so_the_old_turn_is_last(self):
        sid = self.new_chat()
        u, _ = self.turn(sid, "old question", "old answer")
        new = self.file_row(sid, "added.txt", "NEW-FILE")
        clipdrop._chat_stream_events = self.broken
        code, evs, _ = self.post("/api/chat/stream", {
            "session_id": sid, "text": "edited", "replace_msg_id": u["id"],
            "attachment_ids": [new["id"]],
        })
        self.assertEqual(code, 200)
        self.assertEqual(evs[-1]["type"], "error")
        self.assertIsNone(db.get_message(new["id"]))
        rows = self.rows(sid)
        self.assertEqual([m["text"] for m in rows], ["old question", "old answer"])
        self.assertEqual(rows[-1]["source"], "ai")
        self.assertEqual(rows[-2]["source"], "ai-chat")

    def test_edit_refused_while_busy_also_drops_the_new_file(self):
        sid = self.new_chat()
        u, _ = self.turn(sid)
        new = self.file_row(sid, "added.txt", "NEW-FILE")
        release = threading.Event()
        started = threading.Event()

        def slow(question, mode, history, abort, **kw):
            if question == "slow one":
                started.set()
                release.wait(5)
            yield {"type": "done", "analysis": "Answer to: " + question[:30], "model": "stand-in"}

        clipdrop._chat_stream_events = slow
        t = threading.Thread(target=lambda: self.post(
            "/api/chat/stream", {"session_id": sid, "text": "slow one"}))
        t.start()
        self.assertTrue(started.wait(5))
        code, _, out = self.post("/api/chat/stream", {
            "session_id": sid, "text": "edited", "replace_msg_id": u["id"],
            "attachment_ids": [new["id"]],
        })
        self.assertEqual(code, 409)
        self.assertIn("still answering", out["error"])
        self.assertIsNone(db.get_message(new["id"]))
        self.assertEqual(
            [m["text"] for m in self.rows(sid) if m["text"] in ("old question", "old answer")],
            ["old question", "old answer"],
        )
        release.set()
        t.join(10)


class ReadAloudAndPlanBanner(unittest.TestCase):
    def test_readaloud_uses_speech_synthesis_and_hides_for_a_share(self):
        src = open(os.path.join(ROOT, "ui", "readaloud.js"), encoding="utf-8").read()
        self.assertIn("AirUI.addMsgAction", src)
        self.assertIn("speechSynthesis", src)
        self.assertIn("shareAcl", src)
        self.assertIn("readAloudToggle", src)
        self.assertNotIn("http", src.lower().split("speechsynthesis")[0])  # no library url above the API

    def test_arrow_up_edits_through_the_existing_path(self):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        self.assertIn("e.key==='ArrowUp'", src)
        self.assertIn("editLastUser()", src)
        handler = src.split("$('input').onkeydown=e=>{", 1)[1].split("};", 1)[0]
        self.assertIn("editLastUser()", handler)
        self.assertNotIn("forkLast", handler)
        self.assertNotIn("createBranch", handler)

    def test_plan_banner_returns_after_a_session_until_the_close_button(self):
        src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
        fn = "function planBannerHidden(dismissed,userDismissed){return dismissed==='1'&&userDismissed==='1'}"
        self.assertIn(fn, src)
        init = src.split("function initBannerPrefs()", 1)[1].split("function updateSkuChip", 1)[0]
        self.assertNotIn("banner_dismiss_pay','1'", init)
        self.assertNotIn("airgpt_had_session", init)
        node = shutil.which("node")
        if not node:
            # The condition is one expression. Without node, the source check above is the seam.
            return
        script = fn + """
        const cases = [[null, null, false], ['1', null, false], [null, '1', false], ['1', '1', true]];
        for (const row of cases) {
          if (planBannerHidden(row[0], row[1]) !== row[2]) process.exit(1);
        }
        """
        subprocess.check_call([node, "-e", script])


if __name__ == "__main__":
    unittest.main()
