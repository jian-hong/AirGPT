"""Questions that need two files: a sentence names a key ("order no. 4432"), a table holds its row.

Shapes here are not the ones in tests/RAG/real_docs: other labels, other wording, CSV and
xlsx, the key column not first, and text that says the same label and number without being a table.
"""
from __future__ import annotations

import pytest

import rag.store as store
from rag import embed, ingest, retrieve

MANY = 260


@pytest.fixture()
def space(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRGPT_RAG_EMBED", "hash")
    monkeypatch.setattr(store, "RAG_DIR", tmp_path / "rag")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "rag" / "rag.db")
    monkeypatch.setattr(store, "BLOB_DIR", tmp_path / "rag")
    embed.reset_embedder_cache()
    store.init()

    def make(files: dict):
        docs = tmp_path / "docs"
        docs.mkdir(exist_ok=True)
        paths = []
        for name, content in files.items():
            p = docs / name
            if name.endswith(".xlsx"):
                import openpyxl

                wb = openpyxl.Workbook()
                for row in content:
                    wb.active.append(row)
                wb.save(p)
            else:
                p.write_text(content, encoding="utf-8")
            paths.append(str(p))
        sid = int(store.create_space("two files", depth_default="high")["id"])
        assert ingest.ingest_paths(sid, paths)["ok"]
        return sid

    yield make
    embed.reset_embedder_cache()


def ask(sid, q, depth="high"):
    out = retrieve.search(sid, q, depth=depth, top_k=5)
    return out["hits"], out["debug"]["extra_search"]


def csv_table(head, rows):
    return "\n".join([",".join(head)] + [",".join(str(c) for c in r) for r in rows]) + "\n"


def test_order_number_in_a_mail_finds_its_row_in_a_csv(space):
    rows = [["Priya", 7000 + i, f"TRK-{i:04d}"] for i in range(MANY)] + [["Wen", 4432, "TRK-WANTED"]]
    sid = space({
        "mail.txt": "Hello,\nThe Ravensworth delivery is order no. 4432. Please chase it.\nThank you",
        "orders.csv": csv_table(["handled by", "order", "tracking"], rows),
    })
    hits, how = ask(sid, "What is the tracking for the Ravensworth delivery?")
    assert "TRK-WANTED" in hits[0]["text"]
    assert any("order 4432" in h and "orders.csv" in h for h in how)


@pytest.mark.parametrize("said, column", [
    ("Dr Oyelaran sits in room 12.", "Room No."),
    ("Dr Oyelaran sits in Room: 12.", "room_id"),
    ("Dr Oyelaran has room #12 this year.", "Rooms"),
    ("Dr Oyelaran has room 012 this year.", "Room"),
])
def test_label_spellings(space, said, column):
    rows = [["Block", column, "extension"]] + [["A", 500 + i, f"EXT-{i:04d}"] for i in range(MANY)] + [["B", 12, "EXT-WANTED"]]
    sid = space({"people.md": f"# People\n\n{said}\n", "rooms.xlsx": rows})
    hits, _ = ask(sid, "Which extension reaches Oyelaran?")
    assert "EXT-WANTED" in hits[0]["text"], hits[0]["path"]


def test_running_text_with_the_same_words_is_not_a_row(space):
    sid = space({
        "memo.md": "The Kowalczyk claim is case 7.\n",
        "talk.md": "Settlement amounts: case 7, case 8 and case 9 were discussed. Settlement amounts are elsewhere.\n",
    })
    _, how = ask(sid, "What is the settlement amount for Kowalczyk?")
    assert not any("followed" in h for h in how)


def test_the_number_must_be_in_the_named_column(space):
    # 7 is a quantity here; the column "case" never holds 7.
    rows = [["case", "quantity", "settlement"]] + [[900 + i, 7, f"SET-{i:03d}"] for i in range(30)]
    sid = space({"memo.md": "The Kowalczyk claim is case 7.\n", "claims.xlsx": rows})
    _, how = ask(sid, "What is the settlement for Kowalczyk?")
    assert not any("followed" in h for h in how)


def test_a_table_that_says_nothing_about_the_question_is_left_out(space):
    sid = space({
        "memo.md": "The Kowalczyk claim is case 7.\n",
        "parking.xlsx": [["case", "bay"], [7, "P-3"]],
    })
    _, how = ask(sid, "What is the settlement for Kowalczyk?")
    assert not any("followed" in h for h in how)


@pytest.mark.parametrize("text", ["Lindqvist joined in 2024.", "Lindqvist paid 12.5 percent.", "See page 7 for Lindqvist.", "Lindqvist is SKU-4432."])
def test_what_is_not_a_key(text):
    assert retrieve._keys_near(text, "Lindqvist") == []


def test_basic_depth_does_not_hop(space):
    sid = space({"mail.txt": "The Ravensworth delivery is order 4432.\n", "o.xlsx": [["order", "tracking"], [4432, "TRK-WANTED"]]})
    _, how = ask(sid, "What is the tracking for the Ravensworth delivery?", depth="basic")
    assert how == []


def test_answer_step_gets_the_row_itself(space):
    """A passage can hold eighty rows. The one that was looked up is handed on by itself."""
    rows = [["desk", "code"]] + [[800 + i, f"C-{i:03d}"] for i in range(MANY)] + [[3, "C-WANTED"]]
    sid = space({"memo.md": "Zielinski has desk 3.\n", "codes.xlsx": rows})
    hits, _ = ask(sid, "What is the code for Zielinski?")
    assert hits[0]["key_row"].splitlines() == ["desk | code", "3 | C-WANTED"]

    from rag.answer import build_context_block

    assert "Row looked up for this question:\ndesk | code\n3 | C-WANTED" in build_context_block(hits)


def test_max_depth_follows_one_name_further(space):
    rows = [["berth", "crane", "permit"]] + [[600 + i, "K", f"PM-{i:03d}"] for i in range(MANY)] + [[31, "K", "PM-WANTED"]]
    sid = space({
        "crew.md": "# Crew\n\nCaptain Vanterpool commands the Solveig.\n",
        "port.txt": "The Solveig lies at berth 31 until Friday.\n",
        "permits.xlsx": rows,
    })
    q = "Which permit covers the ship of Vanterpool?"
    assert "PM-WANTED" in ask(sid, q, depth="max")[0][0]["text"]
