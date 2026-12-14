"""PDF copies of athenaFlow note text for CLIENT REVIEW SAMPLES only (user 12/08: 10 confidential samples per type as PDFs).
The migration itself moves documents as they are - this is not a migration step and nothing it writes goes to athena.

    py -m oregon_sync.tools.render_note_samples --in <folder of <SDID>_note.rtf|txt files> --out <folder>

Each note file (as stored by extract_note_text: RTF when it starts with '{\\rtf', else plain text) becomes <same name>.pdf:
a header block (document type, date, athenaFlow document id when given in --index, and the line "Sample for review -
converted from athenaFlow note text") then the text. RTF -> text by striprtf (formatting is not kept). Output is PHI: keep
it in the secure work folder / secure share. Nothing patient-level is printed - counts only."""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from striprtf.striprtf import rtf_to_text

BANNER = "Sample for review - converted from athenaFlow note text (formatting not kept). Not a migration file."
SUFFIXES = (".rtf", ".txt")


RTF_START = "{\\rtf"


def _rtf_end(raw: str, start: int) -> int:
    """Index just past the brace that closes the RTF group opened at start (end of text when it never closes)."""
    depth, i = 0, start
    while i < len(raw):
        ch = raw[i]
        if ch == "\\":
            i += 2                      # escaped character (\{ \} \\) or the first letter of a control word
            continue
        depth += (ch == "{") - (ch == "}")
        i += 1
        if depth == 0:
            return i
    return len(raw)


def note_text(raw: str) -> str:
    """The readable text of a stored note: every RTF group converted by striprtf (a note may start with a plain header
    line before its RTF body - 12/08), the plain text around them kept as it is."""
    out, pos = [], 0
    while (start := raw.find(RTF_START, pos)) >= 0:
        end = _rtf_end(raw, start)
        out += [raw[pos:start], rtf_to_text(raw[start:end], errors="ignore")]
        pos = end
    return "".join(out) + raw[pos:]


def render(src: Path, dst: Path, header: dict[str, str]) -> int:
    """One note file -> one PDF; returns the number of text lines written."""
    text = note_text(src.read_text(encoding="utf-8", errors="replace"))
    styles = getSampleStyleSheet()
    story = [Paragraph(escape(BANNER), styles["Italic"])]
    story += [Paragraph(f"<b>{escape(k)}:</b> {escape(v)}", styles["Normal"]) for k, v in header.items() if v]
    story.append(Spacer(1, 12))
    lines = text.splitlines()
    story += [Paragraph(escape(line) or "&nbsp;", styles["Code"]) for line in lines]
    SimpleDocTemplate(str(dst), pagesize=letter, title="Note sample for review").build(story)
    return len(lines)


def _index(path: Path | None) -> dict[str, dict[str, str]]:
    """file name -> header values, from an optional CSV with a 'file' column (other columns become header lines)."""
    if path is None:
        return {}
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return {r["file"]: {k: v for k, v in r.items() if k != "file"} for r in csv.DictReader(fh)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="src", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--index", type=Path, default=None, help="optional CSV: file + header columns")
    a = ap.parse_args(argv)
    headers = _index(a.index)
    a.out.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in a.src.iterdir() if p.suffix.lower() in SUFFIXES)
    for f in files:
        render(f, a.out / f"{f.stem}.pdf", headers.get(f.name, {}))
    print(f"rendered {len(files)} note sample(s) -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
