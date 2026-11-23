"""Reads and validates the client's document drop: a folder of files plus a metadata.csv manifest (15 columns).
The manifest holds patient names and dates of birth, so nothing from those columns is ever returned, raised or logged:
a Reject carries the row number, document id and a reason code only, and ManifestError carries a code only.

    manifest = read_manifest(Path("metadata.csv"), Path("drop"))   # raises ManifestError(code) if the file is unusable
    for doc in rows_for(manifest, {"P1"}): ...                     # doc.path is absolute and always inside the drop root
FILE_PATH is judged as a string first (absolute, UNC, drive/stream colon, '..' all mean PATH_OUTSIDE_ROOT) and the
filesystem is only consulted for paths that pass; a symlink leaving the root is rejected after resolving."""
from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

COLUMNS = (
    "PM_PATIENT_ID", "EHR_MRN", "PATIENT_LAST_NAME", "PATIENT_FIRST_NAME", "PATIENT_DOB", "PATIENT_SEX", "DOCUMENT_ID",
    "DOCUMENT_TYPE", "DOCUMENT_DESCRIPTION", "DOCUMENT_DATE", "PROVIDER_NAME", "LOCATION_OF_CARE", "SIGNED_STATUS",
    "FILE_NAME", "FILE_PATH",
)
REQUIRED = (
    "PM_PATIENT_ID", "PATIENT_LAST_NAME", "PATIENT_DOB", "DOCUMENT_ID", "DOCUMENT_TYPE", "DOCUMENT_DATE", "FILE_NAME",
    "FILE_PATH",
)
MAX_FILE_BYTES = 5 * 1024**3
EMITTED_REASONS = (
    "REQUIRED_BLANK", "ID_SCIENTIFIC_NOTATION", "DUPLICATE_DOCUMENT_ID", "PATH_OUTSIDE_ROOT", "NAME_PATH_MISMATCH",
    "FILE_MISSING", "FILE_EMPTY", "FILE_TOO_LARGE",
)
_SCIENTIFIC_ID = re.compile(r"\d+(\.\d+)?[eE]\+\d+")


class ManifestError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DocRow:
    row: int  # 1-based data row (the first row after the header is 1)
    document_id: str
    pm_patient_id: str
    path: Path


@dataclass(frozen=True)
class Reject:
    row: int
    document_id: str
    reason: str


@dataclass(frozen=True)
class Manifest:
    sha256: str  # of the manifest file's raw bytes, so a later command can tell the client changed it
    rows: tuple[DocRow, ...]
    rejects: tuple[Reject, ...]


def _relative_parts(file_path: str) -> tuple[str, ...] | None:
    """The path components if file_path is a plain relative path, else None (decided from the string alone)."""
    if ":" in file_path or file_path.startswith(("/", "\\")):
        return None
    pure = PureWindowsPath(file_path)
    if pure.drive or pure.root or ".." in pure.parts:
        return None
    return pure.parts


def _check_file(root: Path, cell: dict[str, str], max_bytes: int) -> tuple[Path | None, str | None]:
    """(absolute path, None) for a usable file, else (None, reason). Rules after the id rules, in order."""
    parts = _relative_parts(cell["FILE_PATH"])
    if not parts:
        return None, "PATH_OUTSIDE_ROOT"
    resolved = root.joinpath(*parts).resolve()
    if not resolved.is_relative_to(root):
        return None, "PATH_OUTSIDE_ROOT"
    if parts[-1] != cell["FILE_NAME"]:
        return None, "NAME_PATH_MISMATCH"
    try:
        size = resolved.stat().st_size if resolved.is_file() else None
    except OSError:
        size = None
    if size is None:
        return None, "FILE_MISSING"
    if size == 0:
        return None, "FILE_EMPTY"
    if size > max_bytes:
        return None, "FILE_TOO_LARGE"
    return resolved, None


def _read_cells(raw: bytes) -> list[dict[str, str]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ManifestError("NOT_UTF8") from None  # the decode error text quotes bytes of the file
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if not set(COLUMNS) <= set(reader.fieldnames or ()):
        raise ManifestError("MISSING_COLUMNS")
    return [{col: (rec.get(col) or "").strip() for col in COLUMNS} for rec in reader]


def read_manifest(csv_path: Path, root: Path, *, max_bytes: int = MAX_FILE_BYTES) -> Manifest:
    with csv_path.open("rb") as fh:
        raw = fh.read()
    root = root.resolve()
    rows: list[DocRow] = []
    rejects: list[Reject] = []
    seen: set[str] = set()
    for number, cell in enumerate(_read_cells(raw), start=1):
        doc_id = cell["DOCUMENT_ID"]
        reason = None
        path = None
        if any(not cell[col] for col in REQUIRED):
            reason = "REQUIRED_BLANK"
        elif _SCIENTIFIC_ID.fullmatch(doc_id):
            reason = "ID_SCIENTIFIC_NOTATION"
        elif doc_id in seen:
            reason = "DUPLICATE_DOCUMENT_ID"
        else:
            path, reason = _check_file(root, cell, max_bytes)
        if reason:
            rejects.append(Reject(number, doc_id, reason))
            continue
        seen.add(doc_id)
        rows.append(DocRow(number, doc_id, cell["PM_PATIENT_ID"], path))
    return Manifest(hashlib.sha256(raw).hexdigest(), tuple(rows), tuple(rejects))


def rows_for(manifest: Manifest, pm_patient_ids: set[str]) -> list[DocRow]:
    return [row for row in manifest.rows if row.pm_patient_id in pm_patient_ids]
