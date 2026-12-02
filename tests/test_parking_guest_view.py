"""A post share can still type. Only a view share loses the composer."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_view_share_hides_the_composer_and_a_post_share_keeps_it():
    js = (ROOT / "ui" / "guest_view.js").read_text(encoding="utf-8")
    css = (ROOT / "ui" / "guest_view.css").read_text(encoding="utf-8")
    assert "acl === 'view'" in js
    assert "share-view" in js
    assert "html.share-view .composer" in css
    assert "html.share-guest .composer" not in css
    assert "html.share-guest .msg-fork" in css
