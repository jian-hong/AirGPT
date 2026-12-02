"""The OpenIDE phone report button must still disappear when a sheet is open.

display:grid!important on the show rule beat the later display:none, so the
button stayed on top of Settings, the drawer, and any open dialog.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PHONE = ROOT / "ui" / "phone.css"


def test_openide_report_hides_under_an_open_sheet():
    css = PHONE.read_text(encoding="utf-8")
    show_at = css.find("body.openide-mode #bugReportBtn{")
    hide_at = css.find("body:has(.side.open) #bugReportBtn")
    assert show_at >= 0 and hide_at > show_at
    show = css[show_at:css.find("}", show_at)]
    assert "display:grid!important" not in show.replace(" ", "")
    assert "display:grid" in show.replace(" ", "")
