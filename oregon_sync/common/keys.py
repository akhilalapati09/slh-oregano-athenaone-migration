"""S3 key builders shared by the agent and the controller. Keys are built from validated ids only - with one exception:
patient_document_key carries the document's original file name (made safe), which can hold a patient name, so a document
key is PHI and is never logged.

    keys.part_key("acme", "run1", "b0001", "pm", "part-0001.csv.gz")  ->  "acme/sync/run1/batches/b0001/pm/part-0001.csv.gz"
    keys.document_key("acme", sha256, ".PDF")                         ->  "acme/sync/documents/<sha256[:2]>/<sha256>.pdf"
    keys.patient_document_key("acme", "TP-1001", "48213977", "Scan 1.PDF")  ->  "acme/sync/documents/TP-1001/48213977_Scan_1.pdf"
A component that is not an id (path separator, space, comma, ...) raises ValueError. Only the first component, the
client folder, may be a path inside a shared bucket: 1 to 4 ids joined by "/" (e.g. "migration/Oregon")."""
from __future__ import annotations

import ntpath
import re

SOURCES = ("pm", "ehr", "attachments", "control", "pm_files", "ehr_images", "note_text", "encounters")
_ID = re.compile(r"[A-Za-z0-9_.-]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SUFFIX = re.compile(r"(\.[A-Za-z0-9]+)?")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
MAX_FOLDER_PARTS, MAX_PART_CHARS = 4, 64
# the buckets document FILES may go to (documents_bucket, 3.8.0, user 12/28): INTG for tests, PROD for athena loads -
# athena's Identity Name is the bucket name
DOCUMENT_BUCKETS = ("slh-rpa-intg", "slh-rpa")
MAX_NAME_CHARS = 120                 # the original file name's stem in a document key (S3 allows 1,024 bytes per key)


def _check(value: str, pattern: re.Pattern[str], what: str) -> str:
    if not pattern.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"invalid {what}")
    return value


def _id(value: str, what: str) -> str:
    return _check(value, _ID, what)


def is_id(value: object) -> bool:
    """True when value is usable as one key component (letters, digits, '_', '.', '-'; not '.' or '..')."""
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and value not in (".", "..")


def is_folder(value: object) -> bool:
    """True when value is usable as the client folder: 1 to MAX_FOLDER_PARTS ids joined by '/', each starting with a
    letter (so a date or a number can never pass as a folder) and at most MAX_PART_CHARS long."""
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return len(parts) <= MAX_FOLDER_PARTS and all(
        is_id(p) and p[0].isascii() and p[0].isalpha() and len(p) <= MAX_PART_CHARS for p in parts)


def _folder(value: str) -> str:
    if not is_folder(value):
        raise ValueError("invalid client")
    return value


def batch_prefix(client: str, run_id: str, batch_id: str) -> str:
    return f"{_folder(client)}/sync/{_id(run_id, 'run_id')}/batches/{_id(batch_id, 'batch_id')}/"


def part_key(client: str, run_id: str, batch_id: str, source: str, name: str) -> str:
    if source not in SOURCES:
        raise ValueError("invalid source")
    return batch_prefix(client, run_id, batch_id) + f"{source}/{_id(name, 'name')}"


def snapshot_key(client: str, run_id: str, table: str) -> str:
    return f"{_folder(client)}/sync/{_id(run_id, 'run_id')}/snapshots/{_id(table, 'table')}.csv.gz"


def report_key(client: str, pack: str, report: str, command_id: str) -> str:
    """A report CSV from a signed query pack (run_report): one file per command, never overwritten by another run."""
    return f"{_folder(client)}/sync/reports/{_id(pack, 'pack')}/{_id(report, 'report')}/{_id(command_id, 'command_id')}.csv.gz"


def extract_key(client: str, pack: str, report: str, command_id: str) -> str:
    """A patient-level extract file from a signed query pack (run_extract, 3.0.0): PHI, one file per command."""
    return f"{_folder(client)}/sync/extracts/{_id(pack, 'pack')}/{_id(report, 'report')}/{_id(command_id, 'command_id')}.csv.gz"


def document_key(client: str, sha256: str, suffix: str) -> str:
    """Content-addressed, shared across runs."""
    sha = _check(sha256, _SHA256, "sha256")
    return f"{_folder(client)}/sync/documents/{sha[:2]}/{sha}{_check(suffix, _SUFFIX, 'suffix').lower()}"


def safe_file_name(name: str) -> str:
    """The last path component of name with every run of characters other than letters, digits, '_', '.', '-' replaced by
    one '_' (spaces included: the key ends up in athena's Document Link), the stem capped at MAX_NAME_CHARS and the
    extension in lower case; 'file' when nothing usable is left."""
    base = ntpath.basename(name.replace("/", "\\"))
    stem, ext = ntpath.splitext(base)
    stem = _UNSAFE_NAME.sub("_", stem).strip("._")[:MAX_NAME_CHARS].rstrip("._") or "file"
    ext = re.sub(r"[^A-Za-z0-9]", "", ext).lower()
    return f"{stem}.{ext}" if ext else stem


def patient_document_key(client: str, patient_id: str, document_id: str, file_name: str, attachment_id: str = "") -> str:
    """One document file per patient folder, named like the EHR: <document id>_<original file name>. attachment_id is
    added (<document id>-<attachment id>_<name>) only to tell apart two files of one document with the same name. The same
    inputs give the same key, so a re-run overwrites instead of duplicating. PHI (the file name): never log it."""
    doc = _id(document_id, "document_id") + (f"-{_id(attachment_id, 'attachment_id')}" if attachment_id else "")
    return f"{_folder(client)}/sync/documents/{_id(patient_id, 'patient_id')}/{doc}_{safe_file_name(file_name)}"
