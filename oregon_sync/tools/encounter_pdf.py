"""Stage 3 encounter PDF: one PDF per visit note in the layout of the athenaFlow print (format approved by the user 12/14).

    py -m oregon_sync.tools.encounter_pdf --notes <notes> --pm <extract_pm parts> --locations <locations.csv> --out <folder>
          [--attached <extract_documents parts> ...] [--only <csv with document_id>]

Microsoft Word (COM, Windows only) renders the STORED note RTF, so bold, tables and fonts stay. Around it goes what athenaFlow
adds when it prints: page header (practice, address, print date, page, patient, chart number, home phone, insurance), title
block, external-attachment block, addenda and the "Electronically Signed by" lines. Home phone, provider and signatures are
the print fields of extract_note_text (agent 3.1.0); insurance is the PM visit's primary carrier of that day (user 12/14).

locations.csv: location_id, address, phone (src_location_id -> the two address lines of the header).
A note that only points to an attached file is not rendered (user 12/15): the file Stage 2 already put in S3 IS the encounter
PDF, as it is - no conversion, no second copy; the report gives its S3 key (ATTACHED_FILE). When Stage 2 has not delivered it,
the note is FAILED / ATTACHED_FILE_NOT_IN_S3. An empty note gets a PDF with an empty body. pdf_report.csv has one line per note, with the print details that were missing.
Output is PHI: secure work folder only. Prints counts only. Run encounter_build first - it fetches the note files."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Protocol, Self

from oregon_sync.tools import clinical_extract_tool as ext
from oregon_sync.tools.encounter_build import NoteFailed, Row, full_name, note_rows, part_raw, provider_name, read_gz, user_names
from oregon_sync.tools.encounter_notes import note_kind, split_sections
from oregon_sync.tools.render_note_samples import RTF_START, _rtf_end, note_text

PRACTICE = "Oregon Neurology Associates"
REPORT_FILE = "pdf_report.csv"
REPORT_COLUMNS = ("pm_id", "document_id", "document_type", "date", "status", "reason", "missing", "file", "s3_keys")
PM_NULL = "\\N"


class Location(NamedTuple):
    address: str
    phone: str


@dataclass(frozen=True)
class Page:
    """Everything printed for one note."""
    document_id: str
    document_type: str
    title: str
    provider: str
    location: str
    address: str
    phone: str
    patient: str
    sex: str
    dob: str
    chart: str
    home_phone: str
    insurance: str
    rtf_parts: tuple[str, ...]         # the note, then the addenda stored as RTF
    text_parts: tuple[str, ...]        # text stored outside RTF: attachment blocks, plain-text notes and addenda
    signatures: tuple[str, ...]


class Renderer(Protocol):
    def render(self, page: Page, out: Path) -> None: ...


# ---------- text rules ----------

def split_note(raw: str) -> tuple[str, str]:
    """(the RTF body, the plain text stored around it)."""
    start = raw.find(RTF_START)
    if start < 0:
        return "", raw.strip()
    end = _rtf_end(raw, start)
    return raw[start:end], (raw[:start] + raw[end:]).strip()


def rtf_bytes(rtf: str) -> bytes:
    """RTF is an ASCII format: every other character becomes its \\uN? escape (UTF-16 units, signed), so none is lost."""
    def escape(match: re.Match[str]) -> str:
        units = match.group().encode("utf-16-be")
        codes = (int.from_bytes(units[i:i + 2], "big", signed=True) for i in range(0, len(units), 2))
        return "".join(f"\\u{c}?" for c in codes)
    return re.sub(r"[^\x00-\x7f]", escape, rtf).encode("ascii")


def phone_text(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    return f"({digits[:3]}){digits[3:6]}-{digits[6:]}" if len(digits) == 10 else (value or "").strip()


def note_title(description: str, doc_type: str) -> str:
    """The description repeats '<type> <date> - ' before the title; athenaFlow prints only the title."""
    return re.sub(rf"^\s*{re.escape(doc_type)}\s+\d{{2}}/\d{{2}}/\d{{4}}\s*-\s*", "", description).strip() or doc_type


def signature_line(sig: Mapping[str, str]) -> str:
    when = dt.datetime.strptime(sig["time"], "%m/%d/%Y %H:%M:%S")
    return f"Electronically Signed by {full_name(sig)} on {when:%m/%d/%Y} at {when.strftime('%I:%M %p').lstrip('0')}"


# ---------- insurance of the visit ----------

class VisitInsurance:
    """The header's insurance: the primary carrier of the PM visit of the same patient and day."""

    def __init__(self, profiles: Iterable[Row], visits: Iterable[Row], carriers: Iterable[Row], policies: Iterable[Row]) -> None:
        patient = {r["PatientProfileId"]: r["PatientId"] for r in profiles}
        self._carriers = {r["InsuranceCarriersId"]: r["Name"].strip() for r in carriers}
        self._groups = {r["PatientInsuranceId"]: r["GroupId"] for r in policies}
        self._visits: dict[tuple[str, str], list[Row]] = defaultdict(list)
        for v in visits:
            year, month, day = v["Visit"][:10].split("-")
            self._visits[(patient.get(v["PatientProfileId"], ""), f"{month}/{day}/{year}")].append(v)

    @classmethod
    def from_folder(cls, pm: Path) -> VisitInsurance:
        def rows(name: str) -> list[Row]:
            return [r for path in sorted(pm.glob(f"**/{name}.csv.gz")) for r in read_gz(path)]
        return cls(rows("PatientProfile"), rows("PatientVisit"), rows("ref_InsuranceCarriers"), rows("PatientInsurance"))

    def line(self, pm_id: str, date: str) -> str:
        """'Ins: Medicare (10)  Grp: ...' (the number is the PM carrier id); "" without a visit or when its visits differ."""
        visits = self._visits.get((pm_id, date), [])
        carriers = {v["PrimaryInsuranceCarriersId"] for v in visits}
        name = self._carriers.get(next(iter(carriers)), "") if len(carriers) == 1 else ""
        if not name:
            return ""
        group = self._groups.get(visits[0]["PrimaryPICarrierId"], "")
        return f"Ins: {name} ({next(iter(carriers))})" + (f"  Grp: {group}" if group not in ("", PM_NULL) else "")


# ---------- one note -> one page ----------

def page_of(notes: Path, rows: list[Row], names: Mapping[str, str], insurance: VisitInsurance,
            locations: Mapping[str, Location]) -> Page | None:
    """The page of a note; None when the note only points to an attached file."""
    head = rows[0]
    if head["src_part_document_id"] != head["src_document_id"]:
        raise NoteFailed("NOTE_PART_MISSING")
    raws = [part_raw(notes, r) for r in rows]
    text = note_text(raws[0])
    if note_kind(head["src_doc_type"], text, split_sections(text).sections) == "ATTACHMENT":
        return None
    split = [split_note(raw) for raw in raws]
    place = locations.get(head["src_location_id"], Location("", ""))
    sex = head["Legal Sex"].strip().upper()
    date = head["Document Date/Time"][:10]
    home = phone_text(head.get("print_home_phone") or "")
    return Page(
        document_id=head["src_document_id"], document_type=head["src_doc_type"],
        title=f"{date} - {head['src_doc_type']}: {note_title(head['Internal Notes/Description'], head['src_doc_type'])}",
        provider=provider_name(head, names), location=head["Department"], address=place.address, phone=place.phone,
        patient=f"{head['First Name']} {head['Last Name']}".strip(),
        sex="Male" if sex.startswith("M") else "Female" if sex.startswith("F") else "", dob=head["DOB"],
        chart=head["src_ehr_mrn"].strip(), home_phone=f"Home: {home}" if home else "",
        insurance=insurance.line(head["Client Record Number 1"].strip(), date),
        rtf_parts=tuple(rtf for rtf, _plain in split if rtf), text_parts=tuple(plain for _rtf, plain in split if plain),
        signatures=tuple(signature_line(s) for s in json.loads(head.get("print_signatures") or "[]")))


def attached_files(folders: Iterable[Path]) -> dict[str, list[str]]:
    """Document id -> the S3 keys of its attached files, from the metadata parts of extract_documents."""
    found: dict[str, dict[str, None]] = defaultdict(dict)
    for folder in folders:
        for path in sorted(folder.glob("**/documents.csv.gz")):
            for row in read_gz(path):
                if row["status"] == "uploaded" and "src_note_format" not in row:      # not the note text parts
                    found[row["src_document_id"]][row["s3_key"]] = None
    return {doc: sorted(keys) for doc, keys in found.items()}


def _missing(page: Page) -> str:
    return " ".join(k for k in ("signatures", "home_phone", "address", "insurance") if not getattr(page, k))


def build(notes: Path, insurance: VisitInsurance, locations: Mapping[str, Location], out: Path, renderer: Renderer,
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
                page = page_of(notes, rows, names, insurance, locations)
                if page is None:
                    keys = (attached or {}).get(doc_id)
                    if not keys:
                        raise NoteFailed("ATTACHED_FILE_NOT_IN_S3")
                    line |= {"status": "ATTACHED_FILE", "s3_keys": " | ".join(keys)}
                else:
                    renderer.render(page, out / name)
                    line |= {"status": "PDF", "missing": _missing(page), "file": name}
                    counts.update(f"without {m}" for m in _missing(page).split())
            except NoteFailed as exc:
                line |= {"status": "FAILED", "reason": str(exc)}
            except Exception as exc:  # noqa: BLE001 - one bad note must not stop the batch
                line |= {"status": "FAILED", "reason": f"RENDER_ERROR:{type(exc).__name__}"}
            counts[line["status"].lower()] += 1
            writer.writerow(line)
    return dict(counts)


# ---------- Word ----------

class WordRenderer:
    """Adapter over Word COM. One hidden Word for the whole run; every document is closed unsaved."""
    EXPORT_PDF, HEADER_PRIMARY, FIELD_PAGE, STYLE_NORMAL, TAB_CENTRE, TAB_RIGHT, CHARACTER = 17, 1, 33, -1, 1, 2, 1

    def __enter__(self) -> Self:
        import win32com.client  # Windows workstation only
        self._word = win32com.client.DispatchEx("Word.Application")
        self._word.Visible, self._word.DisplayAlerts = False, 0
        return self

    def __exit__(self, *_exc: object) -> None:
        self._word.Quit(0)

    def render(self, page: Page, out: Path) -> None:
        doc = self._word.Documents.Add()
        tmp = out.with_suffix(".rtf.tmp")
        try:
            setup, normal = doc.PageSetup, doc.Styles(self.STYLE_NORMAL)
            setup.TopMargin = setup.BottomMargin = 54
            setup.LeftMargin = setup.RightMargin = 72
            normal.Font.Name, normal.Font.Size = "Arial", 10
            normal.ParagraphFormat.SpaceAfter = normal.ParagraphFormat.SpaceBefore = 0
            normal.ParagraphFormat.LineSpacingRule = 0
            self._header(doc, page, setup.PageWidth - setup.LeftMargin - setup.RightMargin)
            doc.Content.Text = page.title
            doc.Content.Font.Bold = True
            self._line(doc, f"Provider: {page.provider}", bold=True)
            self._line(doc, f"Location of Care: {page.location}", bold=True)
            self._line(doc, "")
            for rtf in page.rtf_parts:
                tmp.write_bytes(rtf_bytes(rtf))
                doc.Content.InsertParagraphAfter()
                doc.Content.Paragraphs.Last.Range.InsertFile(str(tmp.resolve()))
            for text in page.text_parts:
                self._line(doc, "_" * 70)
                for line in text.splitlines():
                    if line.strip("_ "):
                        self._line(doc, line.rstrip(), font="Courier New", size=9)
            if page.signatures:
                self._line(doc, "")
                self._line(doc, "")
                for line in page.signatures:
                    self._line(doc, line, bold=True)
                self._line(doc, "_" * 70)
            doc.ExportAsFixedFormat(str(out.resolve()), self.EXPORT_PDF)
        finally:
            doc.Close(False)
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _line(doc: Any, text: str, bold: bool = False, font: str = "Arial", size: float = 10) -> None:
        doc.Content.InsertParagraphAfter()
        rng = doc.Content.Paragraphs.Last.Range
        rng.Text = text
        rng.ParagraphFormat.Reset()
        rng.Font.Reset()
        rng.Font.Name, rng.Font.Size, rng.Font.Bold = font, size, bold

    def _header(self, doc: Any, page: Page, width: float) -> None:
        today = dt.date.today()
        head = doc.Sections(1).Headers(self.HEADER_PRIMARY).Range
        head.Text = (f"{PRACTICE}\t{today:%B} {today.day}, {today.year}\r{page.address}\tPage \r{page.phone}\t{page.document_type}"
                     f"\r\r{page.patient}\t\t{page.home_phone}\r{page.sex}  DOB: {page.dob}\t{page.chart}\t{page.insurance}\r")
        head.Font.Name, head.Font.Size = "Arial", 9
        head.ParagraphFormat.TabStops.ClearAll()
        head.ParagraphFormat.TabStops.Add(width, self.TAB_RIGHT)
        for i in (5, 6):                                          # patient lines: chart number in the middle
            tabs = head.Paragraphs(i).Range.ParagraphFormat.TabStops
            tabs.ClearAll()
            tabs.Add(width * 0.55, self.TAB_CENTRE)
            tabs.Add(width, self.TAB_RIGHT)
        first, name = head.Paragraphs(1).Range, head.Paragraphs(5).Range
        first.Font.Bold, first.Font.Size = True, 11
        name.Font.Bold, name.Font.Size = True, 11
        phone = name.Duplicate                                    # the phone right of the name prints regular
        phone.MoveStart(self.CHARACTER, name.Text.find("\t"))
        phone.Font.Bold, phone.Font.Size = False, 9
        number = head.Paragraphs(2).Range
        number.MoveEnd(self.CHARACTER, -1)
        number.Collapse(0)
        doc.Fields.Add(number, self.FIELD_PAGE)


def read_locations(path: Path) -> dict[str, Location]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return {r["location_id"]: Location(r["address"], r["phone"]) for r in csv.DictReader(fh)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("--notes", "--pm", "--locations", "--out"):
        ap.add_argument(name, type=Path, required=True)
    ap.add_argument("--only", type=Path, default=None, help="CSV with a document_id column: only these notes")
    ap.add_argument("--attached", type=Path, nargs="*", default=[], help="folders of extract_documents parts (Stage 2)")
    a = ap.parse_args(argv)
    only = None
    if a.only:
        with a.only.open(newline="", encoding="utf-8-sig") as fh:
            only = {r["document_id"] for r in csv.DictReader(fh)}
    try:
        with WordRenderer() as word:
            counts = build(a.notes, VisitInsurance.from_folder(a.pm), read_locations(a.locations), a.out, word, only,
                           attached_files(a.attached))
    except ext.ToolError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    print(", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
