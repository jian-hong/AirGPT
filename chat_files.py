"""Files attached to a chat, read in full.

Two jobs, both done by code and never by the model:

* Sheets. Totals, counts, averages and rankings are worked out over every row with
  pandas, and each figure says how many rows of which sheet it used. The model gets the
  figures, not a slice of rows to add up.
* Long texts. A file too long to send whole is indexed in a private knowledge space of
  that chat (the same index the knowledge pages use), and the passages that match the
  question go to the model with a number the page can show.

`rag/` does the reading, the number and date parsing, and the search. This module only
decides what a chat turn needs.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SHEET_EXT = {".xlsx", ".xlsm", ".csv", ".tsv"}
_ctx = threading.local()  # the sheets of the turn being answered on this thread (sheet_query tool)

_TOTAL_ROW = re.compile(
    r"(?:grand\s*|sub[\s-]*|net\s*)?totals?(?:\s+(?:amount|sales|qty|quantity))?|jumlah(?:\s+(?:besar|keseluruhan))?"
    r"|\u5408\u8ba1|\u603b\u8ba1|\u5c0f\u8ba1|\u5408\u8a08|\u7e3d\u8a08", re.I)
_AMOUNT_NAME = re.compile(
    r"amount|sales|revenue|turnover|total|value|spend|spent|price|cost|paid|jumlah|jualan|hasil|harga|nilai"
    r"|\u91d1\u989d|\u9500\u552e|\u8425\u4e1a|\u603b\u989d|\u4ef7", re.I)
_UNIT_PRICE = re.compile(r"unit|each|per\b|seunit|\u5355\u4ef7", re.I)
_QTY_NAME = re.compile(r"qty|quantity|units?|pcs|pieces|kuantiti|bilangan|\u6570\u91cf", re.I)
_ID_NAME = re.compile(r"\b(?:id|no|number|code|sku|phone|tel|postcode|zip|year)\b|_id$|#|\u53f7", re.I)


@dataclass
class Sheet:
    file: str
    name: str
    df: Any
    left_out: int = 0  # rows that hold a total of the others
    roles: dict = field(default_factory=dict)  # column -> "number" | "date" | "group" | "id"

    @property
    def rows(self) -> int:
        return int(len(self.df))

    @property
    def where(self) -> str:
        return f"sheet {self.name} in {self.file}" if Path(self.file).suffix.lower() in (".xlsx", ".xlsm") else self.file


def _is_total_row(row) -> bool:
    texts = [str(v).strip().rstrip(":") for v in row if v is not None and v == v and str(v).strip()]
    words = [t for t in texts if not re.fullmatch(r"[\d.,()\-\s$%]+|(?:RM|S\$|US\$)\s*[\d.,]+", t)]
    return bool(words) and len(texts) > 1 and all(_TOTAL_ROW.fullmatch(w) for w in words)


def load_sheets(path, filename: str) -> list[Sheet]:
    """Every table in a workbook or CSV, with total rows set aside."""
    from rag import sheet_sql
    from rag.xlsx_sql import load_table_file

    p = Path(path)
    tables = load_table_file(p)
    if p.suffix.lower() in (".csv", ".tsv"):
        tables = {Path(filename).stem: df for df in tables.values()}
    out: list[Sheet] = []
    for name, df in tables.items():
        if df is None or not len(df.columns) or not len(df):
            continue
        keep = [not _is_total_row(r) for r in df.itertuples(index=False, name=None)]
        dropped = keep.count(False)
        if dropped:
            df = df[keep].reset_index(drop=True)
        sh = Sheet(filename, str(name), df, dropped)
        for c in df.columns:
            col = df[c]
            if sheet_sql._date_like(col):  # noqa: SLF001
                sh.roles[c] = "date"
            elif sheet_sql._numeric_ratio(col) >= 0.8:  # noqa: SLF001
                sh.roles[c] = "id" if _ID_NAME.search(str(c)) and not _AMOUNT_NAME.search(str(c)) else "number"
            else:
                sh.roles[c] = "group"
        out.append(sh)
    return out


def _of(sh: Sheet, role: str) -> list[str]:
    return [c for c, r in sh.roles.items() if r == role]


def _fmt(v: float, cents: bool = False) -> str:
    """12345.5 -> 12,345.50. `cents` keeps two decimals for a column that has them."""
    v = round(float(v), 2)
    return f"{int(v):,}" if v.is_integer() and not cents else f"{v:,.2f}"


def _dates(series):
    from rag import sheet_sql

    ords, _problem = sheet_sql._date_ordinals(series)  # noqa: SLF001
    return ords


def _month_of(o: float) -> str:
    import datetime as dt

    try:
        return dt.date.fromordinal(int(o)).strftime("%Y-%m")
    except (ValueError, OverflowError):
        return ""


def _say_months(months: list[str]) -> str:
    import calendar

    if len(months) == 12 and len({m[:4] for m in months}) == 1:
        return months[0][:4]
    return ", ".join(f"{calendar.month_name[int(m[-2:])]} {m[:4] if len(m) > 2 else ''}".strip() for m in months)


# --- one calculation over every row ---------------------------------------------------

_OPS = {"sum": "total", "avg": "average", "count": "count", "max": "highest", "min": "lowest"}


def calculate(sh: Sheet, op: str = "sum", column: str = "", *, filters: list | None = None, group_by: str = "",
              months: list[str] | None = None, top: int = 0, lowest: bool = False) -> dict:
    """Run one calculation on all rows of `sh`. Raises ValueError with a plain reason.

    `filters` is [{"column", "op": = != > >= < <= contains, "value"}]. `months` keeps rows
    of these "YYYY-MM" (or "MM" for any year). `group_by` is a column or "month".
    """
    import pandas as pd

    from rag import sheet_sql

    names = {str(c).strip().casefold(): c for c in sh.df.columns}

    def col(n: str):
        c = names.get(str(n or "").strip().casefold())
        if c is None:
            raise ValueError(f"there is no column called {n}. The columns are: {', '.join(map(str, sh.df.columns))}")
        return c

    op = {"average": "avg", "mean": "avg", "total": "sum", "maximum": "max", "minimum": "min"}.get(str(op).lower(), str(op).lower())
    if op not in _OPS:
        raise ValueError("the calculation must be sum, avg, count, max or min")
    df, said = sh.df, []
    mask = pd.Series(True, index=df.index)
    for f in filters or []:
        c, how, val = col(f.get("column")), str(f.get("op") or "="), str(f.get("value", "")).strip()
        want = sheet_sql._parse_cell(val)[0] if sh.roles.get(c) in ("number", "id") else None  # noqa: SLF001
        if want is not None:
            n = sheet_sql._num(df[c])  # noqa: SLF001
            hit = {"=": n == want, "!=": n != want, ">": n > want, ">=": n >= want, "<": n < want, "<=": n <= want}.get(how)
        else:
            k = df[c].astype(str).str.strip().str.casefold()
            hit = {"=": k == val.casefold(), "!=": k != val.casefold(),
                   "contains": k.str.contains(val.casefold(), regex=False)}.get(how)
        if hit is None:
            raise ValueError(f"cannot compare {c} with {how}")
        mask &= hit
        said.append(f"{c} {'is' if how == '=' else how} {val}")
    month = None
    if months or group_by == "month":
        dcols = _of(sh, "date")
        if not dcols:
            raise ValueError("this sheet has no column of dates")
        month = _dates(df[dcols[0]]).map(_month_of)
        if not (month != "").any():
            raise ValueError(f"the dates in {dcols[0]} cannot be read one way only (day first or month first)")
        if months:
            mask &= month.isin(months) | month.str[-2:].isin([m for m in months if len(m) == 2])
            said.append(f"{dcols[0]} is in {_say_months(months)}")
    used = int(mask.sum())
    vals = None
    c = ""
    if column or op != "count":
        c = col(column)
        vals = sheet_sql._num(df[c])  # noqa: SLF001
        cur = sheet_sql._currencies(df[c][mask])  # noqa: SLF001
        if op in ("sum", "avg") and len(cur) > 1:
            raise ValueError(f"{c} holds more than one currency ({', '.join(cur)}), so it cannot be added up")

    def one(sel) -> float:
        if op == "count" and vals is None:
            return float(int(sel.sum()))
        v = vals[sel].dropna()
        if op == "count":
            return float(len(v))
        if not len(v):
            return float("nan")
        return float({"sum": v.sum, "avg": v.mean, "max": v.max, "min": v.min}[op]())

    what = "count of rows" if vals is None else f"{_OPS[op]} of {c}"
    out: dict[str, Any] = {
        "file": sh.file, "sheet": sh.name, "rows_total": sh.rows, "rows_used": used, "what": what,
        "where": " and ".join(said), "op": op, "column": str(c), "left_out": sh.left_out,
    }
    if vals is not None:
        filled = df[c].notna() & (df[c].astype(str).str.strip() != "")
        out["not_numbers"] = int((mask & filled & vals.isna()).sum())
        out["cents"] = op != "count" and bool((vals.dropna() % 1 != 0).any())
    if group_by:
        key = month if group_by == "month" else df[col(group_by)].fillna("").astype(str).str.strip()
        groups = []
        for g in pd.unique(key[mask]):
            v = one(mask & (key == g))
            if v == v:
                groups.append((str(g) or "(blank)", v))
        groups.sort(key=(lambda t: t[0]) if group_by == "month" and not top else (lambda t: t[1]),
                    reverse=not (lowest or (group_by == "month" and not top)))
        out["group_by"] = "month" if group_by == "month" else str(col(group_by))
        out["groups_total"] = len(groups)
        out["groups"] = groups[:top] if top else groups
        out["ranked"] = bool(top) or lowest
    else:
        v = one(mask)
        out["value"] = None if v != v else v
    return out


def say(r: dict) -> str:
    """One calculation in plain words, with the rows it used."""
    cond = f" where {r['where']}" if r.get("where") else ""
    sheet = f"sheet {r['sheet']} in {r['file']}" if str(r["file"]).lower().endswith((".xlsx", ".xlsm")) else str(r["file"])
    basis = f"{r['rows_used']:,} of {r['rows_total']:,} rows, {sheet}"
    if r.get("left_out"):
        basis += f", without the {'total rows' if r['left_out'] > 1 else 'total row'} already in it"
    if r.get("not_numbers"):
        basis += f", {r['not_numbers']:,} cells that are not numbers left out"
    if "groups" in r:
        if not r["groups"]:
            return f"No rows match{cond} ({basis})."
        rows = "\n".join(f"{i}. {g}: {_fmt(v, r.get('cents'))}" if r.get("ranked") else f"- {g}: {_fmt(v, r.get('cents'))}" for i, (g, v) in enumerate(r["groups"], 1))
        more = r["groups_total"] - len(r["groups"])
        return (f"{r['what'][0].upper()}{r['what'][1:]} by {r['group_by']}{cond}:\n{rows}"
                + (f"\n({more:,} more not listed)" if more > 0 else "") + f"\n\n({basis})")
    if r["value"] is None:
        return f"No rows match{cond} ({basis})."
    return f"{r['what'][0].upper()}{r['what'][1:]}{cond}: {_fmt(r['value'], r.get('cents'))} ({basis})"


# --- reading a calculation out of the question ------------------------------------------

_MONTHS = {}
for _i, _names in enumerate((
    "january jan januari", "february feb februari", "march mar mac", "april apr", "may mei", "june jun", "july jul julai",
    "august aug ogos", "september sep sept", "october oct oktober okt", "november nov", "december dec disember dis"), 1):
    for _n in _names.split():
        _MONTHS[_n] = f"{_i:02d}"
_WORD_AVG = re.compile(r"\b(?:average|avg|mean|purata)\b|\u5e73\u5747", re.I)
_WORD_COUNT = re.compile(r"\bhow many\b|\bnumber of\b|\bcount\b|\bberapa banyak\b|\bbilangan\b|\u591a\u5c11(?:\u4e2a|\u5f20|\u7b14|\u6761|\u884c)|\u51e0\u4e2a", re.I)
_WORD_SUM = re.compile(r"\b(?:total|sum|how much|add up|jumlah|keseluruhan|berapa)\b|\u603b|\u5408\u8ba1|\u591a\u5c11", re.I)
_WORD_TOP = re.compile(r"\b(?:top|best|most|highest|biggest|largest|rank|ranking|ranked|leading|tertinggi|terbanyak|paling|terlaris)\b|\u6700|\u6392\u540d|\u6392\u884c", re.I)
_WORD_LOW = re.compile(r"\b(?:lowest|least|worst|smallest|fewest|terendah|paling sedikit)\b|\u6700\u4f4e|\u6700\u5c11|\u6700\u5dee", re.I)
_WORD_MAXMIN = re.compile(r"\b(?:maximum|max|minimum|min)\b", re.I)
_WORD_SALES = re.compile(r"\b(?:sales?|sell|sold|selling|revenue|turnover|earned?|spend|spent|buy|bought|amount|jualan|hasil|belanja)\b|\u9500\u552e|\u8425\u4e1a\u989d|\u91d1\u989d|\u5356", re.I)
_PER_MONTH = re.compile(r"\b(?:per|by|each|every)\s+month\b|\bmonthly\b|\bwhich month\b|\bmonth by month\b|\bsebulan\b|\bsetiap bulan\b|\bbulan mana\b|\u6bcf\u6708|\u54ea\u4e2a\u6708", re.I)
_OP_WORDS = (("not more than|no more than|at most|up to|<=", "<="), ("not less than|no less than|at least|minimum of|>=", ">="),
             ("more than|greater than|higher than|larger than|bigger than|above|over|exceeding|lebih daripada|melebihi|>|\u5927\u4e8e|\u8d85\u8fc7", ">"),
             ("less than|lower than|smaller than|below|under|kurang daripada|bawah|<|\u5c0f\u4e8e|\u4f4e\u4e8e", "<"))
_COND = re.compile(r"(?P<op>" + "|".join(w for w, _o in _OP_WORDS) + r")\s*(?:rm|myr|sgd|usd|s\$|us\$|\$)?\s*(?P<v>\d[\d,]*(?:\.\d+)?)\s*(?P<k>k|mil|million)?\b", re.I)
# "excluding Rice", "not in South": a filter turned round. Nothing is claimed for these here.
_NEGATED = re.compile(r"\b(?:exclud\w*|except|without|besides|other than|apart from|not|isn't|aren't|kecuali|selain|bukan|versus|vs|compare\w*|difference|between|ratio|percent\w*|share)\b|%|\u9664\u4e86|\u4e0d\u542b|\u6bd4\u8f83", re.I)
_FILLER = set("""a an the of in on at for from to by per each every and or is are was were be been being do does did done can could would will shall
should may might you your we our us i me my it its this that these those there here what whats which who whom whose how much many show tell give list find get
calculate compute work out add up please pls kindly need want know just only all whole entire full overall altogether together so far now then also with within during as
total totals sum amount amounts value values figure figures number numbers count counts average avg mean maximum max minimum min highest lowest most least best worst
top bottom biggest largest smallest fewest rank ranking ranked order ordered sorted sort descending ascending leading sales sale sell sells selling sold revenue turnover
earn earned earning make made spend spent buy bought cost costs money paid income file files sheet sheets excel spreadsheet table data attached attachment document
column columns row rows record records entry entries line lines item items transaction transactions invoice invoices order orders customer customers product products
month months monthly year years date dates day days unit units quantity qty pieces pcs business company shop store ok okay hi hello thanks thank
berapa jumlah purata untuk pada dalam bagi yang apakah ialah adalah tolong semua keseluruhan jualan hasil bulan tahun tertinggi terendah terbanyak banyak paling
terlaris sedikit mengikut setiap rm myr sgd usd ringgit dollar dollars has have had got than when""".split())
# A time this module cannot turn into a filter. Seen in a question, no figure is claimed for it.
_OTHER_TIME = re.compile(
    r"\b(?:today|yesterday|(?:last|this|next|past)\s+(?:\w+\s+)?(?:day|week|month|quarter|year|weekend)s?|q[1-4]|quarter(?:ly)?|week(?:ly)?|daily|per day"
    r"|before|after|since|until|between|minggu|semalam|hari ini|bulan lepas|tahun lepas)\b|\u4eca\u5929|\u6628\u5929|\u4e0a\u5468|\u4e0a\u6708|\u672c\u6708|\u53bb\u5e74|\u5b63\u5ea6", re.I)


def _names_column(q: str, c: str) -> bool:
    n = re.sub(r"[_\s]+", " ", str(c)).strip().casefold()
    if len(n) < 2:
        return False
    if re.search(r"[\u3400-\u9fff]", n):
        return n in q
    forms = {n, n + "s", n + "es", n[:-1] if n.endswith("s") else n, n[:-1] + "ies" if n.endswith("y") else n}
    return any(re.search(rf"(?<!\w){re.escape(f)}(?!\w)", q) for f in forms)


def plan(question: str, sh: Sheet) -> dict | None:
    """Arguments for `calculate`, or None when the question is not clearly one figure or list."""
    q = re.sub(r"[_\s]+", " ", question or "").casefold()
    if _OTHER_TIME.search(q) or _NEGATED.search(q):
        return None
    conds = list(_COND.finditer(q))
    q_all, q = q, _COND.sub(" ", q)
    nums, groups = _of(sh, "number"), _of(sh, "group") + _of(sh, "id")
    top, low, avg = bool(_WORD_TOP.search(q)), bool(_WORD_LOW.search(q)), bool(_WORD_AVG.search(q))
    count = bool(_WORD_COUNT.search(q))
    asks_sum = bool(_WORD_SUM.search(q))
    sales = bool(_WORD_SALES.search(q))
    if not (top or low or avg or count or asks_sum or sales or _WORD_MAXMIN.search(q)):
        return None
    # The number column: named in the question, or the one money or quantity column there is.
    named = [c for c in nums if _names_column(q, c)]
    money = [c for c in nums if _AMOUNT_NAME.search(str(c)) and not _UNIT_PRICE.search(str(c))]
    qty = [c for c in nums if _QTY_NAME.search(str(c)) and not _UNIT_PRICE.search(str(c))]
    metric = max(named, key=lambda c: len(str(c))) if named else ""
    assumed = False
    if not metric and not count:
        pick = qty if re.search(r"\bunits?\b|\bquantity\b|\bpieces\b|\u6570\u91cf|\bkuantiti\b", q) else money
        if len(pick) > 1:  # "Unit price", "Total": the line total is the one people mean
            pick = [c for c in pick if re.search(r"total|amount|revenue|sales|jumlah|\u603b|\u91d1\u989d", str(c), re.I)] or pick
        if len(pick) != 1:
            return None
        metric, assumed = pick[0], True
    # Rows: a cell value of a text column standing alone in the question, and months.
    filters, used_cols = [], set()
    for c in _of(sh, "group"):
        vals = {v for v in sh.df[c].dropna().astype(str).str.strip().unique() if len(v) >= 2}
        if len(vals) > 2000:
            continue
        hits = [v for v in vals if (v.casefold() in q if re.search(r"[\u3400-\u9fff]", v)
                                    else re.search(rf"(?<!\w){re.escape(v.casefold())}(?!\w)", q))]
        hits = [v for v in hits if v.casefold() not in _MONTHS and not _names_column(q, v) or v.casefold() != str(c).casefold()]
        hits = [v for v in hits if not any(v != w and v.casefold() in w.casefold() for w in hits)]
        if len(hits) > 1:
            return None  # "Rice and Oil": two figures, left to the tables below
        if hits:
            filters.append({"column": c, "op": "=", "value": hits[0]})
            used_cols.add(c)
    for m in conds:
        before = q_all[: m.start()]
        near = [c for c in nums if _names_column(before[-40:], c)]
        c = near[-1] if near else metric or (money[0] if len(money) == 1 else "")
        if not c:
            return None
        v = float(m["v"].replace(",", "")) * {"k": 1e3, "mil": 1e6, "million": 1e6}.get((m["k"] or "").lower(), 1)
        how = next(o for w, o in _OP_WORDS if re.fullmatch(w, m["op"], re.I))
        filters.append({"column": c, "op": how, "value": f"{v:g}" if v < 1e6 else str(int(v))})
    years = re.findall(r"(?<![\w.,-])((?:19|20)\d\d)(?![\w-])", q)
    months = [m for w, m in _MONTHS.items() if re.search(rf"(?<!\w){w}(?!\w)", q) and not (w in ("may", "mac", "dis", "mar") and not re.search(
        rf"(?:\b(?:in|for|during|of|bulan|pada|and|vs|to)\s+{w}\b|\b{w}\s+(?:19|20)\d\d)", q))]
    months += [f"{int(m):02d}" for m in re.findall(r"(\d{1,2})\s*\u6708(?!\u4efd?\u5e95)", q) if 1 <= int(m) <= 12]
    months = sorted(set(months))
    if years and not months:
        if not _of(sh, "date"):
            return None
        months = [f"{i:02d}" for i in range(1, 13)]
    if len(years) > 1 or (len(months) > 1 and not years):
        return None
    if years:
        months = [f"{years[0]}-{m}" for m in months]
    if months and not _of(sh, "date"):
        return None
    # What to list it by.
    by = "month" if _PER_MONTH.search(q) else ""
    if not by:
        cand = [c for c in groups if c not in used_cols and _names_column(q, c)]
        lead = [c for c in cand if re.search(
            rf"(?:\b(?:by|per|each|every|which|what|top(?:\s+\d+)?|rank(?:ing)?(?:\s+(?:the|of|our))*|best|worst|(?:the\s+)?\d+|mengikut|setiap)\s+(?:\w+\s+){{0,2}}){re.escape(str(c).casefold()[:4])}", q)
            or re.search(r"[\u3400-\u9fff]", str(c))]
        if len(lead) > 1:
            lead = [c for c in lead if sh.roles[c] == "group"][:1] or lead[:1]
        by = lead[0] if lead else ""
        if not by and (top or low):
            by = cand[0] if len(cand) == 1 else ""
            if not by:
                if not metric or named and not _WORD_MAXMIN.search(q) and cand:
                    return None
    n = re.search(r"\b(?:top|best|bottom|worst|biggest|largest|highest|lowest)\s+(\d{1,3})\b|\b(\d{1,3})\s+(?:best|biggest|largest|highest|top|lowest|worst|most)\b|\u524d\s*(\d{1,3})", q)
    limit = int(next((g for g in n.groups() if g), 0)) if n else 0
    op = "avg" if avg else "count" if count and not metric else "sum"
    if not by and not avg and (top or low or _WORD_MAXMIN.search(q)):
        if not named:
            return None
        op = "min" if low or re.search(r"\bmin", q) else "max"
    if count and not metric and not by and not filters and not months and not re.search(
            r"\brows?\b|\brecords?\b|\bentries\b|\blines?\b|\binvoices?\b|\borders?\b|\btransactions?\b|\btotal\b|\u884c|\u7b14|\u5f20|\bbaris\b", q):
        return None
    if assumed and not by and not filters and not months and not (sales and (asks_sum or avg)):
        return None
    if not (top or low or avg or count or asks_sum or _WORD_MAXMIN.search(q)) and not (filters or months or by):
        return None  # "tell me about sales": a talk, not one figure
    if _not_used(q, sh, filters):
        return None
    return {"op": op, "column": metric, "filters": filters, "group_by": by, "months": months or None,
            "top": (limit or (10 if top or low else 0)) if by else 0, "lowest": low}


def _not_used(q: str, sh: Sheet, filters: list) -> list[str]:
    """Words of the question no part of the calculation stands for ("unpaid"). With one of these
    left over, a figure would look like the answer to something it did not take into account."""
    left = q
    for f in filters:
        left = left.replace(str(f["value"]).casefold(), " ")
    for c in sh.df.columns:
        n = re.sub(r"[_\s]+", " ", str(c)).strip().casefold()
        if len(n) >= 2:
            left = re.sub(rf"(?<!\w){re.escape(n)}(?:e?s)?(?!\w)", " ", left)
    for own in (sh.name, sh.file, Path(sh.file).stem):
        left = left.replace(own.casefold(), " ")
    words = re.findall(r"(?<![\w-])[a-z][a-z'-]{2,}(?![\w-])", left)
    return list(dict.fromkeys(w for w in words if w not in _FILLER and w not in _MONTHS and w.rstrip("s") not in _FILLER))[:5]


_FOLLOW = re.compile(r"^\s*(?:and|what about|how about|same for|dan|bagaimana dengan|\u90a3|\u90a3\u4e48)\b", re.I)


def follow_up(question: str, previous: str) -> str:
    """"and in March?" after "which product sold best?" is the earlier question with a month.
    Returns the joined question, or "" when this is not a short follow-up."""
    if not previous or len(question) > 60 or not _FOLLOW.match(question):
        return ""
    prev, low = previous, question.casefold()
    if any(re.search(rf"(?<!\w){m}(?!\w)", low) for m in _MONTHS) or re.search(r"\b(?:19|20)\d\d\b", low):
        prev = re.sub(r"(?<!\w)(?:in|for|during)\s+(?:" + "|".join(_MONTHS) + r"|(?:19|20)\d\d)(?:\s+(?:19|20)\d\d)?(?!\w)", " ", prev, flags=re.I)
    return prev.rstrip(" ?.!") + " " + _FOLLOW.sub("", question).strip()


def compute(question: str, sheets: list[Sheet]) -> list[dict]:
    """The figure or list the question asks for, one per sheet that can answer it (at most 4)."""
    q = (question or "").casefold()
    named = [s for s in sheets if len(s.name) > 2 and re.search(rf"(?<!\w){re.escape(s.name.casefold())}\s+(?:sheet|tab)|(?:sheet|tab)\s+{re.escape(s.name.casefold())}(?!\w)", q)]
    out = []
    for sh in (named or sheets):
        p = plan(question, sh)
        if not p:
            continue
        try:
            r = calculate(sh, p.pop("op"), p.pop("column"), **p)
        except ValueError:
            continue
        if r.get("value") is None and not r.get("groups"):
            continue
        out.append(r)
    return out[:4]


# --- what the model is given for a sheet --------------------------------------------------

FACTS_CHARS = 6000


def facts(sh: Sheet, question: str = "", *, limit: int = FACTS_CHARS) -> str:
    """Column totals and breakdowns over every row, so no figure has to come from a sample."""
    q = (question or "").casefold()
    nums = _of(sh, "number")
    lines = [f"Columns: {', '.join(map(str, sh.df.columns))}"]
    for c in nums[:12]:
        try:
            res = {op: calculate(sh, op, c) for op in ("sum", "avg", "min", "max", "count")}
            got, d = {k: v["value"] for k, v in res.items()}, bool(res["sum"].get("cents"))
        except ValueError as e:
            lines.append(f"{c}: {e}")
            continue
        if got["sum"] is not None:
            lines.append(f"{c}: total {_fmt(got['sum'], d)}, average {_fmt(got['avg'], d)}, lowest {_fmt(got['min'], d)}, highest {_fmt(got['max'], d)}, {_fmt(got['count'])} numbers")
    metric = sorted(nums, key=lambda c: (not _names_column(q, c), bool(_UNIT_PRICE.search(str(c))), not _AMOUNT_NAME.search(str(c))))[:2]
    groups = sorted(_of(sh, "group"), key=lambda c: (not _names_column(q, c), sh.df[c].nunique() > 60))[:6]
    parts = [(g, m) for g in (["month"] if _of(sh, "date") else []) + groups for m in (metric or [""])]
    size = sum(map(len, lines))
    for g, m in parts:
        if g != "month" and sh.df[g].nunique() >= max(sh.rows * 0.9, 2) and sh.rows > 20:
            continue  # one line per row is not a breakdown
        try:
            r = calculate(sh, "sum" if m else "count", m, group_by=g, top=0 if g == "month" else 25)
            n = calculate(sh, "count", "", group_by=g) if m else r
        except ValueError:
            continue
        rows = dict(n["groups"])
        text = f"{r['what'][0].upper()}{r['what'][1:]} by {r['group_by']}: " + "; ".join(
            f"{k} {_fmt(v, r.get('cents'))} ({_fmt(rows.get(k, 0))} rows)" for k, v in r["groups"][:36])
        if r["groups_total"] > len(r["groups"]):
            text += f"; and {r['groups_total'] - len(r['groups'])} smaller ones"
        if size + len(text) > limit:
            break
        size += len(text)
        lines.append(text)
    return "\n".join(lines)


def sample(sh: Sheet, n: int = 12) -> str:
    head = sh.df.head(n)
    row = lambda r: " | ".join("" if v is None or v != v else str(v) for v in r)  # noqa: E731
    return "\n".join([row(sh.df.columns)] + [row(r) for r in head.itertuples(index=False, name=None)])


def set_turn_sheets(sheets: list[Sheet]) -> None:
    _ctx.sheets = list(sheets)


def turn_sheets() -> list[Sheet]:
    return list(getattr(_ctx, "sheets", []) or [])


# --- long texts: the chat's own index -------------------------------------------------------

def chat_space(session_id: int, *, create: bool = False) -> dict | None:
    """The hidden knowledge space that holds this chat's long files."""
    from rag import store

    found = store.chat_spaces(int(session_id))
    if found or not create:
        return found[0] if found else None
    return store.create_space(f"Files of chat {int(session_id)}", config={"chat_session": int(session_id)})


def drop_chat_space(session_id: int | None) -> None:
    """A deleted chat takes its index with it (None: every chat was deleted)."""
    from rag import store

    for sp in store.chat_spaces(session_id):
        store.delete_space(int(sp["id"]))


def drop_file(path) -> None:
    """A file removed from a chat leaves its index too."""
    if Path(path).suffix.lower() in SHEET_EXT | {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
        return  # never indexed
    from rag import store

    want = str(Path(path).resolve())
    for sp in store.chat_spaces():
        for s in store.list_sources(int(sp["id"])):
            m = s.get("meta") if isinstance(s.get("meta"), dict) else {}
            if (m or {}).get("chat_path") == want:
                store.delete_source(int(s["id"]))


def index_file(session_id: int, path, filename: str) -> int:
    """Index one file for this chat (once). Returns its source id, or raises ValueError."""
    from rag import ingest, store

    sp = chat_space(session_id, create=True)
    want = str(Path(path).resolve())

    def find() -> int:
        for s in store.list_sources(int(sp["id"])):
            m = s.get("meta") if isinstance(s.get("meta"), dict) else {}
            if (m or {}).get("chat_path") == want and str(s.get("status")) == "ready":
                return int(s["id"])
        return 0

    sid = find()
    if sid:
        return sid
    out = ingest.ingest_paths(int(sp["id"]), [want], source_meta_for=lambda _p: {"chat_path": want, "chat_name": filename})
    sid = find()
    if not sid:
        raise ValueError(str(out.get("error") or "it could not be indexed")[:160])
    return sid


def passages(session_id: int, question: str, source_ids: dict[int, str], *, k: int = 8, limit: int = 12000) -> list[dict]:
    """The parts of the indexed files that match the question, best first."""
    from rag import retrieve

    sp = chat_space(session_id)
    if not sp or not source_ids:
        return []
    return _hits(retrieve.search(int(sp["id"]), question, depth="high", top_k=k, source_ids=list(source_ids)), source_ids, limit)


PART_CHARS = 1600


def _best_part(text: str, question: str) -> str:
    """At most PART_CHARS of a passage: the stretch that holds the most of the question's words."""
    if len(text) <= PART_CHARS:
        return text
    words = {w for w in re.findall(r"\w{3,}|[\u3400-\u9fff]{2}", (question or "").casefold())}
    low = text.casefold()
    starts = range(0, len(text) - PART_CHARS + 401, 400)
    at = max(starts, key=lambda i: (sum(w in low[i:i + PART_CHARS] for w in words), -i))
    if at:  # begin at a word, not inside one
        at = text.find(" ", at) + 1 or at
    return ("\u2026 " if at else "") + text[at:at + PART_CHARS].strip()


def _hits(out: dict, names: dict[int, str], limit: int) -> list[dict]:
    found, size = [], 0
    for h in (out or {}).get("hits") or []:
        text = str(h.get("text") or "").strip()
        if not text or size + min(len(text), PART_CHARS) > limit:
            continue
        text = _best_part(text, str(out.get("query") or ""))
        size += len(text)
        sid = int(h.get("source_id") or 0)
        found.append({
            "kind": "file", "title": names.get(sid) or str(h.get("title") or Path(str(h.get("path") or "file")).name),
            "place": str(h.get("heading") or h.get("section") or "")[:120], "text": text,
        })
    return found


def space_passages(space_id: int, question: str, *, k: int = 8, limit: int = 9000) -> tuple[str, list[dict]]:
    """(space name, passages) from a knowledge space the person chose for this chat."""
    from rag import retrieve, store

    sp = store.get_space(int(space_id))
    if not sp:
        return "", []
    names = {int(s["id"]): str(s.get("title") or Path(str(s.get("path") or "")).name) for s in store.list_sources(int(space_id))}
    return str(sp.get("name") or ""), _hits(retrieve.search(int(space_id), question, depth="high", top_k=k), names, limit)
