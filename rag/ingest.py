"""Deterministic ingest: authorize → extract → chunk → enrich → index → publish."""
from __future__ import annotations

import codecs
import fnmatch
import hashlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable

from rag import chunking, sira, store, vectors


_ARCH_SAFE = re.compile(r"[^a-z0-9_]+")


def revision_profile(space: dict | None) -> str:
    """Stamp profile + saved architecture + depth onto the revision row.

    Ingest still builds one hybrid index (DR-0006). Architecture is
    retrieve-time until a later epic owns a second indexer. The label must
    still name what Settings saved, or Rebuild after Manual/graph is a lie.
    """
    space = space or {}
    space_profile = str(space.get("profile") or "local").strip() or "local"
    depth = str(space.get("depth_default") or "high").strip() or "high"
    cfg = space.get("config") if isinstance(space.get("config"), dict) else {}
    arch = str((cfg or {}).get("architecture") or "hybrid").strip().lower() or "hybrid"
    arch = _ARCH_SAFE.sub("", arch)[:32] or "hybrid"
    return f"{space_profile}_{arch}_{depth}"[:80]


def _blob_dir(space_id: int) -> Path:
    return store.BLOB_DIR / str(int(space_id)) / "sources"


def _is_extracted_blob(path: Path, space_id: int) -> bool:
    try:
        return path.parent.resolve() == _blob_dir(space_id).resolve() and path.suffix.lower() == ".txt"
    except Exception:
        return False


def _docs_dir(space_id: int) -> Path:
    return store.BLOB_DIR / str(int(space_id)) / "Docs"


def child_vector_text(title_words: str, context: str, heading: str, text: str) -> str:
    """What the vector index reads for a child chunk.

    A real embedding model reads the file's title and the heading chain above the chunk
    ahead of its own words (contextual chunks, Anthropic 2024: top-20 retrieval failures
    down 35 to 49 percent). The built-in hash embedder only matches shared word pieces:
    the same words in front of every chunk of a file thinned its match on the chunk's
    own words (paraphrase bench, synonym questions at rank 1: 43 -> 41 of 64), so it
    reads the heading alone, as before. The text stored and cited is never changed.
    """
    head = heading
    try:
        from rag import embed

        if embed.backend_name() == "model":
            where = " > ".join(x for x in (title_words, context) if x)
            if where and where != heading:
                head = f"{where}\n{heading}"
    except Exception:
        pass
    return f"{head}\n{text}"


def _title_words(name: str) -> str:
    """"q3_Travel-Budget.xlsx" -> "q3 Travel Budget": the file's title as words."""
    stem = Path(str(name or "")).stem
    stem = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", stem)
    return re.sub(r"[\s_\-.]+", " ", stem).strip()[:80]


def _original_basename(path: Path, space_id: int) -> str:
    """User filename. Docs copies are stored as {8hex}_{original_name}."""
    try:
        if path.parent.resolve() == _docs_dir(space_id).resolve():
            name = path.name
            hex8 = name[:8].lower()
            if len(name) > 9 and name[8] == "_" and all(c in "0123456789abcdef" for c in hex8):
                return name[9:]
    except Exception:
        pass
    return path.name


def rebuild_source_paths(srcs: list | None) -> list[str]:
    """Paths to re-ingest. Live original, then Docs original, then .txt blob."""
    out: list[str] = []
    for s in srcs or []:
        meta = s.get("meta") if isinstance(s.get("meta"), dict) else {}
        try:
            sid = int(s.get("space_id") or 0)
        except (TypeError, ValueError):
            sid = 0
        chosen = ""
        for raw in (s.get("path"), meta.get("original_path"), meta.get("docs_path")):
            if not raw:
                continue
            p = Path(str(raw))
            try:
                if p.is_file() and not (sid and _is_extracted_blob(p, sid)):
                    chosen = str(p)
                    break
            except Exception:
                continue
        if not chosen:
            blob = meta.get("blob")
            if blob and Path(str(blob)).is_file():
                chosen = str(blob)
        if chosen:
            out.append(chosen)
    return out


def backfill_docs_originals(space_id: int) -> dict:
    """Fill missing meta.docs_path from a still-live original (#34). Cannot invent bytes."""
    filled = 0
    already = 0
    missing = 0
    for src in store.list_sources(int(space_id)):
        meta = dict(src.get("meta") or {}) if isinstance(src.get("meta"), dict) else {}
        existing = str(meta.get("docs_path") or "")
        if existing and Path(existing).is_file():
            already += 1
            continue
        digest = str(src.get("content_hash") or "")
        dest = ""
        for raw in (src.get("path"), meta.get("original_path")):
            if not raw:
                continue
            p = Path(str(raw))
            if not p.is_file() or _is_extracted_blob(p, int(space_id)):
                continue
            dest = _retain_docs_original(int(space_id), p, digest)
            if dest:
                break
        if dest:
            meta["docs_path"] = dest
            store.update_source_status(
                int(src["id"]),
                str(src.get("status") or "ready"),
                meta=meta,
            )
            filled += 1
        else:
            missing += 1
    return {
        "ok": True,
        "space_id": int(space_id),
        "filled": filled,
        "already": already,
        "missing": missing,
    }


def _retain_docs_original(space_id: int, path: Path, digest: str) -> str:
    """Byte-faithful copy under space Docs/ for audit (RAG-BENCH-09). No encryption (P9)."""
    try:
        if not path.is_file():
            return ""
        docs_dir = store.BLOB_DIR / str(int(space_id)) / "Docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        # Already living in this space Docs/ — that IS the backup path.
        if path.parent.resolve() == docs_dir.resolve():
            return str(path.resolve())
        safe = f"{(digest or 'x')[:8]}_{path.name}"
        safe = safe.replace("/", "_").replace("\\", "_")
        dest = docs_dir / safe
        if dest.resolve() == path.resolve():
            return str(dest)
        if not dest.exists():
            shutil.copy2(path, dest)
        return str(dest)
    except Exception:
        return ""

TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".csv",
    ".tsv",
    ".xml",
    ".log",
    ".ipynb",
    ".rtf",
    ".html",
    ".css",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".sql",
    ".sh",
    ".ps1",
    ".xlsx",
    ".xlsm",
    ".docx",
    ".pptx",
    ".eml",
}


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pdf_supported() -> bool:
    """PDF text extraction is opportunistic — pypdf if the user installed it."""
    try:
        import pypdf  # noqa: F401

        return True
    except Exception:
        try:
            import PyPDF2  # noqa: F401

            return True
        except Exception:
            return False


def _pdf_text(path: Path) -> str:
    """Text per page, each under a `## Page N` heading the chunker carries into hits.

    Why a file gave nothing is left in `_pdf_text.last_error`, so ingest can say
    "encrypted" or "corrupt" instead of calling every failure a scanned PDF.
    """
    _pdf_text.last_error = ""  # type: ignore[attr-defined]
    try:
        try:
            from pypdf import PdfReader
        except Exception:
            from PyPDF2 import PdfReader  # type: ignore[no-redef]
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                opened = reader.decrypt("")
            except Exception:
                opened = 0
            if not opened:
                _pdf_text.last_error = "encrypted PDF - needs a password"  # type: ignore[attr-defined]
                return ""
        n_pages = len(reader.pages)
    except Exception:
        _pdf_text.last_error = "not a readable PDF (corrupt or truncated)"  # type: ignore[attr-defined]
        return ""
    if not n_pages:
        _pdf_text.last_error = "PDF has no pages"  # type: ignore[attr-defined]
        return ""
    out: list[str] = []
    # Every page: a cap here dropped page 201 onward without telling anyone.
    for i in range(n_pages):
        try:
            text = (reader.pages[i].extract_text() or "").strip()
        except Exception:
            text = ""
        if text:
            # A line of page text that starts with '#' would become the heading and
            # the citation would name it instead of the page.
            out.append(f"## Page {i + 1}\n" + re.sub(r"(?m)^(\s*)#", r"\1\\#", text))
    return "\n\n".join(out)


_pdf_text.last_error = ""  # type: ignore[attr-defined]


def xlsx_supported() -> bool:
    """Spreadsheet extraction needs openpyxl. Declared in requirements, checked anyway."""
    try:
        import openpyxl  # noqa: F401

        return True
    except Exception:
        return False


# Binary lanes whose extractor rides a third-party package. An install that lacks the
# package must SAY the lane is down, never hand back an empty string that retrieval
# reports as "no evidence" (R-0011 — a silent fallback is a lie). Stdlib-only lanes
# (.docx, .pptx) are absent on purpose: they cannot go missing.
_EXTRACTOR_GATES: list[tuple[frozenset[str], str, object]] = [
    (frozenset({".pdf"}), "pdf needs text extract - pip install pypdf", pdf_supported),
    (
        frozenset({".xlsx", ".xlsm"}),
        "spreadsheet needs text extract - pip install openpyxl",
        xlsx_supported,
    ),
]


def extractor_gap(suffix: str) -> str:
    """Reason this suffix cannot be extracted here, or "" when the lane is healthy."""
    suffix = (suffix or "").lower()
    for suffixes, reason, probe in _EXTRACTOR_GATES:
        if suffix in suffixes and not probe():  # type: ignore[operator]
            return reason
    return ""


def _xlsx_text(path: Path) -> str:
    """Every sheet's cells as readable rows, so embeddings see the data, not zip bytes.

    Small sheets (Summary/KPI) are emitted first so parent-child chunking keeps
    them intact near the top instead of burying them under detail-row dumps.
    """
    try:
        import openpyxl
    except Exception:
        return ""
    try:
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    except Exception:
        return ""
    sheets: list[tuple[int, str, list[str], str]] = []
    try:
        for ws in wb.worksheets:
            title = (ws.title or "").strip()
            if title.casefold() in {"questions", "readme"}:
                continue
            # A hidden sheet is often a draft or a private note. It is still searched, but
            # the label travels with every passage so a citation never presents it as a
            # sheet anyone can see.
            if getattr(ws, "sheet_state", "visible") != "visible":
                title = f"{title} (hidden sheet)"
            rows: list[str] = []
            cell_rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True):
                # Empty cells keep their column (as `_csv_text` does): dropping them slid
                # every later value under the wrong header. Trailing blanks are trimmed;
                # a line break inside a cell becomes a space so a row stays one line.
                cells = ["" if c is None else re.sub(r"\s+", " ", str(c)).strip() for c in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append(" | ".join(cells))
                    cell_rows.append(cells)
            if rows:
                # A title line above the header ("Quarterly export generated by ERP v9") is
                # a note about the sheet, not the column names every row chunk must carry
                # (a CSV got this first; see _csv_text). It goes in the index, not the rows.
                note = ""
                try:
                    from rag.xlsx_sql import banner_rows_above_header

                    n_banner = banner_rows_above_header(cell_rows)
                except Exception:
                    n_banner = 0
                if n_banner:
                    note = " (" + "; ".join(" ".join(c for c in r if c) for r in cell_rows[:n_banner]) + ")"
                    rows = rows[n_banner:]
                sheets.append((len(rows), title, rows, note))
    finally:
        try:
            wb.close()
        except Exception:
            pass
    if not sheets:
        return ""
    # Smallest sheets first (KPIs), then large fact tables
    sheets.sort(key=lambda t: (t[0], t[1].casefold()))
    # The first row is the header; the count is the rows of data under it.
    index_lines = [f"- {title} ({max(n - 1, 0)} rows){note}" for n, title, _, note in sheets]
    out: list[str] = ["## Spreadsheet index\n" + "\n".join(index_lines)]
    for _n, title, rows, _note in sheets:
        out.append(f"## Sheet: {title}\n" + "\n".join(rows))
    return "\n\n".join(out).strip()


def _csv_text(path: Path, raw_text: str, delimiter: str = ",") -> str:
    """Delimited rows as a sheet extract, same shape as `_xlsx_text`.

    Without this a .csv fell through to raw bytes: no `## Sheet:` line, so every
    parent heading came back empty and the header row never travelled with the
    later row windows. Rows stayed intact, but "whole-row children under sheet
    parents" was only half true. Stdlib csv, never a split on ',' — a quoted
    comma has to stay inside its cell.
    """
    import csv as _csv
    import io

    rows: list[str] = []
    cell_rows: list[list[str]] = []
    try:
        # Tab-separated exports do not quote. Treating a leading '"' as a quote made
        # the reader swallow the following rows into one cell.
        quoting = _csv.QUOTE_NONE if delimiter == "\t" else _csv.QUOTE_MINIMAL
        for row in _csv.reader(io.StringIO(raw_text, newline=""), delimiter=delimiter, quoting=quoting):
            # Keep empty cells in place: dropping them slid "30" under "name" in
            # "1,,30". A line break inside a cell becomes a space so the chunker
            # never cuts one record in two.
            cells = [re.sub(r"\s+", " ", str(c)).strip() for c in row]
            while cells and not cells[-1]:
                cells.pop()
            if cells:
                rows.append(" | ".join(cells))
                cell_rows.append(cells)
    except Exception:
        return ""
    if not rows:
        return ""
    # A title line above the header ("Quarterly export generated by ERP v9") is a note
    # about the file, not the column names every later row chunk must carry.
    note = ""
    try:
        from rag.xlsx_sql import banner_rows_above_header

        n_banner = banner_rows_above_header(cell_rows)
    except Exception:
        n_banner = 0
    if n_banner:
        note = " (" + "; ".join(" ".join(c for c in r if c) for r in cell_rows[:n_banner]) + ")"
        rows = rows[n_banner:]
    title = (path.stem or path.name).strip() or "csv"
    index = f"## Spreadsheet index\n- {title} ({max(len(rows) - 1, 0)} rows){note}"
    return f"{index}\n\n## Sheet: {title}\n" + "\n".join(rows)


# Suffixes whose extract is sheet rows, so chunking packs whole rows. `.xls` is
# gone on purpose: it is absent from TEXT_SUFFIXES and has no extractor branch, so
# naming it here only advertised support that never existed.
TABLE_SUFFIXES = {".xlsx", ".xlsm", ".csv", ".tsv"}

_SHEET_MARKERS = ("## Sheet:", "## Spreadsheet index")


def is_table_text(path: Path, text: str) -> bool:
    """Is this extract sheet rows? Decided on provenance/content, never on suffix.

    The rebuild path re-ingests the extracted `{digest}_{stem}.txt` blob (see
    `rebuild_source_paths`), whose suffix is `.txt`. Keying table-ness off the
    suffix there sent sheet rows back through the paragraph windower, which
    char-splits mid-row — the exact defect `chunking._window_rows` exists to
    prevent, returning on every rebuild after the original file was gone.
    """
    suffix = Path(path).suffix.lower()
    if suffix in TABLE_SUFFIXES:
        return True
    # The sniff is scoped to .txt on purpose. That is the shape the blob is written
    # in, and widening it would re-chunk every markdown file that happens to hold a
    # pipe table — a silent boundary move on an already-scored corpus.
    if suffix != ".txt":
        return False
    head = (text or "")[:20000]
    if any(marker in head for marker in _SHEET_MARKERS):
        return True
    # No marker (an extract whose header scrolled past the window): call it a table
    # only when most lines really are rows.
    lines = [ln for ln in head.splitlines() if ln.strip()]
    if len(lines) < 4:
        return False
    piped = sum(1 for ln in lines if " | " in ln)
    return piped >= max(4, int(0.6 * len(lines)))


def _ooxml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _docx_text(path: Path) -> str:
    """Body text in document order. Stdlib only.

    Heading styles become markdown headings (so chunks and citations carry the
    section) and a table becomes one line per row instead of one line per cell.
    Footnotes, headers and footers follow the body.
    """
    import zipfile
    from xml.etree import ElementTree as ET

    def attr(el, name: str) -> str:
        return next((v for k, v in el.attrib.items() if _ooxml_local(k) == name), "")

    try:
        with zipfile.ZipFile(str(path)) as z:
            root = ET.fromstring(z.read("word/document.xml"))
            extras = []
            for n in sorted(z.namelist()):
                if re.match(r"word/(footnotes|endnotes|header\d*|footer\d*)\.xml$", n):
                    try:
                        extras.append(ET.fromstring(z.read(n)))
                    except Exception:
                        pass
            try:
                styles = ET.fromstring(z.read("word/styles.xml"))
            except Exception:
                styles = None
    except Exception:
        return ""

    # style id -> heading level, from the style's name, its outline level, or the
    # style it is based on. Matching the id alone missed every custom heading style.
    levels: dict[str, int] = {}
    based: dict[str, str] = {}
    for st in (styles.iter() if styles is not None else ()):
        if _ooxml_local(st.tag) != "style":
            continue
        sid = attr(st, "styleId")
        for child in st.iter():
            tag = _ooxml_local(child.tag)
            if tag == "name":
                name = attr(child, "val")
                m = re.match(r"heading\s*(\d)", name, re.I)
                if m:
                    levels[sid] = int(m.group(1))
                elif name.lower() == "title":
                    levels[sid] = 1
            elif tag == "outlineLvl" and attr(child, "val").isdigit():
                levels.setdefault(sid, int(attr(child, "val")) + 1)
            elif tag == "basedOn":
                based[sid] = attr(child, "val")

    def heading_level(p) -> int:
        for el in p.iter():
            if _ooxml_local(el.tag) == "pStyle":
                raw = sid = attr(el, "val")
                for _ in range(6):
                    if sid in levels:
                        return min(6, max(1, levels[sid]))
                    if sid not in based:
                        break
                    sid = based[sid]
                if raw.lower() == "title":
                    return 1
                m = re.match(r"heading\s*(\d)", raw, re.I)
                return min(6, int(m.group(1))) if m else 0
        return 0

    def para_text(node, skip_tables: bool = False) -> str:
        """Run text, with tabs and line breaks kept as spaces. A text box is stored
        twice (Choice and Fallback); only the first copy is read."""
        bits: list[str] = []

        def collect(el) -> None:
            for child in el:
                tag = _ooxml_local(child.tag)
                if tag == "t" and child.text:
                    bits.append(child.text)
                elif tag in ("tab", "br", "cr"):
                    bits.append(" ")
                elif tag == "tbl" and skip_tables:
                    continue
                elif tag != "Fallback":
                    collect(child)

        collect(node)
        return re.sub(r"[ \t]+", " ", "".join(bits)).strip()

    out: list[str] = []

    def table(tbl) -> None:
        nested: list = []
        for tr in (r for r in tbl if _ooxml_local(r.tag) == "tr"):
            cells = []
            for tc in (c for c in tr if _ooxml_local(c.tag) == "tc"):
                # para_text would read a table inside the cell as run-together
                # text; the inner table gets its own rows after this row.
                cells.append(para_text(tc, skip_tables=True))
                nested.extend(t for t in tc if _ooxml_local(t.tag) == "tbl")
            if any(cells):
                out.append(" | ".join(cells))
            for inner in nested:
                table(inner)
            nested = []

    def walk(node) -> None:
        for el in node:
            tag = _ooxml_local(el.tag)
            if tag == "p":
                text = para_text(el)
                if text:
                    level = heading_level(el)
                    out.append(f"\n{'#' * level} {text}\n" if level else text)
            elif tag == "tbl":
                table(el)
            elif tag != "Fallback":
                walk(el)  # body, sdt content, etc.

    walk(root)
    margin: list[str] = []
    for extra in extras:
        for p in extra.iter():
            if _ooxml_local(p.tag) == "p":
                text = para_text(p)
                if text and text not in margin:
                    margin.append(text)
    if margin:
        out.append("\n## Footnotes, headers and footers\n\n" + "\n".join(margin))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# --------------------------------------------------------------------------------------
# Tables inside Word, web pages and PDFs, read as tables (for the same maths a CSV gets)
# --------------------------------------------------------------------------------------

TABLE_DOC_SUFFIXES = (".docx", ".html", ".htm", ".pdf")


def _cell_text(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def docx_tables(path: Path) -> list[dict]:
    """Every table of a Word file, in the order the document shows them.

    Each is {"index", "rows", "issues"}. Merged cells (a span across columns or down
    rows) and a table inside a table are not given up on silently: they are listed in
    "issues" so the caller can say the table was not read as a table, and why.
    """
    import zipfile
    from xml.etree import ElementTree as ET

    try:
        with zipfile.ZipFile(str(path)) as z:
            root = ET.fromstring(z.read("word/document.xml"))
    except Exception:
        return []

    def text_of(node) -> str:
        bits: list[str] = []

        def collect(el) -> None:
            for child in el:
                tag = _ooxml_local(child.tag)
                if tag == "t" and child.text:
                    bits.append(child.text)
                elif tag in ("tab", "br", "cr"):
                    bits.append(" ")
                elif tag in ("tbl", "Fallback"):
                    continue
                else:
                    collect(child)
                    if tag == "p":
                        bits.append(" ")  # two paragraphs in one cell are two words, not one

        collect(node)
        return _cell_text("".join(bits))

    def one(tbl, index: int) -> dict:
        rows: list[list[str]] = []
        issues: list[str] = []
        for tr in (r for r in tbl if _ooxml_local(r.tag) == "tr"):
            cells = []
            for tc in (c for c in tr if _ooxml_local(c.tag) == "tc"):
                for el in tc.iter():
                    tag = _ooxml_local(el.tag)
                    if tag == "gridSpan" and any(v not in ("1",) for v in el.attrib.values()):
                        issues.append("it has merged cells")
                    elif tag == "vMerge":
                        issues.append("it has merged cells")
                    elif tag == "tbl" and el is not tc:
                        issues.append("it has a table inside a cell")
                cells.append(text_of(tc))
            if cells:
                rows.append(cells)
        return {"index": index, "rows": rows, "issues": list(dict.fromkeys(issues))}

    found: list[dict] = []

    def walk(node) -> None:
        for el in node:
            tag = _ooxml_local(el.tag)
            if tag == "tbl":
                found.append(one(el, len(found) + 1))
            elif tag != "Fallback":
                walk(el)

    walk(root)
    return found


class _TableGrab(HTMLParser):
    """Tables of an HTML page: rows of cell text, with merged cells and nesting noted."""

    _SKIP = {"script", "style", "noscript", "template", "svg", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[dict] = []
        self._stack: list[dict] = []
        self._cell: list[str] | None = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "table":
            if self._stack:
                self._stack[-1]["issues"].append("it has a table inside a cell")
            self._stack.append({"rows": [], "issues": [], "row": None, "nested": bool(self._stack)})
        elif not self._stack:
            return
        elif tag == "tr":
            self._stack[-1]["row"] = []
        elif tag in ("td", "th"):
            a = dict(attrs)
            for key in ("colspan", "rowspan"):
                v = str(a.get(key) or "1").strip()
                if v.isdigit() and int(v) > 1:
                    self._stack[-1]["issues"].append("it has merged cells")
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip or not self._stack:
            return
        top = self._stack[-1]
        if tag in ("td", "th") and self._cell is not None:
            if top["row"] is None:
                top["row"] = []
            top["row"].append(_cell_text("".join(self._cell)))
            self._cell = None
        elif tag == "tr" and top["row"] is not None:
            if top["row"]:
                top["rows"].append(top["row"])
            top["row"] = None
        elif tag == "table":
            done = self._stack.pop()
            if not done["nested"]:
                self.tables.append({"rows": done["rows"], "issues": list(dict.fromkeys(done["issues"]))})

    def handle_data(self, data):
        if self._cell is not None and not self._skip:
            self._cell.append(data)


def html_tables(html: str) -> list[dict]:
    """Every top-level table of an HTML page, numbered in page order."""
    p = _TableGrab()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        pass
    return [{"index": i, **t} for i, t in enumerate(p.tables, 1)]


def pdf_tables(path: Path) -> list[dict]:
    """Tables in a PDF's text layer, only where the columns come out clean.

    The page is read with its layout kept (pypdf), and a block of three or more
    consecutive lines that each split into two or more cells at a gap of two spaces or
    more is a candidate. It is read as a table only when every row has the same number
    of cells and each column lines up (cells start, or end, at the same place down the
    rows). Anything else is still returned, with an issue, so the caller can say a
    table was seen and not read as one. Each result carries its page.
    """
    try:
        try:
            from pypdf import PdfReader
        except Exception:
            from PyPDF2 import PdfReader  # type: ignore[no-redef]
        reader = PdfReader(str(path))
        if reader.is_encrypted and not reader.decrypt(""):
            return []
        pages = []
        for i in range(len(reader.pages)):
            try:
                pages.append(reader.pages[i].extract_text(extraction_mode="layout") or "")
            except Exception:
                try:
                    pages.append(reader.pages[i].extract_text() or "")
                except Exception:
                    pages.append("")
    except Exception:
        return []

    def split(line: str) -> list[tuple[int, int, str]]:
        cells = []
        for m in re.finditer(r"\S+(?: \S+)*", line):
            cells.append((m.start(), m.end(), m.group(0)))
        return cells

    found: list[dict] = []
    for pno, page in enumerate(pages, 1):
        run: list[list[tuple[int, int, str]]] = []

        def flush() -> None:
            nonlocal run
            if len(run) >= 3:
                issues: list[str] = []
                widths = {len(r) for r in run}
                if len(widths) > 1:
                    issues.append("its rows have different numbers of cells")
                else:
                    for j in range(next(iter(widths))):
                        starts = [r[j][0] for r in run]
                        ends = [r[j][1] for r in run]
                        if max(starts) - min(starts) > 2 and max(ends) - min(ends) > 2:
                            issues.append("its columns do not line up in the text")
                            break
                found.append({"index": len(found) + 1, "page": pno,
                              "rows": [[c[2] for c in r] for r in run], "issues": issues})
            run = []

        for line in page.splitlines():
            cells = split(line)
            if len(cells) >= 2:
                run.append(cells)
            else:
                flush()
        flush()
    return found


def document_tables(path: Path) -> list[dict]:
    """Tables of a .docx, .html/.htm or .pdf, each {"index", "rows", "issues"}; [] for any other file."""
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if suffix == ".docx":
            return docx_tables(path)
        if suffix in (".html", ".htm"):
            return html_tables(_decode(path.read_bytes()))
        if suffix == ".pdf":
            return pdf_tables(path)
    except Exception:
        return []
    return []


def _pptx_show_order(z, names: list[str]) -> list[str]:
    """Slide files in the order the deck shows them.

    The file number is the order slides were CREATED. After any reorder, "Slide 3"
    by file name is not the third slide on screen, and the citation points wrong.
    """
    import posixpath
    from xml.etree import ElementTree as ET

    try:
        pres = ET.fromstring(z.read("ppt/presentation.xml"))
        rels = ET.fromstring(z.read("ppt/_rels/presentation.xml.rels"))
    except Exception:
        return names
    target = {}
    for r in rels:
        t = str(r.attrib.get("Target", ""))
        target[r.attrib.get("Id")] = t.lstrip("/") if t.startswith("/") else posixpath.normpath(posixpath.join("ppt", t))
    ordered = []
    for el in pres.iter():
        if _ooxml_local(el.tag) == "sldId":
            rid = next((v for k, v in el.attrib.items() if k.startswith("{") and _ooxml_local(k) == "id"), None)
            if target.get(rid) in names:
                ordered.append(target[rid])
    return ordered or names


def _pptx_notes(z, slide_name: str) -> list[str]:
    """Speaker-notes text for one slide, found through the slide's relationships.

    Notes files are not numbered like their slides, so the .rels is the only pairing.
    """
    import posixpath
    from xml.etree import ElementTree as ET

    folder, base = posixpath.split(slide_name)
    try:
        rels = ET.fromstring(z.read(f"{folder}/_rels/{base}.rels"))
    except Exception:
        return []
    for rel in rels:
        if str(rel.attrib.get("Type", "")).endswith("/notesSlide"):
            target = posixpath.normpath(posixpath.join(folder, rel.attrib.get("Target", "")))
            try:
                root = ET.fromstring(z.read(target))
            except Exception:
                return []
            # Skip the slide-number placeholder by its type. Filtering on "is it a
            # number" also threw away a real note that says "2025".
            shapes = [sp for sp in root.iter() if _ooxml_local(sp.tag) == "sp"] or [root]
            texts: list[str] = []
            for sp in shapes:
                if any(_ooxml_local(e.tag) == "ph" and e.attrib.get("type") == "sldNum" for e in sp.iter()):
                    continue
                texts += [t.text.strip() for t in sp.iter()
                          if _ooxml_local(t.tag) == "t" and t.text and t.text.strip()]
            return texts
    return []


def _eml_text(raw: bytes) -> str:
    """An email as text: subject as the heading, then who/when, body, attachment
    names, and any forwarded message it carries."""
    import email
    from email import policy

    def part_text(part) -> str:
        try:
            text = part.get_content()
        except Exception:
            # Unknown or wrong charset: decode what is there rather than lose the mail.
            text = _decode(part.get_payload(decode=True) or b"")
        return html_to_text(text)[1] if part.get_content_subtype() == "html" else str(text)

    def render(msg, level: int) -> str:
        try:
            body = msg.get_body(preferencelist=("plain", "html"))
        except Exception:
            body = None
        head = [f"{'#' * level} {msg.get('Subject') or '(no subject)'}"]
        head += [f"{k}: {msg[k]}" for k in ("From", "To", "Cc", "Date") if msg.get(k)]
        out = "\n".join(head) + "\n\n" + (part_text(body).strip() if body is not None else "")
        names, forwarded = [], []
        for att in msg.iter_attachments():
            if att.get_content_type() == "message/rfc822" and level < 4:
                try:
                    forwarded.append(render(att.get_content(), level + 1))
                except Exception:
                    names.append(att.get_filename() or "forwarded message (unreadable)")
            elif att.get_filename():
                names.append(att.get_filename())
        if forwarded:
            out += "\n\n" + "\n\n".join(forwarded)
        if names:
            out += f"\n\nAttachments (not indexed): {', '.join(names)}"
        return out

    try:
        return render(email.message_from_bytes(raw, policy=policy.default), 1).strip()
    except Exception:
        return ""


def _pptx_text(path: Path) -> str:
    """Per-slide text from <a:t> runs across ppt/slides/slideN.xml. Stdlib only."""
    import fnmatch
    import re
    import zipfile
    from xml.etree import ElementTree as ET

    out: list[str] = []
    try:
        with zipfile.ZipFile(str(path)) as z:
            names = [n for n in z.namelist() if fnmatch.fnmatch(n, "ppt/slides/slide*.xml")]
            names.sort(key=lambda n: int((re.search(r"(\d+)", n) or [0, 0])[1]))
            names = _pptx_show_order(z, names)
            for i, name in enumerate(names, 1):
                try:
                    root = ET.fromstring(z.read(name))
                except Exception:
                    continue
                texts = [t.text for t in root.iter() if _ooxml_local(t.tag) == "t" and t.text]
                notes = _pptx_notes(z, name)
                if notes:
                    texts.append("Speaker notes: " + " ".join(notes))
                if texts:
                    hidden = " (hidden)" if root.attrib.get("show") == "0" else ""
                    out.append(f"## Slide {i}{hidden}\n" + "\n".join(texts))
    except Exception:
        return ""
    return "\n\n".join(out).strip()


def _xml_text(raw: bytes) -> str:
    """Element-path lines, one record per paragraph.

    Every leaf and attribute becomes `path/to/leaf: value`, so a hit names where in
    the document it came from. A tag that repeats under one parent (the records)
    is indexed `tag[i]`, ends with a blank line so the chunker keeps it whole, and
    its parent gets a `## path` heading for the citation. Bytes go to the parser so
    the file's own encoding declaration decides how it is read.
    """
    from xml.etree import ElementTree as ET

    try:
        root = ET.fromstring(raw)
    except Exception:
        return ""
    out: list[str] = []

    def clean(t) -> str:
        return re.sub(r"\s+", " ", t or "").strip()

    def walk(el, path: str) -> None:
        for k, v in el.attrib.items():
            if clean(v):
                out.append(f"{path}/@{_ooxml_local(k)}: {clean(v)}")
        kids = list(el)
        if clean(el.text):
            out.append(f"{path}: {clean(el.text)}")
        if not kids:
            return
        counts: dict[str, int] = {}
        for c in kids:
            counts[_ooxml_local(c.tag)] = counts.get(_ooxml_local(c.tag), 0) + 1
        if any(n > 1 for n in counts.values()):
            out.append(f"\n## {path}\n")
        seen: dict[str, int] = {}
        for c in kids:
            tag = _ooxml_local(c.tag)
            seen[tag] = seen.get(tag, 0) + 1
            repeated = counts[tag] > 1
            walk(c, f"{path}/{tag}[{seen[tag]}]" if repeated else f"{path}/{tag}")
            if clean(c.tail):
                # Text after a child element ("code is <b>bold</b> 7421") belongs to
                # this element. ElementTree hangs it on the child's tail.
                out.append(f"{path}: {clean(c.tail)}")
            if repeated:
                out.append("")

    walk(root, _ooxml_local(root.tag))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# A log record starts at a timestamp or a level word; a stack trace's frames,
# "Caused by" and wrapped lines do not, so they stay glued to the record above.
_LOG_START = re.compile(
    r"^\s*(?:\[?\d{4}[-/]\d{2}[-/]\d{2}|\[?\d{2}:\d{2}:\d{2}|\[?[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}"
    r"|\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b)"
)
_LOG_DATE = re.compile(r"(\d{4}[-/]\d{2}[-/]\d{2})")


def _log_text(raw_text: str) -> str:
    """One paragraph per record, a `## date` heading when the date changes."""
    lines = [ln.rstrip() for ln in raw_text.splitlines() if ln.strip()]
    if not any(_LOG_START.match(ln) for ln in lines):
        return ""  # no recognisable records: keep the raw text
    records: list[list[str]] = []
    for ln in lines:
        if _LOG_START.match(ln) or not records:
            records.append([ln])
        else:
            records[-1].append(ln)
    out: list[str] = []
    date = ""
    for rec in records:
        m = _LOG_DATE.search(rec[0][:40])
        if m and m.group(1) != date:
            date = m.group(1)
            out.append(f"## {date}")
        out.append("\n".join(rec))
    return "\n\n".join(out).strip()


def _ipynb_text(raw_text: str) -> str:
    """Markdown cells as written (their headings stay headings); code cells indented
    as a code block, which also keeps a `# comment` from reading as a heading.
    Outputs are skipped: they are results, often huge base64 images, not the
    author's words."""
    import json as _json

    try:
        nb = _json.loads(raw_text)
        cells = nb["cells"] if "cells" in nb else nb["worksheets"][0]["cells"]
    except Exception:
        return ""
    out: list[str] = []
    for cell in cells:
        src = cell.get("source", cell.get("input", ""))
        src = "".join(src) if isinstance(src, list) else str(src or "")
        if not src.strip():
            continue
        if cell.get("cell_type") == "heading":  # nbformat 3
            out.append("#" * max(1, min(6, int(cell.get("level") or 1))) + " " + " ".join(src.split()))
        elif cell.get("cell_type") == "code":
            out.append("Code cell:\n" + "\n".join("    " + ln for ln in src.splitlines()))
        else:
            out.append(src.strip())
    return "\n\n".join(out).strip()


_RTF_SKIP = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "header", "footer", "headerl",
    "headerr", "footerl", "footerr", "fldinst", "themedata", "colorschememapping",
    "datastore", "latentstyles", "listtable", "listoverridetable", "generator", "object",
}
_RTF_TOKEN = re.compile(
    r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|([^\\{}]+)"
)


def _rtf_text(raw: bytes) -> str:
    """Plain text from RTF: control words dropped, \\par kept as a line end,
    non-text groups (font table, pictures) skipped."""
    src = raw.decode("latin-1")
    out: list[str] = []
    stack: list[tuple[bool, int]] = []  # (skipping, \uc fallback count)
    skipping, uc, skip_chars = False, 1, 0
    codepage = "cp1252"  # \ansicpg says otherwise for Cyrillic, Greek, Central European
    for m in _RTF_TOKEN.finditer(src):
        word, num, hexv, sym, brace, text = m.groups()
        if brace == "{":
            stack.append((skipping, uc))
        elif brace == "}":
            if stack:
                skipping, uc = stack.pop()
        elif word is not None:
            if word in _RTF_SKIP:
                skipping = True
            elif skipping:
                continue
            elif word in ("par", "line", "sect", "page", "row"):
                out.append("\n")
            elif word == "tab":
                out.append("\t")
            elif word == "cell":
                out.append(" | ")
            elif word == "ansicpg" and num:
                try:
                    "".encode(f"cp{num}")
                    codepage = f"cp{num}"
                except LookupError:
                    pass
            elif word == "uc" and num:
                uc = int(num)
            elif word == "u" and num:
                n = int(num)
                out.append(chr(n + 65536 if n < 0 else n))
                skip_chars = uc  # the ANSI fallback that follows is not text
            elif word == "emdash":
                out.append("\u2014")
            elif word == "endash":
                out.append("\u2013")
            elif word in ("lquote", "rquote"):
                out.append("'")
            elif word in ("ldblquote", "rdblquote"):
                out.append('"')
        elif hexv is not None:
            if skip_chars:
                skip_chars -= 1
            elif not skipping:
                out.append(bytes([int(hexv, 16)]).decode(codepage, errors="replace"))
        elif sym is not None:
            if sym == "*":
                skipping = True  # a destination we do not know is not body text
            elif skipping:
                continue
            elif sym in "{}\\":
                out.append(sym)
            elif sym == "~":
                out.append(" ")
            elif sym in "\r\n":
                out.append("\n")
        elif text is not None and not skipping:
            text = text.replace("\r", "").replace("\n", "")
            if skip_chars:
                text, skip_chars = text[skip_chars:], max(0, skip_chars - len(text))
            out.append(text)
    body = "".join(out)
    body = re.sub(r"[ \t]+\n", "\n", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def _flatten_json(obj, prefix: str = "") -> list[str]:
    """Structure-aware JSON → readable 'key path: value' lines for embedding."""
    lines: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                lines.extend(_flatten_json(v, key))
            else:
                lines.append(f"{key}: {v}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            key = f"{prefix}[{i}]"
            if isinstance(v, (dict, list)):
                lines.extend(_flatten_json(v, key))
                if isinstance(v, dict):
                    # Blank line after each record: the chunker cuts on paragraphs,
                    # so a record's fields are never split across two chunks.
                    lines.append("")
            else:
                lines.append(f"{key}: {v}")
    else:
        lines.append(f"{prefix}: {obj}" if prefix else str(obj))
    return lines


# Legacy East Asian text. Every one of these codecs accepts almost any pair of high bytes, so
# "decodes without errors" cannot name the right one. The right one turns the bytes into
# the everyday characters of a language; the wrong ones give a scatter of rare ones.
_COMMON_ZH = (
    "的一是不了人我在有他这這中大来來上国國个個到说說们們为為子和你地出道也时時年得就那要下以生会會自着著去之过過家学學对對可她里裡后後小么麼心多天而能好都然没沒日于於起还還发發成事只作当當想看文无無开開手十用主行方又如前所本见見经經头頭面公同三已老从從动動两兩长長知民样樣现現分将將外但身些与與高意进進把法此实實回二理美点點月明其种種声聲全工己话話儿兒者向情部正名定女问問力机機给給等几幾很业業最间間新什打便位因重被走电電四第门門相次东東政海口使教西再平真听聽世气氣信北少关關并並内內加化由却卻代军軍产產入先山五太水万萬市眼体體别別处處总總才场場师師书書比住员員九笑性通目华華报報立马馬命张張活难難神数數件安表原车車白应應路期叫死常提感金何更反合放做系虽雖带帶界品运運王题題线線"
    "，。、：；？！（）《》「」“”‘’"
)
_COMMON_JA = "日本人年大中出国時会事前後上下的者方何今間見行言思来分生同新手場気合自"
_COMMON_KO = "이다는을의가에하고로한지어서도리있사기인자대은아시수들것나그제스정주일전보여오부위과외같우비동라미내신마성원방해"
_EA_CODECS = ("gb18030", "big5", "shift_jis", "euc_jp", "cp949", "utf-16-le", "utf-16-be")


def _is_everyday(ch: str) -> bool:
    return ch in _COMMON_ZH or ch in _COMMON_JA or ch in _COMMON_KO or (
        "\u3041" <= ch <= "\u30ff" and ch != "\u30fb"
    )


# A pure Hangul run of at least this many syllables is Korean UTF-16 with no
# byte-order mark. Shorter runs stay refused: random buffers of those lengths
# still land inside the Hangul block often enough to be a false accept.
_HANGUL_RUN_MIN = 8


def _pure_hangul_run(text: str) -> bool:
    kept = [c for c in text if c.isalnum()]
    return len(kept) >= _HANGUL_RUN_MIN and all("\uac00" <= c <= "\ud7a3" for c in kept)


def _score_east_asian(data: bytes, whole: bool) -> tuple[str, float, bool]:
    """(codec, hit, unsure) for one window. Hit is 0 when no codec wins."""
    best, best_hit, unsure = "", 0.0, False
    for codec in _EA_CODECS:
        wide = codec.startswith("utf-16")
        if not wide and b"\x00" in data:
            continue
        body = data[: len(data) - len(data) % 2] if wide else data
        try:
            if whole:
                text = body.decode(codec)
            else:
                text = None
                for lo in range(0, 4):
                    try:
                        text = codecs.getincrementaldecoder(codec)().decode(body[lo:], False)
                        break
                    except UnicodeDecodeError:
                        continue
                if text is None:
                    continue
        except UnicodeDecodeError:
            continue
        far = [c for c in text if ord(c) > 127]
        if len(far) < 3 or not _mostly_printable(text):
            continue
        # Everyday-syllable list misses a short Korean phrase that is still
        # entirely Hangul. Accept that on UTF-16 only, and only at a length
        # where random buffers of the same size do not pass the same check.
        if wide and not best and _pure_hangul_run(text):
            # Do not override a legacy codec that already won this window.
            best, best_hit = codec, 1.0
            continue
        hit = sum(1 for c in far if _is_everyday(c)) / len(far)
        if wide and (hit < 0.5 or len(far) < 0.5 * len(text)):
            continue
        if hit >= 0.12 and hit > best_hit:
            best, best_hit = codec, hit
        elif not wide:
            unsure = True
    return best, best_hit, unsure


def _east_asian_codec(data: bytes, whole: bool = True):
    """(codec, "") for legacy CJK text or UTF-16 CJK with no mark; ("", "unsure") when the
    bytes are valid text in some legacy CJK codec but none is clearly the right one;
    ("", "") when it is not CJK text at all. A slice may be cut inside a character."""
    if whole and len(data) > 262144:
        # Score two capped windows, not the whole file once per codec. The start
        # window begins at the first non-ASCII byte. The end window is there so
        # an odd first window does not hide a clear encoding later in the file.
        first = len(data) - len(data.lstrip(bytes(range(128))))
        slices = [(data[first : first + 262144], False)]
        end_at = (len(data) - 262144) & ~1
        if end_at > first:
            slices.append((data[end_at : end_at + 262144], False))
    else:
        slices = [(data, whole)]
    best, best_hit, unsure = "", 0.0, False
    for sl, sl_whole in slices:
        codec, hit, sl_unsure = _score_east_asian(sl, sl_whole)
        if sl_unsure:
            unsure = True
        if codec and hit > best_hit:
            best, best_hit = codec, hit
    if best:
        return best, ""
    return "", ("unsure" if unsure else "")


def _decode(raw: bytes) -> str:
    # utf-8-sig first: plain utf-8 "succeeds" on a BOM and leaves it glued to the
    # first header cell or the opening brace of a JSON file.
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    wide = _wide_encoding(raw)
    if wide:
        try:
            return raw.decode(wide)
        except UnicodeDecodeError:
            pass
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    codec = _east_asian_codec(raw)[0]  # samples a window of a big file itself
    if codec:
        return raw.decode(codec, errors="replace")
    for enc in ("cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# Files with their own reader. Everything else is read as text, so it is checked first.
_OWN_READER = {".pdf", ".xlsx", ".xlsm", ".docx", ".pptx"}
BINARY_REASON = "Looks like a binary file, not text"
ENCODING_REASON = "Could not tell which text encoding this file uses. Save it as UTF-8 and add it again."
_HIGH = bytes(range(128, 256))
_CONTROL = bytes(set(range(32)) - {9, 10, 12, 13, 27} | {127})


def _wide_encoding(data: bytes) -> str:
    """"utf-16-le" or "utf-16-be" for UTF-16 text with no byte-order mark, else "".

    ASCII-range text in UTF-16 is a zero byte beside every letter, all on the same
    side. Random bytes have zeros too, but spread over both sides and far fewer.
    """
    n = len(data) - len(data) % 2
    if n < 2:
        return ""
    even, odd = data[0:n:2].count(0), data[1:n:2].count(0)
    zeros, units = even + odd, n // 2
    if zeros < 0.2 * units or max(even, odd) < 0.9 * zeros:
        return ""
    return "utf-16-be" if even > odd else "utf-16-le"


# Up to this size the sniff reads the whole file. Through 4 MB it reads a start
# window and an end window only (512 KB total, not the file). Above 4 MB it keeps
# the smaller head, middle and tail samples.
_SNIFF_WINDOW = 256 * 1024
_SNIFF_WHOLE_MAX = 4 * 1024 * 1024


def _sample_bytes(path: Path, size: int) -> list[bytes]:
    """Byte windows for the text sniff. Never the whole multi-megabyte file."""
    window = _SNIFF_WINDOW
    chunk = 64 * 1024
    with open(path, "rb") as fh:
        if size <= window:
            return [fh.read()]
        if size <= _SNIFF_WHOLE_MAX:
            head = fh.read(window)
            end_at = (size - window) & ~1
            if end_at <= 0:
                return [head]
            fh.seek(end_at)
            return [head, fh.read(window)]
        out = []
        for off in (0, (size // 2) & ~1, (size - chunk) & ~1):
            fh.seek(off)
            out.append(fh.read(chunk))
        return out


def _mostly_printable(text: str, floor: float = 0.95) -> bool:
    if not text:
        return True
    ok = sum(1 for ch in text if ch.isprintable() or ch in "\t\n\r\f\x1b")
    return ok / len(text) >= floor


def _chunk_is_text(data: bytes, whole: bool, hint: str = "") -> bool:
    """Does this slice of a file decode to mostly printable text?

    UTF-8 first, then UTF-16 (a byte-order mark, or zero bytes that all sit on one side),
    then a single-byte code page for old files with a few accented letters. Everything
    else is a program or data blob that would otherwise "decode" as Latin-1 junk.
    """
    if not data:
        return True
    if data[:3] == b"\xef\xbb\xbf":
        data = data[3:]
    if data[:2] == b"\xff\xfe":
        enc, body = "utf-16-le", data[2:]
    elif data[:2] == b"\xfe\xff":
        enc, body = "utf-16-be", data[2:]
    else:
        # `hint`: the file opened with a byte-order mark, so a slice from its middle
        # (CJK in UTF-16 has no zero bytes to give it away) is that encoding too.
        enc, body = hint or _wide_encoding(data), data
    if enc:
        body = body[: len(body) - len(body) % 2]
        # A slice may start or end inside a surrogate pair: allow one unit off each end.
        for lo, hi in ((0, 0),) if whole else ((0, 0), (2, 2)):
            try:
                return _mostly_printable(body[lo: len(body) - hi].decode(enc))
            except UnicodeDecodeError:
                continue
        return False
    if b"\x00" in data:
        # UTF-16 CJK text with no mark has the odd newline's zero byte, nothing like a pattern.
        return _east_asian_codec(data, whole)[0].startswith("utf-16")
    try:
        if whole:
            text = data.decode("utf-8")
        else:
            # A slice can start or end inside a multi-byte letter: skip the cut-off bytes.
            lead = 0
            while lead < 3 and lead < len(data) and (data[lead] & 0xC0) == 0x80:
                lead += 1
            text = codecs.getincrementaldecoder("utf-8")().decode(data[lead:], False)
        return _mostly_printable(text)
    except UnicodeDecodeError:
        pass
    # Not UTF-8. Legacy Chinese, Japanese or Korean text (or UTF-16 CJK with no mark) is
    # mostly high bytes too, so it is told apart by what it decodes to.
    if _east_asian_codec(data, whole)[0]:
        return True
    # Old single-byte text has a few accented letters; a file that is mostly
    # high bytes is not text.
    if len(data) - len(data.translate(None, _HIGH)) > 0.4 * len(data):
        return False
    # Windows text uses 0x80-0x9F for curly quotes and dashes (cp1252); in Latin-1 those are
    # control characters, so judge by cp1252 and fall back to Latin-1 for its few holes.
    try:
        text = data.decode("cp1252")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return _mostly_printable(text, 0.97)


def looks_binary(path: Path) -> bool:
    """A file that would be read as text but is a program or data blob.

    Judged by decoding, not by one 8 KB peek. Up to 256 KB the whole file is read.
    From there through 4 MB only a 256 KB start and a 256 KB end are read, and the
    end window decides, so an odd first window does not by itself mark the file
    binary. Above 4 MB, the head, middle and tail. A byte-order mark no longer
    waves a file through (its contents must decode as printable text), and UTF-16
    text without a mark, which is full of zero bytes, is read as the text it is.
    """
    from rag import media as media_mod

    suffix = path.suffix.lower()
    if suffix in _OWN_READER or suffix in media_mod.IMAGE_SUFFIXES or suffix in (
        media_mod.VIDEO_SUFFIXES | media_mod.AUDIO_SUFFIXES
    ):
        return False
    try:
        size = path.stat().st_size
        parts = _sample_bytes(path, size)
    except OSError:
        return False
    if not parts:
        return False
    hint = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}.get(parts[0][:2], "")
    if _SNIFF_WINDOW < size <= _SNIFF_WHOLE_MAX and len(parts) >= 2:
        return not _chunk_is_text(parts[-1], False, hint)
    whole = len(parts) == 1
    return not all(_chunk_is_text(p, whole, hint) for p in parts)


def unreadable_reason(path: Path) -> str:
    """"" when the file can be read as text, else the plain reason it is skipped.

    A file that is valid text in an old East Asian code page, but where none is clearly
    the right one, is not "binary": say the encoding could not be told.
    """
    if not looks_binary(path):
        return ""
    try:
        size = path.stat().st_size
        if 64 <= size <= 4 * 1024 * 1024:
            for data in _sample_bytes(path, size):
                if (
                    _east_asian_codec(data)[1] == "unsure"
                    and len(data.translate(None, _CONTROL)) == len(data)
                ):
                    return ENCODING_REASON
    except OSError:
        pass
    return BINARY_REASON


def media_mod_suffixes() -> set:
    from rag import media as media_mod

    return set(media_mod.IMAGE_SUFFIXES | media_mod.VIDEO_SUFFIXES | media_mod.AUDIO_SUFFIXES)


def _unreadable_container(path: Path) -> bool:
    """A .docx/.pptx/.xlsx that is not a valid Office zip (damaged, or another file renamed)."""
    import zipfile

    need = {".docx": "word/document.xml", ".pptx": "ppt/presentation.xml",
            ".xlsx": "xl/workbook.xml", ".xlsm": "xl/workbook.xml"}.get(path.suffix.lower())
    if not need:
        return False
    try:
        with zipfile.ZipFile(path) as z:
            return need not in z.namelist() or z.testzip() is not None
    except Exception:
        return True


def read_text_file(path: Path) -> tuple[str, str]:
    """Return (extracted_text, sha256). Applies type-aware normalize after extract."""
    from rag import normalize as norm
    from rag import media as media_mod

    raw = path.read_bytes()
    suffix = path.suffix.lower()
    text = ""
    if suffix == ".pdf":
        text = _pdf_text(path)
    elif suffix in (".xlsx", ".xlsm"):
        text = _xlsx_text(path)
    elif suffix == ".csv":
        decoded = _decode(raw)
        from .xlsx_sql import sniff_delimiter

        text = _csv_text(path, decoded, sniff_delimiter(decoded[:65536])) or decoded
    elif suffix == ".tsv":
        text = _csv_text(path, _decode(raw), "\t") or _decode(raw)
    elif suffix == ".xml":
        text = _xml_text(raw) or _decode(raw)
    elif suffix == ".log":
        # CRLF folded first: the fallback returned the raw text, so a Windows log
        # with no recognisable records kept a "\r" on every line.
        log_raw = _decode(raw).replace("\r\n", "\n")
        text = _log_text(log_raw) or log_raw
    elif suffix == ".ipynb":
        text = _ipynb_text(_decode(raw)) or _decode(raw)
    elif suffix == ".rtf":
        text = _rtf_text(raw)
    elif suffix == ".docx":
        text = _docx_text(path)
    elif suffix == ".pptx":
        text = _pptx_text(path)
    elif suffix == ".eml":
        text = _eml_text(raw)
    elif suffix in media_mod.VIDEO_SUFFIXES | media_mod.AUDIO_SUFFIXES:
        text = media_mod.transcribe_media(path)
    elif suffix in media_mod.IMAGE_SUFFIXES:
        text = media_mod.ocr_image(path)
    elif suffix in (".html", ".htm"):
        title, body = html_to_text(_decode(raw))
        text = (f"# {title}\n\n{body}" if title else body).strip() or _decode(raw)
    elif suffix == ".json":
        import json as _json
        try:
            text = "\n".join(_flatten_json(_json.loads(_decode(raw))))
            if not text.strip():
                text = _decode(raw)
        except Exception:
            text = _decode(raw)
    else:
        text = _decode(raw)

    # One line ending for every reader. A file saved on Windows (CRLF) or an old Mac (CR)
    # must chunk and rank exactly like the same file saved on Linux; only the hash below
    # was folded before, so the Windows CI read the same bench files differently.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    result = norm.normalize_text(text, path=path, suffix=suffix)
    # Identity is the EXTRACTED TEXT, not the container bytes. Re-ingesting an
    # .xlsx and re-ingesting its extracted .txt blob (the rebuild path) must
    # resolve to the same source, otherwise every rebuild duplicates the row.
    # Newline-agnostic so a blob written on Windows hashes like its source.
    digest = _hash_bytes(result.text.replace("\r\n", "\n").encode("utf-8", errors="replace"))
    # Stash import map on a thread-local-ish attribute for ingest to pick up
    read_text_file.last_import_map = list(result.import_map)  # type: ignore[attr-defined]
    read_text_file.last_meta = dict(result.meta)  # type: ignore[attr-defined]
    return result.text, digest


read_text_file.last_import_map = []  # type: ignore[attr-defined]
read_text_file.last_meta = {}  # type: ignore[attr-defined]


def iter_files(root: Path, *, max_files: int = 500) -> Iterable[Path]:
    root = Path(root)
    from rag import media as media_mod

    suffixes = TEXT_SUFFIXES | ({".pdf"} if pdf_supported() else set())
    if media_mod.video_audio_supported():
        suffixes |= media_mod.VIDEO_SUFFIXES | media_mod.AUDIO_SUFFIXES
    if media_mod.image_ocr_supported():
        suffixes |= media_mod.IMAGE_SUFFIXES
    if root.is_file():
        yield root
        return
    n = 0
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        suf = p.suffix.lower()
        if suf not in suffixes:
            continue
        if any(part.startswith(".") for part in p.parts):
            continue
        if "node_modules" in p.parts or "__pycache__" in p.parts or ".git" in p.parts:
            continue
        yield p
        n += 1
        if n >= max_files:
            break


def _source_has_chunks(source_id: int) -> bool:
    with store._conn() as conn:
        row = conn.execute("SELECT 1 FROM chunks WHERE source_id=? LIMIT 1", (int(source_id),)).fetchone()
    return row is not None


def _drop_replaced_sources(space_id: int, original_path: str, digest: str) -> None:
    """Delete earlier sources read from this same path whose content has changed."""
    if not original_path:
        return
    for old in store.list_sources(space_id):
        meta = old.get("meta") if isinstance(old.get("meta"), dict) else {}
        origins = _origins(meta)
        if old.get("content_hash") == digest:
            continue
        if original_path not in origins:
            # A rebuild reads the Docs copy of a file whose original is gone. That copy
            # belongs to the row it was made for; read differently now (for instance
            # after a newline fix), it replaces that row instead of sitting beside it.
            if _same_path(str(meta.get("docs_path") or ""), original_path):
                store.delete_source(int(old["id"]))
            continue
        if len(origins) == 1:
            store.delete_source(int(old["id"]))
            continue
        # Two files with identical text share one source row. Changing one of them
        # must not take the other's content out of the index: this path just stops
        # being one of the row's origins.
        origins.remove(original_path)
        meta = {**meta, "original_paths": origins, "original_path": origins[0]}
        store.update_source_status(int(old["id"]), str(old.get("status") or "ready"), meta=meta)


def _same_path(a: str, b: str) -> bool:
    """Whether two stored path strings name one file. `original_path` is resolved and a
    stored `docs_path` is not, so as strings they differ when the data folder sits behind
    a link or, on Windows, a short name (RUNNER~1) or another letter case."""
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return os.path.normcase(a) == os.path.normcase(b)


def _origins(meta: dict) -> list[str]:
    """Every path a source row was read from (identical files share one row)."""
    paths = list(meta.get("original_paths") or [])
    if meta.get("original_path") and meta["original_path"] not in paths:
        paths.insert(0, meta["original_path"])
    return paths


_SPACE_LOCKS: dict[int, threading.RLock] = {}
_SPACE_LOCKS_GUARD = threading.Lock()


def _space_lock(space_id: int) -> threading.RLock:
    with _SPACE_LOCKS_GUARD:
        lk = _SPACE_LOCKS.get(int(space_id))
        if lk is None:
            lk = _SPACE_LOCKS[int(space_id)] = threading.RLock()
        return lk


def ingest_paths(
    space_id: int,
    paths: list[str | Path],
    *,
    force: bool = False,
    progress=None,
    authority: str = "",
    path_label: Callable[[Path], str] | None = None,
    source_meta_for: Callable[[Path], dict] | None = None,
) -> dict:
    """One ingest at a time per space.

    Two uploads of the same file (a double click, two tabs) used to both find the first
    row still "indexing", skip the content-hash dedupe, and index every passage twice.
    Taking turns lets the second see the first one's finished row.

    ``path_label`` and ``source_meta_for`` are optional. Left unset, chunk paths and
    source meta stay exactly as they were. GitHub ingest uses them to cite ``path@sha``.
    """
    with _space_lock(space_id):
        return _ingest_paths(
            space_id,
            paths,
            force=force,
            progress=progress,
            authority=authority,
            path_label=path_label,
            source_meta_for=source_meta_for,
        )


def _ingest_paths(
    space_id: int,
    paths: list[str | Path],
    *,
    force: bool = False,
    progress=None,
    authority: str = "",
    path_label: Callable[[Path], str] | None = None,
    source_meta_for: Callable[[Path], dict] | None = None,
) -> dict:
    """Ingest files/folders into a knowledge space and rebuild the local hybrid index.

    progress(stage, percent, detail) is called through the pipeline so callers
    (e.g. the SSE build endpoint) can drive a real "ready for retrieval" bar.

    ``authority`` records how the material entered rather than what it is called.
    A caller that knows it is writing chat transcripts says so, and the class then
    survives renaming, export and re-import. Left empty, each file is classified
    from its path, which is only a fallback: an export pack names members
    ``0001__chat_126.md``, and the chat regex needs ``chat_`` right after a
    separator, so a round trip would otherwise promote a transcript to citable
    evidence.
    """
    def _p(stage, pct, detail=""):
        if progress:
            try:
                progress(stage, int(pct), str(detail))
            except Exception:
                pass

    space = store.get_space(space_id)
    if not space:
        return {"ok": False, "error": "space not found"}

    if force:
        try:
            backfill_docs_originals(int(space_id))
        except Exception:
            pass

    job = store.create_job(space_id, stage="authorize")
    job_id = int(job["id"])
    store.touch_space(space_id, status="indexing")
    space_profile = str(space.get("profile") or "local")
    rev_profile = revision_profile(space)
    revision = store.create_revision(space_id, profile=rev_profile[:80])
    rev_id = int(revision["id"])
    _p("authorize", 3, "checking sources")

    # Fail early if non-local profile cannot upsert on this install
    try:
        from rag.vector_backends import ProfileNotBuiltError, require_upsert_backend

        require_upsert_backend(int(space_id))
    except ProfileNotBuiltError as e:
        store.update_job(job_id, stage="done", status="error", error=str(e)[:240])
        store.touch_space(space_id, status="error")
        return {"ok": False, "error": str(e), "job_id": job_id}
    except Exception:
        pass

    collected: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        collected.extend(list(iter_files(p)))

    if not collected:
        store.update_job(job_id, stage="done", status="error", error="no readable text files")
        store.touch_space(space_id, status="error")
        return {"ok": False, "error": "no readable text files", "job_id": job_id}

    store.update_job(job_id, stage="extract", detail=f"{len(collected)} files")
    _p("extract", 8, f"{len(collected)} files")
    if force:
        store.clear_chunks(space_id)
        try:
            vectors.clear_space(space_id)
        except Exception:
            pass

    source_ids: list[int] = []
    skipped: list[dict] = []
    chunk_count = 0
    phrases_by_doc: list[list[str]] = []
    child_pairs: list[tuple[int, str]] = []
    demoted_total = 0

    n_files = len(collected)
    try:
        for _fi, path in enumerate(collected, start=1):
            store.update_job(job_id, stage="normalize", detail=str(path))
            _p("chunk", 10 + int(40 * _fi / max(1, n_files)), f"{path.name} ({_fi}/{n_files})")
            # Gate BEFORE extracting: a missing extractor and a genuinely blank file
            # both yield "", and only the gate can tell them apart. Without this the
            # file is dropped here and the space looks like it was never given the
            # document at all.
            gap = extractor_gap(path.suffix)
            if gap:
                skipped.append({"path": path.name, "reason": gap, "lane_unavailable": True})
                continue
            _why = unreadable_reason(path)
            if _why:
                skipped.append({"path": path.name, "reason": _why, "lane_unavailable": False})
                continue
            text, digest = read_text_file(path)
            if not text.strip():
                reason = "no extractable text"
                _suf = path.suffix.lower()
                if _unreadable_container(path):
                    reason = f"could not be read (damaged, or not really a {_suf.lstrip('.')} file)"
                elif _suf not in (".pdf", ".rtf") and _suf not in media_mod_suffixes():
                    reason = "empty (no text in the file)"
                if path.suffix.lower() == ".pdf":
                    reason = (
                        getattr(_pdf_text, "last_error", "")
                        or "no text layer - this PDF looks scanned and needs OCR"
                    )
                skipped.append({"path": path.name, "reason": reason, "lane_unavailable": False})
                continue
            mime = mimetypes.guess_type(str(path))[0] or "text/plain"
            # copy into blob store. The blob is post-extraction TEXT, so store
            # it as .txt — a rebuild or import then re-ingests it as text rather
            # than re-running a binary extractor (e.g. _xlsx_text) on plain text.
            dest_dir = store.BLOB_DIR / str(space_id) / "sources"
            dest_dir.mkdir(parents=True, exist_ok=True)
            docs_path = ""
            try:
                orig_resolved = str(path.resolve())
            except Exception:
                orig_resolved = str(path)
            if path.parent.resolve() == dest_dir.resolve():
                # Already this space's blob (rebuild re-reads it): use in place,
                # never copy it onto itself with a stacked digest prefix.
                dest = path
            else:
                stem = Path(_original_basename(path, space_id)).stem
                dest = dest_dir / f"{digest[:12]}_{stem}.txt"
                if not dest.exists():
                    # newline="\n": Windows would translate to \r\n, so re-reading
                    # the blob on rebuild would hash differently and duplicate the row.
                    dest.write_text(text, encoding="utf-8", newline="\n")
                # Real user file (not extracted .txt blob): keep Docs original for audit.
                docs_path = _retain_docs_original(space_id, path, digest)

            orig_name = _original_basename(path, space_id)
            file_authority = (authority or "").strip() or ""
            if not file_authority:
                from rag import authority as authority_mod

                file_authority = authority_mod.classify(str(path), path.name)
            # Recorded now, while the ORIGINAL suffix is still in hand. On a
            # rebuild the only file left is the .txt blob, and its name cannot
            # say it used to be a sheet.
            table_src = is_table_text(path, text)
            meta_src = {
                "blob": str(dest),
                "authority": file_authority,
                "original_path": orig_resolved,
                "original_name": orig_name,
                "table": table_src,
            }
            if docs_path:
                meta_src["docs_path"] = docs_path
            if source_meta_for is not None:
                extra = source_meta_for(path) or {}
                if isinstance(extra, dict):
                    for key, val in extra.items():
                        # Identity keys stay owned by this function.
                        if key in ("blob", "authority", "original_path", "original_name", "table", "docs_path", "original_paths"):
                            continue
                        meta_src[key] = val
            cite_path = str(path)
            if path_label is not None:
                cite_path = str(path_label(path))
                meta_src["locator"] = cite_path
            # A file re-uploaded with new content is the same file, not a second one:
            # its old source and chunks go, so the answer cannot cite both versions.
            # Identity is the resolved original path (an upload always lands on the
            # same path); two folders holding a README.md stay two files.
            _drop_replaced_sources(space_id, orig_resolved, digest)
            src = store.add_source(
                space_id,
                path=str(path),
                title=path.name,
                content_hash=digest,
                mime=mime,
                bytes_n=len(text.encode("utf-8", errors="replace")),
                meta=meta_src,
                status="indexing",
            )
            # Content-hash hit returns prior row — merge Docs/original meta so audit paths stick.
            prev_meta = src.get("meta") if isinstance(src.get("meta"), dict) else {}
            merged_meta = {**prev_meta, **meta_src}
            # A content-hash hit on a row first read from ANOTHER path: both paths are
            # origins of this row. Overwriting the first one lost it.
            origins = _origins(prev_meta)
            if orig_resolved not in origins:
                origins.append(orig_resolved)
            if len(origins) > 1:
                merged_meta["original_paths"] = origins
            if docs_path:
                merged_meta["docs_path"] = docs_path
            # Table-ness only ever latches ON: the prior ingest saw the .xlsx/.csv,
            # this one may only be seeing its .txt blob.
            if prev_meta.get("table"):
                merged_meta["table"] = True
            if merged_meta != prev_meta:
                store.update_source_status(
                    int(src["id"]),
                    str(src.get("status") or "indexing"),
                    meta=merged_meta,
                )
                src = {**src, "meta": merged_meta}
            source_id = int(src["id"])
            if src.get("status") == "ready" and _source_has_chunks(source_id):
                # Identical content already indexed: inserting its chunks again made
                # every re-upload a duplicate hit and a duplicate citation. After a
                # force clear the chunks are gone, so a rebuild still re-indexes.
                source_ids.append(source_id)
                continue
            source_ids.append(source_id)

            store.update_job(job_id, stage="chunk", detail=path.name)
            is_code = path.suffix.lower() in {
                ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java",
                ".c", ".h", ".cpp", ".hpp", ".sql", ".sh", ".ps1",
            }
            # Provenance first (a rebuild re-ingesting the .txt blob inherits the
            # flag the original ingest recorded), then this file's own content.
            is_table = (not is_code) and (bool(merged_meta.get("table")) or table_src)
            import_map = list(getattr(read_text_file, "last_import_map", []) or [])
            cfg = space.get("config") if isinstance(space.get("config"), dict) else {}
            chunk_cfg = cfg.get("chunk") if isinstance(cfg.get("chunk"), dict) else {}
            child_tok = int(chunk_cfg.get("child_tokens") or cfg.get("child_tokens") or 200)
            parent_tok = int(chunk_cfg.get("parent_tokens") or cfg.get("parent_tokens") or 900)
            child_tok = max(80, min(child_tok, 600))
            parent_tok = max(200, min(parent_tok, 2000))
            parents, children, chunk_metrics = chunking.parent_child_chunk(
                text,
                code=is_code,
                table=is_table,
                salience_terms=import_map[:40] or None,
                child_tokens=child_tok,
                parent_max_tokens=parent_tok,
            )
            demoted_total += int(chunk_metrics.get("demoted_children") or 0)
            title_words = _title_words(orig_name or path.name)
            # One connection and one commit for the whole file. A new connection and a
            # commit per chunk cost about 20 ms each, so a 20,000-row sheet took minutes.
            parent_row_ids: list[int] = []
            with store.session():
                for pdraft in parents:
                    parent_meta = pdraft.meta
                    if path_label is not None:
                        parent_meta = dict(pdraft.meta or {})
                        parent_meta["locator"] = cite_path
                    pid = store.insert_chunk(
                        space_id=space_id,
                        source_id=source_id,
                        revision_id=rev_id,
                        text=pdraft.text,
                        kind="parent",
                        path=cite_path,
                        heading=pdraft.heading,
                        span_start=pdraft.span_start,
                        span_end=pdraft.span_end,
                        token_est=pdraft.token_est,
                        meta=parent_meta,
                        authority=file_authority,
                    )
                    parent_row_ids.append(pid)
                    chunk_count += 1
                for cdraft in children:
                    parent_id = parent_row_ids[cdraft.parent_index] if 0 <= cdraft.parent_index < len(parent_row_ids) else 0
                    child_meta = {"context": cdraft.context} if cdraft.context else None
                    if path_label is not None:
                        child_meta = dict(child_meta or {})
                        child_meta["locator"] = cite_path
                    cid = store.insert_chunk(
                        space_id=space_id,
                        source_id=source_id,
                        revision_id=rev_id,
                        text=cdraft.text,
                        kind="child",
                        parent_id=parent_id,
                        path=cite_path,
                        heading=cdraft.heading,
                        span_start=cdraft.span_start,
                        span_end=cdraft.span_end,
                        token_est=cdraft.token_est,
                        authority=file_authority,
                        meta=child_meta,
                        index_context=cdraft.context if cdraft.context != cdraft.heading else "",
                    )
                    chunk_count += 1
                    child_pairs.append((cid, child_vector_text(title_words, cdraft.context, cdraft.heading, cdraft.text)))

            store.update_job(job_id, stage="enrich", detail=path.name)
            phrases = sira.index_phrases(text)
            # Import map sidecar — retrieval can find "who imports X" without embedding spam
            for mod in import_map[:40]:
                if mod and mod not in phrases:
                    phrases.append(f"import:{mod}")
            phrases_by_doc.append(phrases)
            headings = chunking.extract_headings(text)
            store.insert_file_index(
                space_id=space_id,
                source_id=source_id,
                path=cite_path,
                title=path.name,
                phrases=phrases,
                headings=headings,
            )
            # Merge — never wipe prior docs_path (rebuild-from-blob leaves docs_path "").
            prior = src.get("meta") if isinstance(src.get("meta"), dict) else {}
            ready_meta = {
                **prior,
                "blob": str(dest),
                "phrases": phrases[:12],
                "import_map": import_map[:24],
                "authority": file_authority,
                "original_path": orig_resolved,
                "original_name": orig_name,
            }
            if docs_path:
                ready_meta["docs_path"] = docs_path
            elif prior.get("docs_path"):
                ready_meta["docs_path"] = prior["docs_path"]
            store.update_source_status(source_id, "ready", meta=ready_meta)

        store.update_job(job_id, stage="embed", detail=f"{len(child_pairs)} children")
        _p("embed", 55, f"embedding {len(child_pairs)} vectors")
        embedded = 0
        try:
            def _emb(done, tot):
                _p("embed", 55 + int(35 * done / max(1, tot)), f"{done}/{tot} vectors")
            embedded = vectors.index_children(space_id, child_pairs, progress=_emb)
        except Exception as e:
            from rag.vector_backends import ProfileNotBuiltError

            if isinstance(e, ProfileNotBuiltError):
                store.update_job(job_id, stage="done", status="error", error=str(e)[:240])
                store.touch_space(space_id, status="error")
                return {"ok": False, "error": str(e), "job_id": job_id}
            embedded = 0
        _p("index", 92, "building hybrid index")
        vec_info = {}
        try:
            vec_info = vectors.available()
        except Exception:
            vec_info = {}

        _p("validate", 96, "validating counts")
        store.update_job(job_id, stage="validate", counts={"sources": len(source_ids), "chunks": chunk_count, "embedded": embedded})
        metrics = {
            "sources": len(source_ids),
            "chunks": chunk_count,
            "embedded": embedded,
            "vector_mode": vec_info.get("mode"),
            "embedder": vec_info.get("embedder"),
            "phrase_docs": len(phrases_by_doc),
            "df_terms": len(sira.corpus_df(phrases_by_doc)),
            "demoted_children": demoted_total,
            "profile": space_profile,
            "architecture": str(
                ((space.get("config") if isinstance(space.get("config"), dict) else {}) or {}).get(
                    "architecture"
                )
                or "hybrid"
            ),
            "depth_default": str(space.get("depth_default") or "high"),
        }
        store.publish_revision(rev_id, chunk_count=chunk_count, source_count=len(source_ids), metrics=metrics)
        store.update_job(
            job_id,
            stage="publish",
            status="done",
            detail="ok",
            counts=metrics,
        )
        try:
            store.update_space_settings(int(space_id), config={"corpus_summary": ""})
        except Exception:
            pass
        _p("publish", 100, "ready for retrieval")
        # A run that indexed nothing because a lane is down is a failure that STATES
        # itself, not an empty success the caller renders as "no evidence found".
        down = [s for s in skipped if s.get("lane_unavailable")]
        if not source_ids and down:
            error = "; ".join(sorted({str(s["reason"]) for s in down}))
            store.update_job(job_id, stage="done", status="error", error=error[:240])
            store.touch_space(space_id, status="error")
            return {"ok": False, "error": error, "job_id": job_id, "skipped": skipped}
        return {
            "ok": True,
            "job_id": job_id,
            "revision_id": rev_id,
            "revision_profile": rev_profile,
            "sources": len(source_ids),
            "chunks": chunk_count,
            "metrics": metrics,
            "skipped": skipped,
            "lanes_unavailable": sorted({str(s["reason"]) for s in down}),
        }
    except Exception as e:
        store.update_job(job_id, stage="error", status="error", error=str(e)[:500])
        store.touch_space(space_id, status="error")
        return {"ok": False, "error": str(e)[:500], "job_id": job_id}


# Assistant output pasted back into a user turn. The netie.ai fabrication reached the
# index exactly this way: the model wrote it, the human pasted the reply into a chat,
# and the chat was frozen as `chat_126.md` under a `## user` heading — so filtering by
# role alone would have missed it entirely.
_PASTED_REPORT_RE = re.compile(
    r"^[ \t]*[═=]{3,}.*?$.*?^[ \t]*[═=]{3,}[ \t]*(?:END[ \t]*)?[═=]*[ \t]*$",
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)
_BLANK_RUN_RE = re.compile(r"\n{3,}")


def scrub_assistant_text(text: str) -> str:
    """Strip assistant-authored blocks that were pasted into a human turn."""
    out = _PASTED_REPORT_RE.sub("", text or "")
    return _BLANK_RUN_RE.sub("\n\n", out).strip()


def write_session_transcripts(
    space_id: int, sessions: list[dict], *, keep_assistant: bool = False
) -> list[Path]:
    """Freeze chat sessions as markdown transcript files in the space blob dir.

    sessions: [{id, title, messages: [{role, text}]}] — pure (no db import) so
    tests can exercise it offline; ingest_sessions is the db-backed wrapper.

    By default the assistant's own words are NOT written. A transcript is the one
    source class that can contain the model's previous guesses, and once indexed those
    guesses come back looking like evidence. Keeping only the human side means a chat
    can still say what *you* asked for and decided, without re-importing what the model
    made up. Pass keep_assistant=True to index replies too.
    """
    out_dir = store.BLOB_DIR / str(int(space_id)) / "sources"
    out_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    for s in sessions:
        sid = int(s.get("id") or 0)
        title = str(s.get("title") or f"Chat {sid}").strip()
        lines = [f"# Chat: {title}", ""]
        dropped = 0
        for m in s.get("messages") or []:
            text = str(m.get("text") or "").strip()
            if not text:
                continue
            role = str(m.get("role") or "user")
            if role == "assistant" and not keep_assistant:
                dropped += 1
                continue
            if not keep_assistant:
                cleaned = scrub_assistant_text(text)
                if cleaned != text:
                    dropped += 1
                text = cleaned
                if not text:
                    continue
            lines.append(f"## {role}")
            lines.append(text)
            lines.append("")
        if dropped:
            lines.append(
                f"<!-- {dropped} assistant block(s) omitted: model output is not evidence -->"
            )
        if len([ln for ln in lines if ln.startswith("## ")]) == 0:
            continue
        p = out_dir / f"chat_{sid}.md"
        p.write_text("\n".join(lines), encoding="utf-8")
        files.append(p)
    return files


def ingest_sessions(space_id: int, session_ids: list[int], *, force: bool = False) -> dict:
    """Attach previous AirGPT chat sessions as knowledge sources."""
    space = store.get_space(space_id)
    if not space:
        return {"ok": False, "error": "space not found"}
    try:
        import db as dbm
    except Exception as e:
        return {"ok": False, "error": f"chat db unavailable: {str(e)[:120]}"}

    titles: dict[int, str] = {}
    try:
        for s in dbm.list_sessions(500):
            titles[int(s.get("id") or 0)] = str(s.get("title") or "")
    except Exception:
        pass

    sessions: list[dict] = []
    for sid in session_ids:
        try:
            msgs = dbm.get_messages(session_id=int(sid), limit=500)
        except Exception:
            msgs = []
        norm = []
        for m in msgs:
            # assistant turns are stored with source='ai'; everything else is the user
            role = "assistant" if str(m.get("source") or "") == "ai" else "user"
            norm.append({"role": role, "text": str(m.get("text") or m.get("ai_analysis") or "")})
        sessions.append({"id": int(sid), "title": titles.get(int(sid), ""), "messages": norm})

    files = write_session_transcripts(space_id, sessions)
    if not files:
        return {"ok": False, "error": "selected chats have no text content"}
    # These are transcripts by construction, whatever the files end up being called.
    from rag import authority as authority_mod

    out = ingest_paths(
        space_id, files, force=force, authority=authority_mod.CONVERSATION
    )
    if out.get("ok"):
        out["sessions_attached"] = len(files)
    return out


def ingest_research(space_id: int, research_paths: list[str], *, force: bool = False) -> dict:
    """Research→Add-to-RAG bridge: index library papers/drafts into a space.

    Paths must live under the Research library root (the library stays the
    source of truth — no duplicate upload). PDFs are gated on pdf_supported().
    """
    space = store.get_space(space_id)
    if not space:
        return {"ok": False, "error": "space not found"}
    try:
        import research as research_lib

        root = Path(research_lib.RESEARCH).resolve()
    except Exception as e:
        return {"ok": False, "error": f"research library unavailable: {str(e)[:120]}"}

    indexable: list[Path] = []
    skipped: list[dict] = []
    for raw in research_paths[:50]:
        p = Path(str(raw))
        try:
            p = p.resolve()
            p.relative_to(root)
        except (ValueError, OSError):
            skipped.append({"path": str(raw), "reason": "outside research library"})
            continue
        if not p.is_file():
            skipped.append({"path": str(raw), "reason": "not found"})
            continue
        suffix = p.suffix.lower()
        gap = extractor_gap(suffix)
        if gap:
            skipped.append({"path": str(raw), "reason": gap, "lane_unavailable": True})
            continue
        if suffix != ".pdf" and suffix not in TEXT_SUFFIXES:
            skipped.append({"path": str(raw), "reason": f"unsupported type {suffix or '(none)'}"})
            continue
        indexable.append(p)

    if not indexable:
        return {"ok": False, "error": "no indexable research files", "skipped": skipped}
    out = ingest_paths(space_id, indexable, force=force)
    # Count what was indexed, not what was tried: a scanned PDF passes the checks
    # above and is then dropped by ingest for having no text.
    dropped = len(out.get("skipped") or [])
    # Extend, never assign: ingest_paths reports its own downed lanes and losing
    # those would put the silence back.
    out["skipped"] = skipped + list(out.get("skipped") or [])
    if out.get("ok"):
        out["research_attached"] = len(indexable) - dropped
        if not out["research_attached"]:
            # Nothing was attached: that is not a success with a footnote.
            out["ok"] = False
            out["error"] = "no research file could be indexed: " + "; ".join(
                str(x.get("reason")) for x in out["skipped"][:3]
            )
    return out


class _HtmlText(HTMLParser):
    """Minimal readable-text extraction — stdlib only, no external fetch libs."""

    _SKIP = {"script", "style", "noscript", "template", "svg", "head", "nav", "footer", "aside", "header"}
    _HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}
    _BREAK = {"p", "div", "br", "li", "tr", "dt", "dd", "section", "article", "blockquote", "pre", "main"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False
        self._in_head = False  # inside <hN>: its text must stay on the "#" line

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "title":  # lives inside <head>, which is otherwise skipped
            self._in_title = True
        elif self._skip:
            return  # a heading inside <nav>/<header> must not leave a bare "#"
        elif tag in self._HEAD:
            # Markdown heading, so the chunker and citations carry the section.
            self._in_head = True
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in self._BREAK:
            # A <br> or source newline inside a heading used to end the "#" line and
            # leave the rest of the title as body text.
            self.parts.append(" " if self._in_head else "\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._in_title = False
        elif self._skip:
            return
        elif tag in self._HEAD:
            self._in_head = False
            self.parts.append("\n\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")  # cells used to run together: "Bolt5"
        elif tag in self._BREAK:
            self.parts.append(" " if self._in_head else "\n")

    def handle_data(self, data):
        if self._in_title:  # title lives inside <head>, which is otherwise skipped
            self.title = (self.title + " " + data.strip()).strip()[:200]
            return
        if self._skip:
            return
        self.parts.append(re.sub(r"\s+", " ", data) if self._in_head else data)


def html_to_text(html: str) -> tuple[str, str]:
    """Return (title, text) from an HTML document."""
    p = _HtmlText()
    try:
        p.feed(html or "")
    except Exception:
        pass
    text = "".join(p.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"(?m) ?\| ?$", "", text)  # trailing cell separator
    text = re.sub(r"(?m)^#+ *$", "", text)  # heading tag with no text
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return p.title, text.strip()


def ingest_urls(space_id: int, urls: list[str], *, force: bool = False, max_bytes: int = 2_000_000) -> dict:
    """Fetch web articles/links and index them as sources (link → ingestion)."""
    space = store.get_space(space_id)
    if not space:
        return {"ok": False, "error": "space not found"}

    out_dir = store.BLOB_DIR / str(int(space_id)) / "sources"
    out_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    failed: list[dict] = []
    for raw in urls[:10]:
        u = str(raw).strip()
        if not re.match(r"^https?://", u, re.I):
            failed.append({"url": u, "reason": "only http(s) links"})
            continue
        try:
            # Same address filter the chat link fetch uses: a link, or any redirect it
            # follows, may not point at this machine, the LAN, link-local or metadata
            # addresses. Otherwise a web page could make the host read its own local API
            # and index the answer as a document.
            import ai_engine

            req = urllib.request.Request(u, headers={"User-Agent": "AirGPT-RAG/1.0"})
            # One public-address check, then the socket dials that address.
            with ai_engine._open_public(req, 15) as r:  # noqa: SLF001
                ctype = (r.headers.get("Content-Type") or "").lower()
                charset = "utf-8"
                if "charset=" in ctype:
                    charset = ctype.split("charset=")[-1].split(";")[0].strip() or "utf-8"
                data = r.read(max_bytes)
        except Exception as e:
            if type(e).__name__ == "_PrivateAddress":
                failed.append({
                    "url": u,
                    "reason": "not opened: this link points to a private or internal address (this computer or your network)",
                })
            else:
                failed.append({"url": u, "reason": str(e)[:120]})
            continue
        try:
            body = data.decode(charset, errors="replace")
        except Exception:
            body = data.decode("utf-8", errors="replace")
        title = ""
        if "html" in ctype or body.lstrip()[:1] == "<":
            title, body = html_to_text(body)
        elif not any(t in ctype for t in ("text/", "markdown", "json", "xml")):
            failed.append({"url": u, "reason": f"unsupported content-type {ctype[:40] or 'unknown'}"})
            continue
        body = body.strip()
        if len(body) < 80:
            failed.append({
                "url": u,
                "reason": "no extractable text (JS-rendered shell — needs headless browser or yt-dlp for video)",
            })
            continue
        slug = re.sub(r"[^\w-]+", "-", u.split("//", 1)[-1])[:60].strip("-") or "link"
        f = out_dir / f"url_{slug}.md"
        f.write_text(f"# {title or u}\n\nSource: {u}\n\n{body}\n", encoding="utf-8")
        files.append(f)

    if not files:
        return {"ok": False, "error": "no links ingested", "failed_urls": failed}
    from rag import authority as authority_mod

    out = ingest_paths(space_id, files, force=force, authority=authority_mod.WEB)
    out["failed_urls"] = failed
    if out.get("ok"):
        out["urls_attached"] = len(files)
    return out


# --- GitHub repo and depth-capped site (RAG-SRC-01). Both default off. ---
#
# GitHub: AIRGPT_RAG_SOURCES_GITHUB=1. A repo is ingested at one pinned 40-hex
# commit. Citations and chunk locators are "{posix-path}@{sha}". Ignore globs
# (defaults below, plus any the caller passes) drop vendor trees. Binary
# suffixes and looks_binary drop blobs. A private repo's token is read from
# OpenVault only (openvault_bridge.github_token); it is never taken from the
# environment, from userinfo in the URL, or copied into an error string.
# Re-ingesting the same bytes does not mint new chunk ids (content-hash dedup).
# `root` is an on-disk fixture and performs no network I/O. API downloads are
# capped at 200 files and 1_000_000 bytes each, and a truncated Git tree is
# refused rather than indexed as if it were complete.
#
# Crawl: AIRGPT_RAG_CRAWL=1. Breadth-first from the start URL. `depth` is the
# maximum link distance (the start page is distance 0) and is hard-capped at 2.
# `max_links` counts indexed pages and is hard-capped at 20. robots.txt is
# fetched once and does not count toward that cap. User-agent is AirGPT-RAG/1.0.
# A group whose User-agent matches that token wins; otherwise User-agent: *.
# Disallow is a path prefix. Allow rules are not applied. A missing robots.txt
# (404 or 410) allows every same-site path; any other robots failure is reported
# as unavailable and does not by itself block the crawl. Only http(s) links on
# the same scheme, host and port are requested. Other hosts, mailto, javascript
# and fragment-only duplicates are not requested. Redirects are followed only
# while they stay on that site, at most 3 hops. Loopback, link-local and private
# addresses are refused the same way as ingest_urls, unless the caller passes
# allow_private=True for a local fixture it already trusts. That switch is not
# an environment flag. Fetches are one at a time. A page with under 80 characters
# of extracted text is not indexed and its links are not followed. ingest_urls
# itself is unchanged: the crawl flag does not turn a single-page fetch into a crawl.

_GITHUB_FLAG = "AIRGPT_RAG_SOURCES_GITHUB"
_CRAWL_FLAG = "AIRGPT_RAG_CRAWL"
_CRAWL_UA = "AirGPT-RAG/1.0"
_CRAWL_MAX_DEPTH = 2
_CRAWL_MAX_LINKS = 20
_GITHUB_MAX_FILES = 200
_GITHUB_MAX_BYTES = 1_000_000
_GH_OFF = "GitHub sources are off (set AIRGPT_RAG_SOURCES_GITHUB=1)"
_GH_TOKEN_MISSING = "private repository needs a GitHub token in OpenVault"
_GH_REFUSED = "GitHub refused the request"
_GH_UNREACHABLE = "GitHub could not be reached"
_CRAWL_OFF = "site crawl is off (set AIRGPT_RAG_CRAWL=1)"
_PRIVATE_URL = (
    "not opened: this link points to a private or internal address "
    "(this computer or your network)"
)
_DEFAULT_REPO_IGNORES = (
    ".git/**",
    "node_modules/**",
    "vendor/**",
    "dist/**",
    "build/**",
    "__pycache__/**",
    "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.ico", "*.bmp",
    "*.exe", "*.dll", "*.so", "*.dylib", "*.bin", "*.zip", "*.gz", "*.tgz",
    "*.woff", "*.woff2", "*.mp3", "*.mp4", "*.pyc", "*.class", "*.jar", "*.wasm",
)
_REPO_BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".zip", ".gz", ".tgz", ".bz2",
    ".woff", ".woff2", ".mp3", ".mp4", ".pyc", ".class", ".jar", ".wasm",
}
_REDIRECTS = {301, 302, 303, 307, 308}
_REPO_URL_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$"
)
_REPO_SLUG_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def github_sources_enabled() -> bool:
    """True only when AIRGPT_RAG_SOURCES_GITHUB is exactly '1'."""
    return (os.environ.get(_GITHUB_FLAG) or "").strip() == "1"


def crawl_enabled() -> bool:
    """True only when AIRGPT_RAG_CRAWL is exactly '1'."""
    return (os.environ.get(_CRAWL_FLAG) or "").strip() == "1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow redirects. Callers decide, so a token cannot ride to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _OffSite(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.url = url


class _FetchFailed(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(str(status))
        self.status = int(status)


def _redact(text: str, secret: str) -> str:
    msg = str(text or "")
    if secret:
        msg = msg.replace(secret, "[redacted]")
        encoded = urllib.parse.quote(secret, safe="")
        if encoded and encoded != secret:
            msg = msg.replace(encoded, "[redacted]")
    msg = msg.strip()
    return msg[:240]


def _path_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _safe_rel(rel: str) -> str:
    """Repo-relative posix path, or '' when the path would escape the tree."""
    text = (rel or "").replace("\\", "/").strip()
    if not text or text.startswith("/"):
        return ""
    parts = [p for p in text.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return ""
    return "/".join(parts)


def _path_ignored(rel: str, patterns: list[str]) -> bool:
    rel = _safe_rel(rel)
    if not rel:
        return True
    # Case-fold so Node_Modules and LOGO.PNG match on Linux and Windows alike.
    rel_cf = rel.casefold()
    name = rel_cf.rsplit("/", 1)[-1]
    parts = rel_cf.split("/")
    for raw in patterns:
        pat = (raw or "").replace("\\", "/").strip().lstrip("./")
        if not pat:
            continue
        pat_cf = pat.casefold()
        if pat_cf.endswith("/**"):
            base = pat_cf[:-3].rstrip("/")
            if base and (rel_cf == base or rel_cf.startswith(base + "/")):
                return True
            continue
        if "/" not in pat_cf and "*" not in pat_cf and "?" not in pat_cf and pat_cf in parts:
            return True
        if fnmatch.fnmatch(name, pat_cf) or fnmatch.fnmatch(rel_cf, pat_cf):
            return True
    return False


def _parse_github_repo(spec: str) -> tuple[str, str] | None:
    """owner, name. Userinfo in a URL is stripped and never used as a token."""
    cleaned = (spec or "").strip()
    cleaned = re.sub(r"^(https?://)[^/@\s]+@", r"\1", cleaned, count=1)
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.rstrip("/")
    match = _REPO_URL_RE.match(cleaned) or _REPO_SLUG_RE.match(cleaned)
    if not match:
        return None
    return match.group(1), match.group(2)


def _openvault_github_token() -> str:
    """Token from OpenVault only. Empty when none is stored. Never logged."""
    try:
        import openvault_bridge

        tok = openvault_bridge.github_token()
    except Exception:
        return ""
    if not isinstance(tok, str):
        return ""
    tok = tok.strip()
    if not tok or any(ch in tok for ch in "\r\n\x00 "):
        return ""
    return tok


def _urlopen(req: urllib.request.Request, timeout: int):
    opener = getattr(_urlopen, "_opener", None)
    if opener is None:
        opener = urllib.request.build_opener(_NoRedirect)
        _urlopen._opener = opener  # type: ignore[attr-defined]
    return opener.open(req, timeout=timeout)


def _github_open(url: str, token: str, accept: str) -> tuple[int, bytes]:
    """GET one GitHub URL. The token is a header, never part of the URL."""
    if token and token in (url or ""):
        raise RuntimeError("refusing to put a token in a URL")
    headers = {"User-Agent": _CRAWL_UA, "Accept": accept}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _urlopen(req, 20) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            data = resp.read(_GITHUB_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            exc.read(256)
        except Exception:
            pass
        return int(exc.code), b""
    if len(data) > _GITHUB_MAX_BYTES:
        return 413, b""
    return status, data


def _github_json(url: str, token: str) -> tuple[int, dict | None]:
    status, data = _github_open(url, token, "application/vnd.github+json")
    if status != 200 or not data:
        return status, None
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception:
        return status, None
    return status, parsed if isinstance(parsed, dict) else None


def _github_status_error(status: int, token: str) -> str:
    if status in (401, 403, 404) and not token:
        return _GH_TOKEN_MISSING
    if status in (401, 403, 404):
        return _GH_REFUSED
    return _GH_UNREACHABLE


def _repo_suffixes() -> set[str]:
    suffixes = set(TEXT_SUFFIXES)
    if pdf_supported():
        suffixes.add(".pdf")
    return suffixes


def _repo_keep(
    root: Path, extra_ignore: list[str] | None
) -> tuple[list[tuple[Path, str]], list[dict]]:
    patterns = list(_DEFAULT_REPO_IGNORES)
    for item in extra_ignore or []:
        text = str(item or "").strip()
        if text:
            patterns.append(text)
    suffixes = _repo_suffixes()
    root = root.resolve()
    kept: list[tuple[Path, str]] = []
    skipped: list[dict] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            rel = _safe_rel(path.resolve().relative_to(root).as_posix())
        except (ValueError, OSError):
            skipped.append({"path": path.name, "reason": "outside repository"})
            continue
        if not rel or _path_ignored(rel, patterns):
            skipped.append({"path": rel or path.name, "reason": "ignored"})
            continue
        suffix = path.suffix.lower()
        if suffix in _REPO_BINARY_SUFFIXES:
            skipped.append({"path": rel, "reason": "binary"})
            continue
        if suffix not in suffixes:
            skipped.append({"path": rel, "reason": "unsupported"})
            continue
        if looks_binary(path):
            skipped.append({"path": rel, "reason": "binary"})
            continue
        kept.append((path, rel))
    kept.sort(key=lambda item: item[1])
    if len(kept) > _GITHUB_MAX_FILES:
        for _path, rel in kept[_GITHUB_MAX_FILES:]:
            skipped.append({"path": rel, "reason": "over file cap"})
        kept = kept[:_GITHUB_MAX_FILES]
    return kept, skipped


def _ingest_repo_root(
    space_id: int,
    root: Path,
    repo: str,
    sha: str,
    ignore: list[str] | None,
    force: bool,
    prior_skipped: list[dict] | None = None,
) -> dict:
    kept, skipped = _repo_keep(root, ignore)
    skipped = list(prior_skipped or []) + skipped
    if not kept:
        return {
            "ok": False,
            "error": "no files to ingest",
            "repo": repo,
            "sha": sha,
            "files": [],
            "locators": [],
            "skipped": skipped,
        }
    rel_by_key = {_path_key(path): rel for path, rel in kept}

    def path_label(path: Path) -> str:
        rel = rel_by_key.get(_path_key(path)) or _safe_rel(path.name) or path.name
        return f"{rel}@{sha}"

    def source_meta_for(path: Path) -> dict:
        rel = rel_by_key.get(_path_key(path)) or ""
        return {
            "github_repo": repo,
            "github_sha": sha,
            "github_path": rel,
            "locator": f"{rel}@{sha}",
        }

    from rag import authority as authority_mod

    out = ingest_paths(
        space_id,
        [path for path, _rel in kept],
        force=force,
        authority=authority_mod.DOCUMENT,
        path_label=path_label,
        source_meta_for=source_meta_for,
    )
    out["repo"] = repo
    out["sha"] = sha
    out["files"] = [rel for _path, rel in kept]
    out["locators"] = [f"{rel}@{sha}" for _path, rel in kept]
    out["skipped"] = list(out.get("skipped") or []) + skipped
    return out


def _resolve_github_sha(owner: str, name: str, ref: str, token: str) -> tuple[str, int]:
    safe_ref = urllib.parse.quote((ref or "HEAD").strip() or "HEAD", safe="")
    url = f"https://api.github.com/repos/{owner}/{name}/commits/{safe_ref}"
    status, payload = _github_json(url, token)
    sha = str((payload or {}).get("sha") or "").strip().lower()
    if status == 200 and _SHA_RE.fullmatch(sha):
        return sha, status
    return "", status


def _ingest_github_api(
    space_id: int,
    owner: str,
    name: str,
    sha: str,
    ignore: list[str] | None,
    force: bool,
    token: str,
) -> dict:
    repo = f"{owner}/{name}"
    status, payload = _github_json(
        f"https://api.github.com/repos/{owner}/{name}/git/trees/{sha}?recursive=1",
        token,
    )
    if status != 200 or not isinstance(payload, dict):
        return {"ok": False, "error": _github_status_error(status, token), "repo": repo, "sha": sha}
    if payload.get("truncated"):
        return {
            "ok": False,
            "error": "repository tree is too large to ingest in one pass",
            "repo": repo,
            "sha": sha,
        }
    patterns = list(_DEFAULT_REPO_IGNORES)
    for item in ignore or []:
        text = str(item or "").strip()
        if text:
            patterns.append(text)
    suffixes = _repo_suffixes()
    download: list[str] = []
    skipped: list[dict] = []
    for entry in payload.get("tree") or []:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        rel = _safe_rel(str(entry.get("path") or ""))
        if not rel:
            skipped.append({"path": str(entry.get("path") or ""), "reason": "outside repository"})
            continue
        try:
            size = int(entry.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size > _GITHUB_MAX_BYTES:
            skipped.append({"path": rel, "reason": "too large"})
            continue
        if _path_ignored(rel, patterns):
            skipped.append({"path": rel, "reason": "ignored"})
            continue
        suffix = Path(rel).suffix.lower()
        if suffix in _REPO_BINARY_SUFFIXES:
            skipped.append({"path": rel, "reason": "binary"})
            continue
        if suffix not in suffixes:
            skipped.append({"path": rel, "reason": "unsupported"})
            continue
        download.append(rel)
    download = download[:_GITHUB_MAX_FILES]
    tmp = Path(tempfile.mkdtemp(prefix="airgpt-gh-"))
    try:
        for rel in download:
            quoted = urllib.parse.quote(rel, safe="/")
            file_url = (
                f"https://api.github.com/repos/{owner}/{name}/contents/{quoted}?ref={sha}"
            )
            file_status, data = _github_open(file_url, token, "application/vnd.github.raw")
            if file_status != 200 or not data:
                skipped.append({"path": rel, "reason": _github_status_error(file_status, token)})
                continue
            dest = tmp / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Refuse a joined path that left the temp tree.
            try:
                dest.resolve().relative_to(tmp.resolve())
            except ValueError:
                skipped.append({"path": rel, "reason": "outside repository"})
                continue
            dest.write_bytes(data)
        if not any(tmp.rglob("*")):
            return {
                "ok": False,
                "error": "no files to ingest",
                "repo": repo,
                "sha": sha,
                "files": [],
                "locators": [],
                "skipped": skipped,
            }
        return _ingest_repo_root(space_id, tmp, repo, sha, ignore, force, skipped)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ingest_github(
    space_id: int,
    repo: str,
    *,
    ref: str = "",
    sha: str = "",
    ignore: list[str] | None = None,
    root: str | Path | None = None,
    force: bool = False,
    private: bool = False,
) -> dict:
    """Ingest a GitHub repository at one pinned commit.

    See the block above this function for flags, ignore rules, citation shape
    and where the token comes from. `ingest_urls` is not used and is unchanged.
    """
    if not github_sources_enabled():
        return {"ok": False, "error": _GH_OFF, "disabled": True}
    parsed = _parse_github_repo(repo)
    if not parsed:
        return {"ok": False, "error": "repository must be owner/name or a github.com URL"}
    owner, name = parsed
    full = f"{owner}/{name}"
    pinned = (sha or "").strip().lower()
    token = ""
    try:
        if root is not None:
            if not _SHA_RE.fullmatch(pinned):
                return {
                    "ok": False,
                    "error": "a pinned 40-character commit SHA is required",
                    "repo": full,
                }
            root_path = Path(root)
            if not root_path.is_dir():
                return {"ok": False, "error": "repository root is not a directory", "repo": full, "sha": pinned}
            return _ingest_repo_root(int(space_id), root_path, full, pinned, ignore, force)
        token = _openvault_github_token()
        if private and not token:
            return {"ok": False, "error": _GH_TOKEN_MISSING, "repo": full}
        if pinned and not _SHA_RE.fullmatch(pinned):
            return {"ok": False, "error": "sha must be a 40-character commit id", "repo": full}
        if not pinned:
            pinned, status = _resolve_github_sha(owner, name, ref, token)
            if not pinned:
                return {"ok": False, "error": _github_status_error(status, token), "repo": full}
        return _ingest_github_api(int(space_id), owner, name, pinned, ignore, force, token)
    except Exception as exc:
        return {"ok": False, "error": _redact(str(exc), token) or _GH_UNREACHABLE, "repo": full}


def _norm_crawl_url(url: str) -> str:
    parts = urllib.parse.urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    port = parts.port
    netloc = host
    if port and not (
        (parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, path, parts.query, ""))


def _same_site(url: str, origin: str) -> bool:
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(origin)
    return (
        a.scheme == b.scheme
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and a.port == b.port
    )


def _robots_disallow_prefixes(text: str) -> list[str]:
    """Disallow prefixes for AirGPT-RAG, else for '*'. Allow rules are ignored."""
    groups: list[tuple[list[str], list[str]]] = []
    agents: list[str] = []
    rules: list[str] = []

    def flush() -> None:
        nonlocal agents, rules
        if agents or rules:
            groups.append((agents, rules))
        agents, rules = [], []

    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            flush()
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            if rules:
                flush()
            agents.append(val.lower())
        elif key == "disallow":
            rules.append(val)
    flush()
    specific: list[str] = []
    wildcard: list[str] = []
    for group_agents, group_rules in groups:
        if "*" in group_agents:
            wildcard.extend(group_rules)
        if any(agent != "*" and _CRAWL_UA.lower().startswith(agent) for agent in group_agents):
            specific.extend(group_rules)
    chosen = specific if specific else wildcard
    return [rule for rule in chosen if rule]


def _robots_blocks(path: str, prefixes: list[str]) -> bool:
    path = path or "/"
    if not path.startswith("/"):
        path = "/" + path
    for prefix in prefixes:
        rule = prefix if prefix.startswith("/") else "/" + prefix
        if path.startswith(rule):
            return True
    return False


class _HtmlLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        for key, val in attrs:
            if key.lower() == "href" and val and val.strip():
                self.hrefs.append(val.strip())


def _page_links(html: str, base: str) -> list[str]:
    parser = _HtmlLinks()
    try:
        parser.feed(html or "")
    except Exception:
        return []
    out: list[str] = []
    for href in parser.hrefs:
        low = href.lower()
        if low.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
            continue
        absolute = urllib.parse.urljoin(base, href)
        normed = _norm_crawl_url(absolute)
        if normed and urllib.parse.urlsplit(normed).scheme in ("http", "https"):
            out.append(normed)
    return out


def _crawl_fetch(url: str, *, allow_private: bool, origin: str) -> tuple[str, str, bytes]:
    """GET one URL. Off-site and (unless allow_private) non-public addresses are not opened."""
    import ai_engine

    current = url
    opener = urllib.request.build_opener(_NoRedirect)
    for _hop in range(4):
        current = _norm_crawl_url(current)
        if not current or not _same_site(current, origin):
            raise _OffSite(current or url)
        req = urllib.request.Request(current, headers={"User-Agent": _CRAWL_UA}, method="GET")
        resp = None
        try:
            try:
                if allow_private:
                    resp = opener.open(req, timeout=15)
                else:
                    # Dial the address just checked. Do not follow the redirect here.
                    resp = ai_engine._open_public(req, 15, redirects=False)  # noqa: SLF001
            except urllib.error.HTTPError as exc:
                resp = exc
                if exc.code in _REDIRECTS:
                    loc = ""
                    if exc.headers is not None:
                        loc = exc.headers.get("Location") or ""
                    if not loc:
                        raise _FetchFailed(exc.code)
                    current = urllib.parse.urljoin(current, loc)
                    continue
                raise _FetchFailed(int(exc.code))
            status = int(getattr(resp, "status", 200) or 200)
            headers = getattr(resp, "headers", None)
            if status in _REDIRECTS:
                loc = headers.get("Location") if headers is not None else ""
                if not loc:
                    raise _FetchFailed(status)
                current = urllib.parse.urljoin(current, loc)
                continue
            if status != 200:
                raise _FetchFailed(status)
            ctype = (headers.get("Content-Type") if headers is not None else "") or ""
            return current, ctype.lower(), resp.read(2_000_000)
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
    raise _FetchFailed(310)


def _decode_page(data: bytes, ctype: str) -> str:
    charset = "utf-8"
    if "charset=" in ctype:
        charset = ctype.split("charset=")[-1].split(";")[0].strip() or "utf-8"
    try:
        return data.decode(charset, errors="replace")
    except Exception:
        return data.decode("utf-8", errors="replace")


def ingest_crawl(
    space_id: int,
    start_url: str,
    *,
    depth: int = 2,
    max_links: int = 20,
    allow_private: bool = False,
    force: bool = False,
) -> dict:
    """Crawl one site breadth-first and index the pages.

    Limits and robots rules are the block comment above `github_sources_enabled`.
    `depth` and `max_links` above the caps are clamped, not honoured. Off-site
    links are listed under `offsite` and are not requested.
    """
    if not crawl_enabled():
        return {"ok": False, "error": _CRAWL_OFF, "disabled": True}
    try:
        depth_n = max(0, min(int(depth), _CRAWL_MAX_DEPTH))
        link_cap = max(1, min(int(max_links), _CRAWL_MAX_LINKS))
    except (TypeError, ValueError):
        return {"ok": False, "error": "depth and max_links must be integers"}
    start = _norm_crawl_url(str(start_url or ""))
    parts = urllib.parse.urlsplit(start)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return {"ok": False, "error": "only http(s) links"}

    robots_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
    robots_state = "absent"
    prefixes: list[str] = []
    try:
        _final, _ctype, body = _crawl_fetch(robots_url, allow_private=allow_private, origin=start)
        robots_text = body.decode("utf-8", "replace")
        prefixes = _robots_disallow_prefixes(robots_text)
        robots_state = "applied" if robots_text.strip() else "absent"
    except _FetchFailed as exc:
        robots_state = "absent" if exc.status in (404, 410) else "unavailable"
    except _OffSite:
        robots_state = "unavailable"
    except Exception as exc:
        if type(exc).__name__ == "_PrivateAddress":
            return {"ok": False, "error": _PRIVATE_URL, "urls": [], "robots": "unavailable"}
        robots_state = "unavailable"

    queue: list[tuple[str, int]] = [(start, 0)]
    seen: set[str] = set()
    pages: list[tuple[str, str, str]] = []
    offsite: list[str] = []
    blocked: list[str] = []
    failed: list[dict] = []
    indexed: set[str] = set()

    while queue and len(pages) < link_cap:
        url, dist = queue.pop(0)
        url = _norm_crawl_url(url)
        if not url or url in seen:
            continue
        seen.add(url)
        if not _same_site(url, start):
            offsite.append(url)
            continue
        path = urllib.parse.urlsplit(url).path or "/"
        if _robots_blocks(path, prefixes):
            blocked.append(url)
            continue
        try:
            final, ctype, data = _crawl_fetch(url, allow_private=allow_private, origin=start)
        except _OffSite as exc:
            offsite.append(exc.url or url)
            continue
        except _FetchFailed as exc:
            failed.append({"url": url, "reason": f"HTTP {exc.status}"})
            continue
        except Exception as exc:
            if type(exc).__name__ == "_PrivateAddress":
                return {
                    "ok": False,
                    "error": _PRIVATE_URL,
                    "urls": [],
                    "offsite": offsite,
                    "robots_blocked": blocked,
                    "robots": robots_state,
                }
            failed.append({"url": url, "reason": _redact(str(exc), "")[:120] or "fetch failed"})
            continue
        final = _norm_crawl_url(final)
        if not _same_site(final, start):
            offsite.append(final)
            continue
        if final in indexed:
            continue
        body = _decode_page(data, ctype)
        links: list[str] = []
        title = ""
        if "html" in ctype or body.lstrip()[:1] == "<":
            title, text = html_to_text(body)
            links = _page_links(body, final)
        elif any(kind in ctype for kind in ("text/", "markdown", "json", "xml")) or not ctype:
            text = body
        else:
            failed.append({"url": final, "reason": f"unsupported content-type {ctype[:40] or 'unknown'}"})
            continue
        text = (text or "").strip()
        if len(text) < 80:
            failed.append({"url": final, "reason": "no extractable text"})
            continue
        indexed.add(final)
        pages.append((final, title, text))
        if dist < depth_n:
            for link in links:
                if link not in seen:
                    queue.append((link, dist + 1))

    base = {
        "urls": [url for url, _title, _text in pages],
        "offsite": offsite,
        "robots_blocked": blocked,
        "failed": failed,
        "robots": robots_state,
        "depth": depth_n,
        "max_links": link_cap,
    }
    if not pages:
        return {"ok": False, "error": "no pages ingested", **base}

    out_dir = store.BLOB_DIR / str(int(space_id)) / "sources"
    out_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    label_by_key: dict[str, str] = {}
    for url, title, text in pages:
        slug = re.sub(r"[^\w-]+", "-", url.split("//", 1)[-1])[:50].strip("-") or "page"
        dest = out_dir / f"crawl_{slug}.md"
        n = 2
        while dest.exists():
            dest = out_dir / f"crawl_{slug}_{n}.md"
            n += 1
        dest.write_text(
            f"# {title or url}\n\nSource: {url}\n\n{text}\n",
            encoding="utf-8",
            newline="\n",
        )
        label_by_key[_path_key(dest)] = url
        files.append(dest)

    def path_label(path: Path) -> str:
        return label_by_key.get(_path_key(path)) or str(path)

    def source_meta_for(path: Path) -> dict:
        url = label_by_key.get(_path_key(path)) or ""
        return {"crawl_url": url, "locator": url}

    from rag import authority as authority_mod

    out = ingest_paths(
        int(space_id),
        files,
        force=force,
        authority=authority_mod.WEB,
        path_label=path_label,
        source_meta_for=source_meta_for,
    )
    out.update(base)
    if out.get("ok"):
        out["pages_attached"] = len(pages)
    return out
