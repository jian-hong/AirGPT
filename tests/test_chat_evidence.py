"""What an ordinary chat turn leans on: whole sheets, long files, a chosen space, the web.

The web is searched only when asked and with the words shown; sums cover every row; a long
file is searched, not cut; the space is the one the person chose.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")

import ai_engine  # noqa: E402
import chat_files  # noqa: E402
import chat_prefs  # noqa: E402
import clipdrop  # noqa: E402
import cortex_client  # noqa: E402
import db  # noqa: E402
import web_ask  # noqa: E402
from rag import store, websearch  # noqa: E402

PRODUCTS = ["Rice", "Oil", "Flour", "Sugar", "Salt"]
REGIONS = ["North", "South", "East"]


def rows(n=1000):
    return [[f"2026-{1 + i % 12:02d}-{1 + i % 28:02d}", f"INV-{i + 1}", f"Shop {i % 40}", PRODUCTS[i % 5],
             REGIONS[i % 3], 1 + i % 7, round(10 + (i * 37 % 900) + 0.5, 2)] for i in range(n)]


HEAD = ["Date", "Invoice", "Customer", "Product", "Region", "Qty", "Amount"]


@pytest.fixture(scope="module")
def sales(tmp_path_factory):
    import openpyxl

    p = tmp_path_factory.mktemp("s") / "sales.xlsx"
    wb = openpyxl.Workbook()
    wb.active.title = "Sales"
    data = rows()
    for r in [HEAD, *data, ["Total", None, None, None, None, None, sum(r[6] for r in data)]]:
        wb.active.append(r)
    wb.save(p)
    return {"name": "sales.xlsx", "path": p}


@pytest.fixture()
def no_net(monkeypatch):
    """Records every search instead of sending it."""
    sent: list[str] = []

    def fake(q, **_k):
        sent.append(q)
        return {"ok": True, "query": q, "results": [
            {"title": "SST rates", "url": "https://customs.example/sst", "snippet": "The rate is 8 percent."},
            {"title": "bad", "url": "javascript:alert(1)", "snippet": ""}]}

    monkeypatch.setattr(websearch, "search_web", fake)
    monkeypatch.setattr(ai_engine, "retrieve_vault_snippets", lambda *a, **k: "")
    return sent


# --- web only when asked -----------------------------------------------------------------

PRIVATE = "Can you verify the amount on invoice INV-204 for Tan Trading, RM 8,400? Who is on that website, search again"


def test_no_search_with_the_switch_off(no_net):
    prompt, *_ = ai_engine._prepare_text_chat(PRIVATE, "general", history=[])
    assert no_net == []
    assert "Web search results" not in prompt


def test_a_picture_question_does_not_search(no_net, monkeypatch):
    monkeypatch.setattr(ai_engine, "route_request", lambda *a, **k: {"needs_web": True, "search_query": "secret board", "complexity": "low"})
    monkeypatch.setattr(ai_engine, "_standard_llm", lambda *a, **k: ("ok", "m"))
    ai_engine.analyze_image(b"", user_question="search google for this", vision_cache="cached")
    assert no_net == []


def test_the_model_cannot_search_on_its_own():
    import chat_tools

    assert "web_search" not in {t["function"]["name"] for t in ai_engine._chat_tool_defs("chat")}
    assert chat_tools.run_chat_tool("web_search", {"query": "x"})["ok"] is False


def test_words_sent_carry_no_marker_or_private_number():
    q = web_ask.clean_query("[USER_QUESTION_START]\n" + PRIVATE + "\n[USER_QUESTION_END]")
    for bad in ("USER_QUESTION", "INV-204", "8,400"):
        assert bad not in q
    assert web_ask.clean_query("mail a.b@test.example or 012-345 6789 about halal rules") == "mail or about halal rules"
    assert web_ask.clean_query("best laptop under RM 3,000") == "best laptop under RM 3,000"
    assert web_ask.clean_query("请问新加坡开公司需要什么") == "请问新加坡开公司需要什么"


def _turn(monkeypatch, question, reply="ANSWER", cortex=None, **kw):
    seen: dict = {}

    def loop(prompt, **k):
        seen.update(prompt=prompt, **k)
        return cortex or {"ok": True, "content": reply}

    monkeypatch.setattr(cortex_client, "engine_agent_loop", loop)
    return seen, list(clipdrop._chat_stream_events(question, "general", [], threading.Event(), **kw))


def test_the_words_are_shown_before_the_search_and_results_have_addresses(no_net, monkeypatch):
    order = []
    real = websearch.search_web
    monkeypatch.setattr(websearch, "search_web", lambda q, **k: (order.append("search"), real(q, **k))[1])
    monkeypatch.setattr(cortex_client, "engine_agent_loop", lambda p, **k: {"ok": True, "content": "ok", "_p": p})
    gen = clipdrop._chat_stream_events("What is the SST rate?", "general", [], threading.Event(), web_search=True)
    first = next(gen)
    assert first == {"type": "web_query", "query": "What is the SST rate?", "session_id": 0} and order == []
    evs = [first, *gen]
    done = evs[-1]
    assert no_net == ["What is the SST rate?"]
    assert done["extras"]["web"]["query"] == "What is the SST rate?"
    assert [(s["n"], s["url"]) for s in done["extras"]["sources"]] == [(1, "https://customs.example/sst")]


def test_words_the_person_edited_are_sent_as_they_are(no_net, monkeypatch):
    seen, _evs = _turn(monkeypatch, "Is INV-204 taxed?", web_search=True, web_query="Malaysia SST service tax 2026")
    assert no_net == ["Malaysia SST service tax 2026"]
    assert seen["tools"] == ["web_fetch"] and "https://customs.example/sst" in seen["prompt"]


def test_a_failed_search_is_said_not_hidden(monkeypatch):
    monkeypatch.setattr(websearch, "search_web", lambda q, **k: {"ok": False, "error": "search fetch failed: x"})
    seen, evs = _turn(monkeypatch, "What is the SST rate?", web_search=True)
    assert "could not be reached" in seen["prompt"]
    assert evs[-1]["extras"]["web"]["error"] == "the search engine could not be reached"


# --- sums over every row -------------------------------------------------------------------

def _total(pred=lambda r: True):
    return sum(r[6] for r in rows() if pred(r))


def test_a_total_covers_all_rows_and_says_so(sales, monkeypatch):
    seen, evs = _turn(monkeypatch, "What is the total amount?", attachments=[sales])
    want = f"{_total():,.2f}"
    assert want in seen["prompt"]
    assert want in evs[-1]["analysis"]
    assert "1,000 of 1,000 rows, sheet Sales in sales.xlsx" in evs[-1]["analysis"]
    assert evs[-1]["extras"]["sources"][0]["place"] == "sheet Sales, 1,000 of 1,000 rows"
    assert "".join(e["text"] for e in evs if e["type"] == "token") == evs[-1]["analysis"]


def test_the_total_row_is_not_added_again(sales):
    sh = chat_files.load_sheets(sales["path"], "sales.xlsx")[0]
    assert (sh.rows, sh.left_out) == (1000, 1)


@pytest.mark.parametrize("ask,where", [
    ("total amount in March", lambda r: r[0][5:7] == "03"),
    ("What was revenue in March 2026?", lambda r: r[0].startswith("2026-03")),
    ("jumlah amount untuk Rice", lambda r: r[3] == "Rice"),
    ("Rice 在 South 的总金额", lambda r: r[3] == "Rice" and r[4] == "South"),
    ("How much did Shop 3 spend?", lambda r: r[2] == "Shop 3"),
    ("total amount above RM 500 in South", lambda r: r[6] > 500 and r[4] == "South"),
])
def test_filters_and_languages(sales, ask, where):
    got = chat_files.compute(ask, chat_files.load_sheets(sales["path"], "sales.xlsx"))
    assert [round(g["value"], 2) for g in got] == [round(_total(where), 2)]
    assert got[0]["rows_used"] == sum(1 for r in rows() if where(r))


def test_ranking_count_and_average(sales):
    sheets = chat_files.load_sheets(sales["path"], "sales.xlsx")
    by = {p: _total(lambda r, p=p: r[3] == p) for p in PRODUCTS}
    best = sorted(by, key=by.get, reverse=True)
    top = chat_files.compute("top 3 products by amount", sheets)[0]
    assert [g for g, _v in top["groups"]] == best[:3] and top["groups_total"] == 5
    low = chat_files.compute("which product sold the least?", sheets)[0]
    assert low["groups"][0][0] == best[-1]
    assert chat_files.compute("how many invoices are there?", sheets)[0]["value"] == 1000
    assert round(chat_files.compute("average amount in South", sheets)[0]["value"], 4) == round(
        _total(lambda r: r[4] == "South") / sum(1 for r in rows() if r[4] == "South"), 4)
    assert "groups" in chat_files.compute("total amount per month", sheets)[0]


@pytest.mark.parametrize("ask", [
    "total amount last month", "give me a summary of this file", "total amount for Rice and Oil",
    "total amount excluding Rice", "total amount of unpaid invoices", "what is the average?",
])
def test_no_figure_is_claimed_when_part_of_the_question_was_not_used(sales, ask):
    assert chat_files.compute(ask, chat_files.load_sheets(sales["path"], "sales.xlsx")) == []


def test_csv_with_money_text_and_mixed_currency(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text('Item,Amount\nA,"RM 1,200.50"\nB,RM 300\n', encoding="utf-8")
    sh = chat_files.load_sheets(p, "t.csv")
    assert chat_files.compute("total amount", sh)[0]["value"] == 1500.5
    p.write_text("Item,Amount\nA,RM 100\nB,USD 50\n", encoding="utf-8")
    sh = chat_files.load_sheets(p, "t.csv")
    assert chat_files.compute("total amount", sh) == []
    assert "more than one currency" in chat_files.facts(sh[0])


def test_the_figure_is_given_when_no_model_answers(sales, monkeypatch):
    monkeypatch.setattr(cortex_client, "engine_agent_loop", lambda p, **k: {"ok": False, "error": "offline"})
    monkeypatch.setattr(clipdrop, "_is_online", lambda: False)
    monkeypatch.setattr(clipdrop, "_local_model_configured", lambda: False)
    evs = list(clipdrop._chat_stream_events("What is the total amount?", "general", [], threading.Event(), attachments=[sales]))
    assert evs[-1]["type"] == "done" and f"{_total():,.2f}" in evs[-1]["analysis"]


def test_a_follow_up_still_has_the_sheet(sales, monkeypatch):
    seen, evs = _turn(monkeypatch, "and total amount in South?", earlier=[sales])
    assert f"{_total(lambda r: r[4] == 'South'):,.2f}" in evs[-1]["analysis"]
    assert "attached earlier" in seen["prompt"]


def test_a_short_follow_up_repeats_the_calculation(sales, monkeypatch):
    monkeypatch.setattr(cortex_client, "engine_agent_loop", lambda p, **k: {"ok": True, "content": "x"})
    hist = [{"role": "user", "content": "total amount for Rice in May?"}, {"role": "assistant", "content": "ok"}]
    evs = list(clipdrop._chat_stream_events("and in March?", "general", hist, threading.Event(), earlier=[sales]))
    want = _total(lambda r: r[3] == "Rice" and r[0][5:7] == "03")
    assert f"where Product is Rice and Date is in March: {want:,.2f}" in evs[-1]["analysis"]
    assert chat_files.follow_up("Write a letter to the bank", "total amount") == ""


def test_the_model_can_ask_code_for_another_figure(sales):
    import agent_tools
    import chat_tools

    ai_engine._attachments_block([sales], "hello")
    assert "sheet_query" in {t["function"]["name"] for t in ai_engine._chat_tool_defs("chat")}
    got = chat_tools.run_chat_tool("sheet_query", {"operation": "sum", "column": "amount", "filters": [
        {"column": "Region", "op": "=", "value": "south"}, {"column": "Amount", "op": ">", "value": "500"}]})
    assert got["ok"] and f"{_total(lambda r: r[4] == 'South' and r[6] > 500):,.2f}" in got["in_words"]
    assert "no column called" in agent_tools.sheet_query("sum", "Profit")["error"]
    ai_engine._attachments_block([], "hello")
    assert "sheet_query" not in {t["function"]["name"] for t in ai_engine._chat_tool_defs("chat")}


# --- long files --------------------------------------------------------------------------------

def _chat():
    return int(db.create_session("t", capture_type="ai")["id"])


def _long(tmp_path):
    p = tmp_path / "handbook.txt"
    paras = [f"Section {i}. Staff in team {i} follow the ordinary rules about desks, lights and tidy shelves." * 3 for i in range(300)]
    paras[251] = "Forklift licence. A forklift driver must renew the forklift licence every 24 months at the Klang depot."
    p.write_text("\n\n".join(paras), encoding="utf-8")
    return {"name": "handbook.txt", "path": p}


def test_a_long_file_is_searched_to_its_end_not_cut(tmp_path):
    sid = _chat()
    f = _long(tmp_path)
    assert f["path"].read_text().index("24 months") > ai_engine.ATTACH_MAX_CHARS_FILE
    block, rep = ai_engine._attachments_block([f], "How often must a forklift licence be renewed?", session_id=sid)
    assert "24 months" in block and rep[0]["indexed"] and not rep[0]["cut"]
    assert rep[0]["sources"][0]["n"] == 1 and "[1]" in block
    # The index belongs to the chat: never listed as a space, and gone with the chat.
    assert store.chat_spaces(sid) and all("chat" not in (s.get("config") or {}) for s in store.list_spaces())
    assert not any(s["name"].startswith("Files of chat") for s in store.list_spaces())
    db.delete_session(sid)
    assert store.chat_spaces(sid) == []


def test_a_summary_of_a_long_file_covers_all_of_it(tmp_path):
    sid = _chat()
    block, _rep = ai_engine._attachments_block([_long(tmp_path)], "Summarise this file", session_id=sid)
    import re

    seen = [int(x) for x in re.findall(r"Section (\d+)\.", block)]
    assert min(seen) < 40 and max(seen) > 230
    db.delete_session(sid)


# --- kinds of file --------------------------------------------------------------------------------

def test_slides_mail_rtf_and_web_pages_are_read_as_text(tmp_path):
    import zipfile

    with zipfile.ZipFile(tmp_path / "a.pptx", "w") as z:
        z.writestr("ppt/slides/slide1.xml", '<p:sld xmlns:p="p" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:p><a:r><a:t>Launch in May</a:t></a:r></a:p></p:sld>')
    (tmp_path / "a.eml").write_bytes(b"From: a@test.example\r\nTo: b@test.example\r\nSubject: Delivery\r\nContent-Type: text/plain\r\n\r\nThe lorry comes at nine.\r\n")
    (tmp_path / "a.rtf").write_bytes(rb"{\rtf1\ansi{\fonttbl{\f0 Arial;}}\f0\fs24 The rent is due.\par}")
    (tmp_path / "a.html").write_text("<html><head><style>p{color:red}</style><script>evil()</script></head><body><p>Shop hours: 9 to 6</p></body></html>")
    for name, want, bad in (("a.pptx", "Launch in May", "<a:t>"), ("a.eml", "nine", "\x00"), ("a.rtf", "rent is due", "\\fonttbl"), ("a.html", "9 to 6", "evil()")):
        text, why = ai_engine.extract_attachment_text(tmp_path / name, name)
        assert why == "" and want in text and bad not in text, name


def test_the_picker_offers_only_kinds_the_chat_can_read():
    import re

    html = Path(clipdrop.ROOT, "index.html").read_text(encoding="utf-8")
    accept = re.search(r'id="fileIn"[^>]*accept="([^"]+)"', html) or re.search(r'accept="([^"]+)"[^>]*id="fileIn"', html)
    kinds = {k.strip() for k in accept.group(1).split(",")}
    can = ai_engine._ATTACH_TEXT_EXT | ai_engine._ATTACH_RAG_EXT | {".pdf", ".docx", ".xlsx", ".xlsm"}
    assert {k for k in kinds if k.startswith(".")} <= can
    assert {".pptx", ".eml", ".rtf", ".html"} <= kinds


# --- the space the person chose ------------------------------------------------------------------------

@pytest.fixture()
def two_spaces(tmp_path):
    from rag import ingest

    made = []
    for name, text in (("Leave rules", "Annual leave is 14 days for the first year of work."), ("Warehouse", "Annual stock count happens in the warehouse each June.")):
        sp = store.create_space(name)
        f = tmp_path / f"{name}.txt"
        f.write_text(text * 3)
        ingest.ingest_paths(int(sp["id"]), [str(f)])
        made.append(int(sp["id"]))
    yield made
    for i in made:
        store.delete_space(i)


def test_the_chat_answers_from_the_chosen_space_with_sources(two_spaces, monkeypatch):
    sid = _chat()
    chat_prefs.set_space(sid, two_spaces[0])  # not the newest one, which used to be taken
    assert chat_prefs.space(sid) == two_spaces[0]
    seen, evs = _turn(monkeypatch, "How many days of annual leave?", session_id=sid, space_id=chat_prefs.space(sid))
    assert "14 days" in seen["prompt"] and "warehouse each June" not in seen["prompt"]
    ex = evs[-1]["extras"]
    assert ex["space"]["name"] == "Leave rules" and ex["sources"][0]["title"].startswith("Leave rules")
    import agent_tools

    assert agent_tools._pick_space(0) == (two_spaces[0], None)
    agent_tools.set_chat_space(0)
    sid_, err = agent_tools._pick_space(0)
    assert sid_ == 0 and "which one" in err["error"] and len(err["spaces"]) >= 2
    db.delete_session(sid)
    assert chat_prefs.space(sid) == 0


def test_sources_are_stored_with_the_reply():
    sid = _chat()
    m = db.add_message(device_ip="x", device_name="AirGPT", text="a", source="ai", session_id=sid)
    db.set_message_extras(m["id"], {"sources": [{"n": 1, "kind": "web", "url": "https://x.example"}]})
    assert db.get_messages(session_id=sid)[-1]["extras"]["sources"][0]["url"] == "https://x.example"
    copy = db.fork_session(sid, m["id"])["session"]["id"]
    assert db.get_messages(session_id=copy)[-1]["extras"]["sources"][0]["n"] == 1
    for s in (sid, copy):
        db.delete_session(s)


def test_this_app_works_with_a_model_on_this_pc_and_no_internet(monkeypatch):
    monkeypatch.setattr(clipdrop, "_is_online", lambda: False)
    for base, want in (("http://127.0.0.1:11434", True), ("http://192.168.1.9:11434/v1", True), ("https://api.example.com", False), ("", False)):
        monkeypatch.setattr(ai_engine, "load_env", lambda b=base: {"OLLAMA_BASE_URL": b})
        assert clipdrop._model_reachable() is want, base
