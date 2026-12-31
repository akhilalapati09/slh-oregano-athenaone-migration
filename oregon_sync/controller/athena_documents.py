"""Builds the athena Documents import files from the extract_documents metadata parts (one row per attached file, EHR_S11
columns + s3_key / sha256 / size / pages / status / reason) and the S3 verification of every uploaded file
(document_verify.verify_documents). extract_note_text parts (typed notes) are read through note_row: a note is delivered as
its encounter PDF.

    counts = build_documents(parts, verified, "slh-rpa-intg", identity_name, load_dir, max_rows=50_000)
    -> <load_dir>/documents/Documents_0001.csv, _0002, ...   athena Document spec, HEADERS order (PHI: secure folder only)
       <load_dir>/documents/exceptions.csv                    src_document_id, src_extref_id, status, reason (no PHI)
       <load_dir>/documents_may_error/Documents_0001.csv, ...  files rejected for athena's limits (format / size / pages) but
                                                              shipped to S3 and verified: same layout, the reason first in
                                                              Internal Notes - athena may refuse these rows (user 12/03:
                                                              load them anyway, the errors tell us up front)
       <load_dir>/reconciliation.json                         "documents": counts, files, identity name (merged in)

A row is delivered only when the agent uploaded the file (status uploaded), S3 holds it with the reported size and SHA-256
(verified), its Document Date/Time is MM/DD/YYYY HH24:MI and not after `now` (athena errors the row otherwise) and it has a
Document Category (S11 leaves it blank for DROP / SKIP / UNMAPPED / APPEND types). Every other row is in exceptions.csv with
one bucket: excluded | rejected | failed (the agent's status and reason) | missing | mismatch (S3) | date_invalid |
category_missing | confidential_hold (CONFTYPE not 0 and not in RELEASED_CONFTYPES: held until ONA confirms the type;
'Confidential', 'Genetic' and 'Behavioral Health' are released - #14, D1 - any other type stays held). Counts always add up: rows = delivered + every other bucket; may_error is not a bucket - it counts the
rejected rows that are also in the may-error index.
Mapping (to_row, pure): names / DOB / sex / department / date / category / label / internal notes / notes / Record Number
Category 1 / Client Record Number 1 from the part; Document Link = s3://<bucket>/<s3_key>; Identity Name = identity_name
(the name of our S3 access in athena's vault - from the athena Imports PM; required); Deleted Y/N = N; Patient ID, SSN,
address and phones blank. Tab characters are replaced by spaces (athena refuses them in notes). Department is passed through
as the EHR location name: the department crosswalk (etl/ref/oregano/department.csv) is still empty - the validator
(etl/validate_load.py) reports DEPARTMENT_CROSSWALK_EMPTY once.
Internal Notes of files of visit documents: document_labels.label ('Related to Office Visit: <PM appointment type> <date>
- <title>', ONA 12/24); appointment types from PM_E05 when given (reconciliation 'pm_appointment_types').
Parts are read row by row, never all in memory."""
from __future__ import annotations

import csv
import gzip
import json
import os
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from oregon_sync.controller.document_labels import NOTE, AppointmentTypes, label
from oregon_sync.controller.document_verify import DocRef
from oregon_sync.controller.row_hash import LoadError

HEADERS = ["Last Name", "First Name", "Patient ID", "Middle Name", "Legal Sex", "DOB", "SSN", "Address", "Address Line 2",
           "City", "State", "ZIP Code", "Home Phone", "Work Phone", "Mobile Phone", "Department", "Document Date/Time",
           "Document Category", "Document Label", "Document Link", "Identity Name", "Internal Notes/Description", "Notes",
           "Deleted Y/N", "Record Number Category 1", "Client Record Number 1"]
FROM_PART = ("Last Name", "First Name", "Middle Name", "Legal Sex", "DOB", "Department", "Document Date/Time",
             "Document Category", "Document Label", "Internal Notes/Description", "Notes", "Record Number Category 1",
             "Client Record Number 1")
PART_REQUIRED = (*FROM_PART, "src_document_id", "src_extref_id", "s3_key", "sha256", "size", "status", "reason")
EXCEPTION_COLUMNS = ("src_document_id", "src_extref_id", "status", "reason")
DATE_FORMAT = "%m/%d/%Y %H:%M"
FOLDER = "documents"
MAY_ERROR_FOLDER = "documents_may_error"
MAX_NOTE_CHARS = 4000
MB = 1024 * 1024
EXCEPTIONS = "exceptions.csv"
RECONCILIATION = "reconciliation.json"
DEFAULT_MAX_ROWS = 50_000
VERIFY_REASON = {"missing": "S3_OBJECT_MISSING", "mismatch": "S3_OBJECT_MISMATCH"}


@dataclass
class DocumentCounts:
    rows: int = 0
    delivered: int = 0
    excluded: int = 0
    rejected: int = 0
    failed: int = 0
    missing: int = 0
    mismatch: int = 0
    date_invalid: int = 0
    category_missing: int = 0
    confidential_hold: int = 0
    may_error: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


def _valid_date(value: str, now: datetime) -> bool:
    try:
        when = datetime.strptime(value.strip(), DATE_FORMAT)
    except ValueError:
        return False
    return when <= now and value.strip() == when.strftime(DATE_FORMAT)


def _clean(value: str) -> str:
    return (value or "").replace("\t", " ").strip()


def to_row(meta: Mapping[str, str], bucket: str, identity_name: str, now: datetime) -> list[str] | str:
    """The athena row in HEADERS order, or the exception code DATE_INVALID / CATEGORY_MISSING."""
    if not _valid_date(meta.get("Document Date/Time") or "", now):
        return "DATE_INVALID"
    if not _clean(meta.get("Document Category", "")):
        return "CATEGORY_MISSING"
    values = {h: "" for h in HEADERS}
    values.update({h: _clean(meta.get(h, "")) for h in FROM_PART})
    values.update({"Document Link": f"s3://{bucket}/{meta['s3_key']}", "Identity Name": identity_name, "Deleted Y/N": "N"})
    return [values[h] for h in HEADERS]


NOTE_MARKER = "src_note_format"            # only an extract_note_text part has it
NOTE_REQUIRED = (*(c for c in FROM_PART if c != "Middle Name"), "src_document_id", "src_part_document_id", NOTE_MARKER,
                 "s3_key", "sha256", "size", "status", "reason", "pdf_status", "pdf_reason", "pdf_s3_key", "pdf_sha256")


def note_row(row: Mapping[str, str]) -> dict[str, str]:
    """An extract_note_text line (Adapter) as an attached-file row: athena takes no RTF / TXT, so a typed note is delivered
    as its encounter PDF (D5, client 12/15). A signed addendum is printed inside its note's PDF -> excluded
    NOTE_ADDENDUM_IN_PDF; a note that only points to an attached file -> excluded NOTE_ATTACHED_FILE (the file moves with
    extract_documents); no PDF built -> excluded NOTE_PDF_NOT_BUILT; a failed / over-limit PDF -> failed / rejected with
    the PDF's reason. An XML note is delivered as its PDF too (#43: athena takes no XML, 12/30; agent 3.12.0 builds it); a
    note whose text did not move keeps its status. The PDF's size is not in the part (size blank: verified by SHA-256
    only)."""
    doc, part, fmt = row["src_document_id"], row["src_part_document_id"], row[NOTE_MARKER]
    out = {**row, "Middle Name": row.get("Middle Name", ""), "src_extref_id": "" if part == doc else part,
           "src_file_extension": fmt}

    def left_out(status: str, reason: str) -> dict[str, str]:
        return {**out, "s3_key": "", "sha256": "", "size": "", "status": status, "reason": reason}

    if part != doc:
        return left_out("excluded", "NOTE_ADDENDUM_IN_PDF")
    if row["status"] != "uploaded":
        return out
    pdf = row["pdf_status"]
    if pdf in ("uploaded", "rejected"):
        return {**out, "s3_key": row["pdf_s3_key"], "sha256": row["pdf_sha256"], "size": "", "pages": "", "status": pdf,
                "reason": row["pdf_reason"], "src_file_extension": "pdf"}
    if pdf == "attached_file":
        return left_out("excluded", "NOTE_ATTACHED_FILE")
    if pdf == "failed":
        return left_out("failed", row["pdf_reason"])
    return left_out("excluded", "NOTE_PDF_NOT_BUILT")


def read_parts(paths: Iterable[Path]) -> Iterator[dict[str, str]]:
    """Rows of extract_documents-style parts as they are; extract_note_text parts through note_row."""
    for path in paths:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            columns = set(reader.fieldnames or ())
            notes = NOTE_MARKER in columns
            if not set(NOTE_REQUIRED if notes else PART_REQUIRED) <= columns:
                raise LoadError("DOCUMENT_PART_COLUMNS_MISSING", FOLDER)
            yield from (note_row(r) for r in reader) if notes else reader


def doc_refs(paths: Iterable[Path]) -> Iterator[DocRef]:
    """Every row whose file is in S3 (uploaded, or rejected for athena's limits and shipped), as DocRef
    (duplicates kept; verify_documents checks each key once). Size None when the part does not record it."""
    for row in read_parts(paths):
        if row["s3_key"]:
            yield DocRef(row["s3_key"], row["sha256"], int(row["size"]) if row["size"] else None)


class _SplitWriter:
    """Documents_0001.csv, _0002, ... each with the header and at most max_rows rows."""

    def __init__(self, folder: Path, max_rows: int):
        self.folder, self.max_rows, self.files, self._fh, self._n = folder, max_rows, [], None, 0

    def write(self, row: list[str]) -> None:
        if self._fh is None or self._n == self.max_rows:
            self.close()
            name = f"Documents_{len(self.files) + 1:04d}.csv"
            self._fh = (self.folder / name).open("w", newline="", encoding="utf-8")
            self._writer = csv.writer(self._fh, lineterminator="\r\n")
            self._writer.writerow(HEADERS)
            self.files.append(name)
            self._n = 0
        self._writer.writerow(row)
        self._n += 1

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def _classify(row: Mapping[str, str], verified: Mapping[str, str], bucket: str, identity_name: str,
              now: datetime) -> tuple[str, str, list[str] | None]:
    """(bucket, reason, athena row or None)."""
    if not_needed_pm_file(row):
        return "excluded", NOT_NEEDED_PM_FILE, None
    if row["status"] != "uploaded":
        return row["status"], row["reason"], None
    if is_confidential(row):
        return "confidential_hold", "CONFIDENTIAL_HOLD", None
    state = verified.get(row["s3_key"], "missing")
    if state != "verified":
        return state, VERIFY_REASON[state], None
    out = to_row(row, bucket, identity_name, now)
    if isinstance(out, str):
        return out.lower(), out, None
    return "delivered", "", out


# ML.CONFTYPES ids ONA confirmed for migration. 'Confidential' 1497990261300710 (5,614): decision #14, ONA lead via Sam
# 12/10. 'Genetic' 1489691003300680 (896) and 'Behavioral Health' 1723460078829160 (1): D1, 12/16. Every other type stays held.
RELEASED_CONFTYPES = frozenset({"1497990261300710", "1489691003300680", "1723460078829160"})


# #39 (ONA, Connie 12/30): the Outlook e-mails and web pages held in PM (links to insurance cards) are not needed.
NOT_NEEDED_PM_FILE = "ONA_NOT_NEEDED_PM_FILE"
NOT_NEEDED_PM_EXTENSIONS = frozenset({".msg", ".html", ".htm"})


def not_needed_pm_file(row: Mapping[str, str]) -> bool:
    """A PM-held file (extract_pm_files: src_doc_type 'PM file') of a type ONA left out (#39)."""
    return (row.get("src_doc_type") or "").strip() == "PM file" \
        and (row.get("src_file_extension") or "").strip().lower() in NOT_NEEDED_PM_EXTENSIONS


def is_confidential(row: Mapping[str, str]) -> bool:
    """Held as confidential: CONFTYPE not 0 and not released (S11 src_confidentiality; blank before agent 2.3.1)."""
    conf = (row.get("src_confidentiality") or "0").strip()
    return conf not in ("", "0") and conf not in RELEASED_CONFTYPES


def _may_error_note(row: Mapping[str, str]) -> str:
    reason, detail = row["reason"], ""
    if reason == "OVER_PAGE_LIMIT" and row.get("pages"):
        detail = f", {row['pages']} pages"
    elif reason == "OVER_SIZE_LIMIT" and row.get("size", "").isdigit():
        detail = f", {int(row['size']) / MB:.1f} MB"
    elif reason == "UNSUPPORTED_FORMAT" and row.get("src_file_extension"):
        detail = f", .{row['src_file_extension'].strip().lower()}"
    return f"[athena may refuse: {reason}{detail}] "


def _may_error_row(row: Mapping[str, str], verified: Mapping[str, str], bucket: str, identity_name: str,
                   now: datetime) -> list[str] | None:
    """The athena row of a rejected file that is in S3 and verified (reason first in Internal Notes), else None."""
    if row["status"] != "rejected" or not row["s3_key"] or verified.get(row["s3_key"]) != "verified" \
            or is_confidential(row) or not_needed_pm_file(row):
        return None
    note = (_may_error_note(row) + _clean(row.get("Internal Notes/Description", "")))[:MAX_NOTE_CHARS]
    out = to_row({**row, "Internal Notes/Description": note}, bucket, identity_name, now)
    return out if isinstance(out, list) else None


def _merge_reconciliation(out_dir: Path, entry: dict) -> None:
    path = out_dir / RECONCILIATION
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data[FOLDER] = entry
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def build_documents(parts: Sequence[Path], verified: Mapping[str, str], bucket: str, identity_name: str, out_dir: Path,
                    max_rows: int = DEFAULT_MAX_ROWS, now: datetime | None = None,
                    appointments: AppointmentTypes | None = None) -> DocumentCounts:
    if not identity_name.strip():
        raise LoadError("IDENTITY_NAME_MISSING", FOLDER)
    if max_rows < 1:
        raise LoadError("MAX_ROWS_INVALID", FOLDER)
    now = now or datetime.now()
    folder, may_folder = out_dir / FOLDER, out_dir / MAY_ERROR_FOLDER
    for f in (folder, may_folder):
        f.mkdir(parents=True, exist_ok=True)
        for old in f.glob("Documents_*.csv"):
            old.unlink()                              # a rebuild never leaves a stale split file behind
    counts = DocumentCounts()
    split, may_split = _SplitWriter(folder, max_rows), _SplitWriter(may_folder, max_rows)
    try:
        with (folder / EXCEPTIONS).open("w", newline="", encoding="utf-8") as exc_fh:
            exceptions = csv.writer(exc_fh, lineterminator="\n")
            exceptions.writerow(EXCEPTION_COLUMNS)
            types = appointments or AppointmentTypes({})
            for row in read_parts(parts):
                counts.rows += 1
                row[NOTE] = label(row, types)            # visit files: 'Related to Office Visit: <type> <date>' (ONA 12/24)
                kind, reason, athena = _classify(row, verified, bucket, identity_name.strip(), now)
                setattr(counts, kind, getattr(counts, kind) + 1)
                if athena is not None:
                    split.write(athena)
                    continue
                exceptions.writerow([row["src_document_id"], row["src_extref_id"], kind, reason])
                may = _may_error_row(row, verified, bucket, identity_name.strip(), now)
                if may is not None:
                    may_split.write(may)
                    counts.may_error += 1
    finally:
        split.close()
        may_split.close()
    _merge_reconciliation(out_dir, {"counts": counts.as_dict(), "files": split.files,
                                    "may_error_files": [f"{MAY_ERROR_FOLDER}/{n}" for n in may_split.files],
                                    "identity_name": identity_name.strip(), "bucket": bucket,
                                    "pm_appointment_types": appointments is not None,
                                    "built": now.strftime("%Y-%m-%d %H:%M")})
    return counts
