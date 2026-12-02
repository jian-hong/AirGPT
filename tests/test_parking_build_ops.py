"""P12: identify, amend, and confirm over HTTP on a temp app.

The proof is the workbook cell, read back after each POST. Calling the ops
module in-process is not this test.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_DATA = tempfile.mkdtemp(prefix="airgpt-ops-http-")
os.environ.setdefault("AIRGPT_NO_BROWSER", "1")
os.environ.setdefault("AIRGPT_DATA_DIR", _DATA)

import clipdrop  # noqa: E402
from rag import ops_amend  # noqa: E402


def _fixture() -> Path:
    """Same stand-in ops_demo_e2e.py uses when the big payroll file is absent."""
    raw = (os.environ.get("AIRGPT_OPS_FIXTURE") or "").strip()
    if raw:
        return Path(raw)
    big = ROOT / "tests" / "RAG" / "messy" / "ops" / "messy_payroll_ops.xlsx"
    if big.is_file():
        return big
    return ROOT / "tests" / "RAG" / "fixtures" / "ops" / "payroll_ops.xlsx"


def _salary(path: Path, row: int) -> float:
    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb["Payroll_RAW"]
        header = [str(c.value or "").strip() for c in next(ws.iter_rows(max_row=1))]
        col = header.index("Base Salary") + 1
        return float(ws.cell(row, col).value)
    finally:
        wb.close()


@pytest.fixture()
def ops_http():
    src = _fixture()
    if not src.is_file():
        pytest.fail(f"payroll fixture missing: {src}")
    tmp = tempfile.TemporaryDirectory()
    payroll = Path(tmp.name) / "payroll.xlsx"
    shutil.copy2(src, payroll)
    ops_dir = Path(tmp.name) / "ops"
    ops_dir.mkdir()
    old = ops_amend.OPS_DIR
    ops_amend.OPS_DIR = ops_dir
    srv = ThreadingHTTPServer(("127.0.0.1", 0), clipdrop.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    assert srv.server_address[1] not in (8765, 8010, 8011, 5000)
    try:
        yield base, payroll
    finally:
        ops_amend.OPS_DIR = old
        srv.shutdown()
        srv.server_close()
        tmp.cleanup()


def _post(base: str, path: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def test_identify_amend_and_confirm_round_trip(ops_http):
    base, payroll = ops_http

    code, identified = _post(
        base,
        "/api/rag/ops/identify",
        {"path": str(payroll), "ask": "salary raise for E-0012"},
    )
    assert code == 200, identified
    assert identified.get("ok") is True
    pending = identified["pending"]
    assert pending.get("match_basis") == "emp_id"
    assert pending.get("emp_id") == "E-0012"
    token = pending["token"]
    row = int(pending["row"])
    before = _salary(payroll, row)

    code, confirmed = _post(
        base, "/api/rag/ops/confirm-identity", {"token": token, "yes": True}
    )
    assert code == 200, confirmed
    assert confirmed.get("status") == "confirmed"
    assert _salary(payroll, row) == before

    code, proposed = _post(
        base, "/api/rag/ops/propose-amend", {"token": token, "increment_pct": 8}
    )
    assert code == 200, proposed
    assert proposed.get("ok") is True
    want = round(before * 1.08, 2)
    assert proposed["pending"]["proposed_salary"] == want
    assert _salary(payroll, row) == before

    code, written = _post(
        base, "/api/rag/ops/confirm-amend", {"token": token, "yes": True}
    )
    assert code == 200, written
    assert written.get("status") == "written"
    assert _salary(payroll, row) == want
