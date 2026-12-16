"""Stage 3 encounter PDF on our side: one PDF per visit note in the layout of the athenaFlow print (must match it exactly,
user 12/16), from the note files already in S3. The agent makes the same PDFs itself (extract_note_text with pdf=true); this
tool is for review sets and for checking a layout change. Same rules (agent/note_page), same builder (agent/note_pdf).

    py -m oregon_sync.tools.encounter_pdf --notes <notes> --locations <locations.csv> --out <folder>
          [--attached <extract_documents parts> ...] [--only <csv with document_id>]

locations.csv: location_id, address, phone (src_location_id -> the two address lines of the header).
A note that only points to an attached file is not rendered (user 12/15): the file Stage 2 already put in S3 IS the encounter
PDF, as it is - no conversion, no second copy; the report gives its S3 key (ATTACHED_FILE). When Stage 2 has not delivered it,
the note is FAILED / ATTACHED_FILE_NOT_IN_S3. An empty note gets a PDF with an empty body. pdf_report.csv has one line per
note, with the print details that were missing.
Output is PHI: secure work folder only. Prints counts only. Run encounter_build first - it fetches the note files."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Protocol

from oregon_sync.agent.note_page import Location, Page, page_of
from oregon_sync.agent.note_pdf import PdfRenderer
from oregon_sync.tools import clinical_extract_tool as ext
from oregon_sync.tools.documents_tool import read_locations
from oregon_sync.tools.encounter_build import NoteFailed, note_rows, part_raw, read_gz, user_names

REPORT_FILE = "pdf_report.csv"
REPORT_COLUMNS = ("pm_id", "document_id", "document_type", "date", "status", "reason", "missing", "file", "s3_keys")


class Renderer(Protocol):
    def render(self, page: Page, out: Path) -> int: ...


def attached_files(folders: Iterable[Path]) -> dict[str, list[str]]:
    """Document id -> the S3 keys of its attached files, from the metadata parts of extract_documents."""
    found: dict[str, dict[str, None]] = defaultdict(dict)
    for folder in folders:
        for path in sorted(folder.glob("**/documents.csv.gz")):
            for row in read_gz(path):
                if row["status"] == "uploaded" and "src_note_format" not in row:      # not the note text parts
                    found[row["src_document_id"]][row["s3_key"]] = None
    return {doc: sorted(keys) for doc, keys in found.items()}


def build(notes: Path, locations: Mapping[str, Location], out: Path, renderer: Renderer,
          only: set[str] | None = None, attached: Mapping[str, list[str]] | None = None) -> dict[str, int]:
    """A PDF per note + the report; returns counts. A faulty note is reported and skipped, never the batch."""
    all_notes = note_rows(notes)
    names = user_names(all_notes)
    chosen = {d: r for d, r in all_notes.items() if only is None or d in only}
    out.mkdir(parents=True, exist_ok=True)
    counts: Counter[str] = Counter(notes=len(chosen), pdf=0, attached_file=0, failed=0)
    with (out / REPORT_FILE).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, REPORT_COLUMNS, restval="", lineterminator="\n")
        writer.writeheader()
        for doc_id, rows in chosen.items():
            head, pm_id = rows[0], rows[0]["Client Record Number 1"].strip()
            when = head["Document Date/Time"]
            name = f"{pm_id}_{when[6:10]}{when[:2]}{when[3:5]}_{doc_id}.pdf"
            line = {"pm_id": pm_id, "document_id": doc_id, "document_type": head["src_doc_type"], "date": when}
            try:
                if head["src_part_document_id"] != doc_id:
                    raise NoteFailed("NOTE_PART_MISSING")
                page = page_of(head, [part_raw(notes, r) for r in rows], names, locations)
                if page is None:
                    keys = (attached or {}).get(doc_id)
                    if not keys:
                        raise NoteFailed("ATTACHED_FILE_NOT_IN_S3")
                    line |= {"status": "ATTACHED_FILE", "s3_keys": " | ".join(keys)}
                else:
                    missing = [*page.missing, *(["characters"] if renderer.render(page, out / name) else [])]
                    line |= {"status": "PDF", "missing": " ".join(missing), "file": name}
                    counts.update(f"without {m}" for m in missing)
            except NoteFailed as exc:
                line |= {"status": "FAILED", "reason": str(exc)}
            except Exception as exc:  # noqa: BLE001 - one bad note must not stop the batch
                line |= {"status": "FAILED", "reason": f"RENDER_ERROR:{type(exc).__name__}"}
            counts[line["status"].lower()] += 1
            writer.writerow(line)
    return dict(counts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--notes", "--locations", "--out"):
        ap.add_argument(name, type=Path, required=True)
    ap.add_argument("--only", type=Path, default=None, help="CSV with a document_id column: only these notes")
    ap.add_argument("--attached", type=Path, nargs="*", default=[], help="folders of extract_documents parts (Stage 2)")
    a = ap.parse_args(argv)
    only = None
    if a.only:
        with a.only.open(newline="", encoding="utf-8-sig") as fh:
            only = {r["document_id"] for r in csv.DictReader(fh)}
    try:
        counts = build(a.notes, read_locations(a.locations), a.out, PdfRenderer(dt.date.today()), only,
                       attached_files(a.attached))
    except ext.ToolError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    print(", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
