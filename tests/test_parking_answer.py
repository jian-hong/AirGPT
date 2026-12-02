"""Parking-lot locks for the RAG answer lane (P23, P29, P31, P32, P34).

Figures are computed here from the rows, not by calling the code under test a
second time for the expected number.
"""
from __future__ import annotations

import inspect

import openpyxl
import pandas as pd
import pytest

from rag import answer, sheet_sql
from rag.xlsx_sql import load_sheets


def _hit(frames, question):
    return sheet_sql.answer_filter_aggregate(question, frames)


def test_missing_sheet_is_named_and_not_answered_from_the_only_file():
    df = pd.DataFrame({"Region": ["North", "South"], "Amount": [10, 30]})
    frames = {("book.xlsx", "Sales"): df}
    hit = _hit(frames, "total Amount in the Payroll sheet")
    assert hit and hit["abstained"] is True
    assert "Payroll" in hit["answer"] and "missing" in hit["answer"]
    # 40 is the only file's total. It must not be given as the answer.
    assert not hit["answer"].lstrip().startswith("40")
    assert hit.get("value") is None
    # a sheet that is actually there is still answered
    there = _hit(frames, "total Amount in the Sales sheet")
    assert there and not there.get("abstained") and there["value"] == 40
    # "the first sheet" is not a tab named First. A real tab named First still binds.
    assert sheet_sql._missing_named_sheet("total Amount in the first sheet", frames) == ""
    assert sheet_sql._missing_named_sheet("total Amount in the hidden sheet", frames) == ""
    named_first = {("book.xlsx", "First"): df}
    assert sheet_sql._missing_named_sheet("total Amount in the First sheet", named_first) == ""


def test_small_factor_is_applied_and_said_in_the_assumption():
    df = pd.DataFrame({"Amount": [10, 25, 5]})
    frames = {("book.xlsx", "Sales"): df}
    total = 40
    up = _hit(frames, "total Amount multiplied by 2")
    assert up and not up.get("abstained")
    assert up["value"] == total * 2
    assert "I assumed:" in up["answer"] and "multiplied the result by 2" in up["answer"]
    words = _hit(frames, "total Amount multiplied by two")
    assert words["value"] == total * 2
    down = _hit(frames, "total Amount divided by 2")
    assert down["value"] == total / 2
    assert "divided the result by 2" in down["answer"]
    # not a general calculator: a large factor is left alone
    big = _hit(frames, "total Amount multiplied by 100")
    assert big["value"] == total
    assert "assumed" not in big["answer"].lower()


def test_second_place_uses_the_previous_ranking_across_two_calls():
    rows = [("North", 10), ("South", 40), ("East", 25), ("North", 5)]
    df = pd.DataFrame(rows, columns=["Region", "Amount"])
    frames = {("book.xlsx", "Sales"): df}
    totals = {}
    for region, amount in rows:
        totals[region] = totals.get(region, 0) + amount
    ordered = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
    second_name, second_value = ordered[1]
    first = _hit(frames, "which Region has the highest total Amount")
    assert first and not first.get("abstained")
    assert first["groups"][0]["group"] == ordered[0][0]
    # second call, history is only the previous answer's provenance
    second = sheet_sql.ranking_followup("and the second?", {"provenance_marker": True, **{
        "groups": first["groups"], "carry": first["carry"],
    }})
    assert second and not second.get("abstained"), second
    assert second_name in second["answer"] and str(second_value) in second["answer"]
    assert "second highest" in second["answer"]
    assert "previous ranking" in second["answer"]


def test_ask_path_threads_the_last_ranking_through_history(tmp_path, monkeypatch):
    from rag import ingest, store

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(store, "RAG_DIR", root / "rag")
    monkeypatch.setattr(store, "DB_PATH", root / "rag" / "rag.db")
    monkeypatch.setattr(store, "BLOB_DIR", root / "rag")
    store.init()
    rows = [("North", 10), ("South", 40), ("East", 25), ("North", 5)]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Region", "Amount"])
    for region, amount in rows:
        ws.append([region, amount])
    path = tmp_path / "sales.xlsx"
    wb.save(path)
    sid = int(store.create_space("rank", depth_default="high")["id"])
    assert ingest.ingest_paths(sid, [path], force=True).get("ok")
    totals = {}
    for region, amount in rows:
        totals[region] = totals.get(region, 0) + amount
    ordered = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))

    def ask(q, history):
        done = None
        for ev in answer.answer_events(sid, q, use_llm=False, history=history):
            if ev.get("type") == "done":
                done = ev
            if ev.get("type") == "error":
                raise AssertionError(ev)
        assert done is not None
        return done

    q1 = "which Region has the highest total Amount"
    hist: list = []
    first = ask(q1, hist)
    assert first.get("lane") == "sql", first.get("answer")
    assert ordered[0][0] in first["answer"]
    hist += [
        {"role": "user", "content": q1},
        {"role": "assistant", "content": first.get("answer") or "",
         "provenance": first.get("provenance") or {}},
    ]
    second = ask("and the second?", hist)
    assert second.get("lane") == "sql", second.get("answer")
    assert ordered[1][0] in second["answer"]
    assert str(ordered[1][1]) in second["answer"].replace(",", "")
    assert "retrieval_score" not in second


def test_by_a_date_filters_the_date_column():
    df = pd.DataFrame({
        "Amount": [10, 20, 30, 40],
        "Issued": ["2024-01-15", "2024-06-01", "2024-09-01", "2023-12-01"],
    })
    frames = {("book.xlsx", "Sales"): df}
    # on or before 15 March 2024: 10 + 40. The unfiltered total is 100.
    hit = _hit(frames, "total Amount by 15 March 2024")
    assert hit and not hit.get("abstained"), hit
    assert hit["value"] == 50
    assert "did not use" not in hit["answer"]
    assert "Issued" in hit["answer"] and "2024-03-15" in hit["answer"]
    assert "I assumed:" in hit["answer"] and "on or before" in hit["answer"]
    iso = _hit(frames, "total Amount by 2024-06-01")
    assert iso["value"] == 70  # 10 + 20 + 40, not the one equal row and not every row
    assert "did not use" not in iso["answer"]
    # no date column: the time phrase is still said, not silently dropped
    plain = {("book.xlsx", "Sales"): pd.DataFrame({"Amount": [5]})}
    gone = _hit(plain, "total Amount by next week")
    assert "did not use" in gone["answer"] and "by next week" in gone["answer"]
    assert gone["value"] == 5


def test_excluding_keeps_rows_whose_column_is_blank():
    """P29: blanks in the excluded column stay in the result. Do not drop them."""
    # HR 10 is excluded. Eng 20 and Ops 50 stay. The empty Dept and the missing
    # Dept are not HR, so their salaries stay too.
    salaries = [10, 20, 30, 40, 50]
    df = pd.DataFrame({"Dept": ["HR", "Eng", "", None, "Ops"], "Salary": salaries})
    hit = _hit({("staff.csv", "staff"): df}, "total Salary excluding HR")
    blank_salaries = 30 + 40
    named_kept = 20 + 50
    assert hit and not hit.get("abstained")
    assert hit["value"] == named_kept + blank_salaries
    assert hit["value"] != named_kept  # dropping the blank rows would be this
    assert "IS NULL" in hit["sql"]


def test_reword_sharing_only_a_name_stays_a_closest_passage_refusal():
    hits = [{
        "text": "Halvorsen keeps records for 7 years. The warehouse ships rice.",
        "path": "notes.txt", "heading": "People", "score": 0.42,
    }]
    q = "What is the escalation code for Halvorsen?"
    why = answer.abstention(q, hits)
    assert why and why["kind"] == "coverage"
    text = answer.extractive_answer(q, hits)
    assert "closest, not an answer" in text
    head, _, _rest = text.partition("Closest passages")
    assert "7 years" not in head


def test_hidden_excel_sheet_is_searched_and_labelled(tmp_path):
    from rag import ingest

    wb = openpyxl.Workbook()
    visible = wb.active
    visible.title = "Open"
    visible.append(["Item", "Qty"])
    visible.append(["a", 1])
    hidden = wb.create_sheet("Secret")
    hidden.append(["Item", "Code"])
    hidden.append(["x", "VZ-6480"])
    hidden.sheet_state = "hidden"
    path = tmp_path / "book.xlsx"
    wb.save(path)
    text = ingest._xlsx_text(path)
    assert "VZ-6480" in text
    assert "(hidden sheet)" in text
    loaded = load_sheets(path)
    assert "Secret" in loaded and "Open" in loaded


def test_mixed_currency_column_stays_refused():
    df = pd.DataFrame({"inv": ["a", "b", "c"], "amount": ["$10.00", "RM 20.00", "30,00 EUR"]})
    hit = _hit({("m.csv", "m"): df}, "What is the total amount?")
    assert hit and hit.get("abstained") is True
    assert "currenc" in hit["answer"].lower()
    assert "60" not in hit["answer"].replace(",", "")


def test_unknown_chinese_japanese_and_thai_names_stay_refused():
    # The refusal is the len(g) >= 2 test in _script_unfounded. A known name
    # still answers, so the gate is not "refuse every question".
    assert "len(g) >= 2" in inspect.getsource(answer._script_unfounded)
    zh = [{"text": "客户王明华的保留期限是 ZQ-4400。", "path": "zh.md", "heading": "H"}]
    why = answer.abstention("吴泽林的保留期限是什么？", zh)
    assert why and why["kind"] == "term" and "吴泽林" in why["missing"]
    assert answer.extractive_answer("吴泽林的保留期限是什么？", zh).startswith(
        'The space does not mention "吴泽林"'
    )
    assert answer.abstention("王明华的保留期限是多少?", zh) is None
    ja = [{"text": "顧客山田太郎の保存期間は JP-5500です。", "path": "ja.md", "heading": "H"}]
    why = answer.abstention("山田次郎の保存期間は?", ja)
    assert why and why["kind"] == "term"
    assert answer.abstention("山田太郎の保存期間は?", ja) is None
    th = [{"text": "ลูกค้าสมชายมีระยะเวลาเก็บรักษาคือ TH-100.", "path": "th.md", "heading": "H"}]
    why = answer.abstention("ลูกค้าสมหญิงมีระยะเวลาเก็บรักษาเท่าไร", th)
    assert why and why["kind"] == "term"
    assert answer.abstention("ลูกค้าสมชายมีระยะเวลาเก็บรักษาเท่าไร", th) is None


def test_retrieval_score_is_reported_only_when_one_was_computed(tmp_path, monkeypatch):
    from rag import ingest, store

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(store, "RAG_DIR", root / "rag")
    monkeypatch.setattr(store, "DB_PATH", root / "rag" / "rag.db")
    monkeypatch.setattr(store, "BLOB_DIR", root / "rag")
    store.init()
    src = tmp_path / "files"
    src.mkdir()
    (src / "notes.txt").write_text(
        "The warehouse in Penang stores 4500 pallets of rice.\n", encoding="utf-8")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Region", "Amount"])
    ws.append(["North", 10])
    wb.save(src / "sales.xlsx")
    sid = int(store.create_space("score", depth_default="high")["id"])
    assert ingest.ingest_paths(sid, [src / "notes.txt", src / "sales.xlsx"], force=True).get("ok")

    def ask(q):
        done = None
        for ev in answer.answer_events(sid, q, use_llm=False, history=[]):
            if ev.get("type") == "done":
                done = ev
        assert done is not None
        return done

    done = ask("how many pallets in Penang")
    scores = [
        h.get("score") for h in (done.get("hits") or [])
        if isinstance(h.get("score"), (int, float)) and not isinstance(h.get("score"), bool)
    ]
    assert scores, done.get("hits")
    assert done["retrieval_score"] == scores[0]
    assert "probability" not in "retrieval_score"
    # a table total has no retrieval score, so none is invented
    sql = ask("total Amount")
    assert sql.get("lane") == "sql"
    assert "retrieval_score" not in sql
    assert answer._retrieval_score_value([{"text": "x"}]) is None
    assert answer._retrieval_score_value([]) is None


def test_a_low_score_does_not_add_a_second_abstention_gate():
    """P23: keep the existing abstention. A tiny retrieval score is not another gate."""
    hits = [{
        "text": "Halvorsen keeps records for 7 years.",
        "path": "notes.txt", "score": 0.01,
    }]
    assert answer.abstention("How long does Halvorsen keep records?", hits) is None
    out = answer.extractive_answer("How long does Halvorsen keep records?", hits)
    assert "7 years" in out and "closest, not an answer" not in out
    refused = answer.abstention("What is the escalation code for Halvorsen?", hits)
    assert refused  # the existing coverage abstention, not the score
