"""Record or check the browser libraries served from ui/vendor.

    python scripts/vendor_ui.py --check   every file matches ui/vendor/VENDOR.json
    python scripts/vendor_ui.py --write   record the sha256 of what is on disk now

To update a library: `npm pack <name>@<version>`, copy the listed files over the old
ones unchanged, edit the version below, run --write, then run the browser tests.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[1] / "ui" / "vendor"
MANIFEST = VENDOR / "VENDOR.json"

LIBS = [
    ("marked", "12.0.2", "MIT", "marked/", "marked/LICENSE.md"),
    ("dompurify", "3.4.18", "Apache-2.0 (dual licensed, MPL-2.0 or Apache-2.0)", "dompurify/", "dompurify/LICENSE"),
    ("katex", "0.16.47", "MIT", "katex/", "katex/LICENSE"),
    ("mermaid", "11.17.2", "MIT", "mermaid/", "mermaid/LICENSE"),
    ("html2canvas", "1.4.1", "MIT", "html2canvas/", "html2canvas/LICENSE"),
    ("monaco-editor", "0.52.2", "MIT", "monaco/", "monaco/LICENSE"),
    ("@fontsource-variable/dm-sans", "5.3.1", "OFL-1.1", "fonts/dm-sans", "fonts/OFL-dm-sans.txt"),
    ("@fontsource/ibm-plex-mono", "5.3.2", "OFL-1.1", "fonts/ibm-plex-mono", "fonts/OFL-ibm-plex-mono.txt"),
    ("@fontsource-variable/inter", "5.3.2", "OFL-1.1", "fonts/inter", "fonts/OFL-inter.txt"),
]
OURS = {"VENDOR.json", "fonts/fonts.css"}  # written here, not taken from a package


def on_disk() -> dict[str, str]:
    return {
        p.relative_to(VENDOR).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(VENDOR.rglob("*")) if p.is_file()
    }


def build() -> list[dict]:
    files = {k: v for k, v in on_disk().items() if k not in OURS}
    out = []
    for name, version, licence, prefix, notice in LIBS:
        mine = {k: v for k, v in files.items() if k.startswith(prefix) or k == notice}
        out.append({"package": name, "version": version, "licence": licence,
                    "source": f"https://registry.npmjs.org/{name}", "notice": notice, "files": mine})
    return out


def problems() -> list[str]:
    listed: dict[str, str] = {}
    for lib in json.loads(MANIFEST.read_text(encoding="utf-8")):
        listed.update(lib["files"])
    disk = {k: v for k, v in on_disk().items() if k not in OURS}
    return (
        [f"missing: {k}" for k in listed if k not in disk]
        + [f"not listed: {k}" for k in disk if k not in listed]
        + [f"changed: {k}" for k in listed if k in disk and disk[k] != listed[k]]
    )


if __name__ == "__main__":
    if "--write" in sys.argv:
        MANIFEST.write_text(json.dumps(build(), indent=1) + "\n", encoding="utf-8", newline="\n")
    bad = problems()
    print("\n".join(bad) or "ui/vendor matches VENDOR.json")
    sys.exit(1 if bad else 0)
