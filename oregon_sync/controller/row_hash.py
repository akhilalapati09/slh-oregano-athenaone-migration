"""Row hashes of the athena files of a load: the canonical row encoding, the key registry and the sorted hash manifest
(<load>/_hashes/<name>.csv.gz, one 'key_hash,row_hash' line per row, sorted by key_hash) that a delta load merge-joins
against the previous load's manifest.

    row_hash(["TESTPATIENT", "01/15/1970"])                          # SHA-256 hex of the whole row
    key_hash(("Client Record Number 1",), ("PMX1",))                 # SHA-256 hex of the key columns AND their values
    stats = hash_csv(Path("demographicsmatch.csv"), "demographicsmatch", ATHENA_FILES["demographicsmatch"],
                     Path("demographicsmatch.csv.gz"), Path("/tmp/work"))

Encoding: the JSON array of the values (strings as read from the CSV; separators and quotes inside a value cannot
collide); the key hash also carries the key column names, so a file whose key changes never matches its old manifest.
Memory: the manifest is sorted in runs of SORT_CHUNK records (64 bytes each, about 105 bytes per record in memory, so
about 105 MB per run) spilled to disk and merged - a file of any size sorts within that bound. Errors carry a code and the
file name, never a value."""
from __future__ import annotations

import csv
import gzip
import hashlib
import heapq
import io
import json
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

SORT_CHUNK = 1_000_000
RECORD = 64                     # key digest (32 bytes) + row digest (32 bytes)
CSV_ENCODING = "utf-8-sig"      # the ETL export and the agent's files are UTF-8 (a BOM, if any, is not part of the header)
APPOINTMENT_KEY = ("Appointment Record Number 1",)
APPOINTMENT_COMPOSITE = ("Client Record Number", "Appointment Date", "Start Time", "Provider Name", "Department")
APPOINTMENT_NOTE = ("appointment key: composite - a rescheduled appointment will appear as a cancellation plus a new "
                    "appointment in delta loads until Appointment Record Number 1 carries the PM appointment id")


class LoadError(RuntimeError):
    """A load that cannot be built as asked (shared by the load builder): a stable code and a file / segment name only."""

    def __init__(self, code: str, file: str = ""):
        super().__init__(code + (f" file={file}" if file else ""))
        self.code = code
        self.file = file


@dataclass(frozen=True)
class FileSpec:
    """source: where the file comes from; key: the columns identifying a row; fallback: the key used instead when any row
    has an empty preferred key (decided per file from the data); hashed: False for worksheets and lookup outputs."""
    source: str
    key: tuple[str, ...] = ()
    fallback: tuple[str, ...] = ()
    hashed: bool = True


def _ehr(segment: str, *key: str) -> FileSpec:
    return FileSpec(f"ehr {segment}", tuple(key))


ATHENA_FILES: dict[str, FileSpec] = {
    # PM files: etl/sql/50_out_views.sql (out.<name>), exported by etl/run_etl.py step 55_export
    "demographicsmatch": FileSpec("etl out.demographicsmatch", ("Client Record Number 1",)),
    "patientinsurance": FileSpec("etl out.patientinsurance", ("Client Record Number 1", "Insurance Type")),
    "appointment_future": FileSpec("etl out.appointment_future", APPOINTMENT_KEY, APPOINTMENT_COMPOSITE),
    "appointment_history": FileSpec("etl out.appointment_history", APPOINTMENT_KEY, APPOINTMENT_COMPOSITE),
    "encounter_history": FileSpec("etl out.encounter_history", ("Encounter ID",)),   # = PM PatientVisitId
    "clientrecordnumber": FileSpec("etl out.clientrecordnumber", ("Client Record Number", "Record Number Category")),
    "provider_worksheet": FileSpec("etl out.provider_worksheet", hashed=False),     # a worksheet, not an import file
    # clinical files: sql/oregon_migration_queries/3_ehr_extract (header = the query's column aliases)
    "EHR_S00_patient_scope": FileSpec("ehr S00", hashed=False),                       # who is in scope, no import
    "EHR_S01_problems": _ehr("S01", "src_problem_id"),
    "EHR_S02_medications": _ehr("S02", "src_medication_id"),
    "EHR_S03_allergies": _ehr("S03", "src_allergy_id"),
    "EHR_S04_immunizations": _ehr("S04", "src_immunization_id"),
    "EHR_S05_vitals_A": _ehr("S05 query A", "src_obs_id"),
    "EHR_S05_vitals_B": FileSpec("ehr S05 query B (lookup, no patient)", hashed=False),
    "EHR_S06_social_history_A": _ehr("S06 query A", "src_obs_id"),
    "EHR_S06_social_history_B": FileSpec("ehr S06 query B (lookup, no patient)", hashed=False),
    "EHR_S07_family_history": _ehr("S07", "src_table", "src_id"),   # two source tables: the id alone is not unique
    "EHR_S08_surgical_history": _ehr("S08", "src_problem_id"),
    "EHR_S09_documents_index": _ehr("S09", "src_document_id"),
    # documents: the agent's attachments metadata (manifest columns), uploaded rows only
    "documents": FileSpec("agent attachments.csv.gz", ("DOCUMENT_ID",)),
}


@dataclass(frozen=True)
class HashStats:
    rows: int               # data rows read from the file
    manifest_rows: int      # lines written to the manifest
    distinct_keys: int
    duplicate_keys: int     # rows whose key equals another row's key (rows - distinct_keys)
    key: tuple[str, ...]    # the key columns used
    note: str | None        # why the fallback key was used, else None


def _digest(payload: object) -> bytes:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")).digest()


def row_hash(values: Sequence[str]) -> str:
    return _digest(list(values)).hex()


def key_hash(columns: Sequence[str], values: Sequence[str]) -> str:
    return _digest([list(columns), list(values)]).hex()


# ---- reading --------------------------------------------------------------------------------------------------------------

def _rows(path: Path, name: str) -> Iterator[list[str]]:
    """The header, then every data row; each row must be as wide as the header."""
    with open(path, encoding=CSV_ENCODING, newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            raise LoadError("CSV_HEADER_MISSING", name)
        yield header
        for row in reader:
            if len(row) != len(header):
                raise LoadError("CSV_ROW_WIDTH", name)
            yield row


def count_rows(path: Path, name: str) -> int:
    return sum(1 for _ in _rows(path, name)) - 1


def _indexes(header: list[str], columns: tuple[str, ...], name: str) -> list[int]:
    missing = [c for c in columns if c not in header]
    if missing:
        raise LoadError("KEY_COLUMN_MISSING", name)
    return [header.index(c) for c in columns]


def _choose_key(path: Path, name: str, spec: FileSpec) -> tuple[tuple[str, ...], str | None]:
    if not spec.fallback:
        return spec.key, None
    rows = _rows(path, name)
    idx = _indexes(next(rows), spec.key, name)
    seen = filled = 0
    for row in rows:
        seen += 1
        filled += all(row[i].strip() for i in idx)
    return (spec.key, None) if seen and filled == seen else (spec.fallback, APPOINTMENT_NOTE)


# ---- sorting and writing --------------------------------------------------------------------------------------------------

def _spill(records: list[bytes], folder: Path, n: int) -> Path:
    path = folder / f"run-{n:05d}.bin"
    with open(path, "wb") as fh:
        fh.writelines(records)
    return path


def _read_run(path: Path) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        while block := fh.read(RECORD * 4096):
            for start in range(0, len(block), RECORD):
                yield block[start:start + RECORD]


def _sorted(records: Iterable[bytes], folder: Path, chunk: int) -> Iterator[bytes]:
    runs: list[Path] = []
    buffer: list[bytes] = []
    for record in records:
        buffer.append(record)
        if len(buffer) >= chunk:
            buffer.sort()
            runs.append(_spill(buffer, folder, len(runs)))
            buffer = []
    buffer.sort()
    return heapq.merge(*(_read_run(r) for r in runs), buffer)


def hash_csv(path: Path, name: str, spec: FileSpec, manifest: Path, tmp: Path, chunk: int = SORT_CHUNK) -> HashStats:
    """Streams the CSV once (twice when the key has a fallback), writes the gzip manifest (mtime 0: the same file gives
    the same bytes) and returns the counts. Sort runs live in a private folder under tmp, removed on return."""
    key, note = _choose_key(path, name, spec)
    rows = _rows(path, name)
    idx = _indexes(next(rows), key, name)
    counted = [0]

    def records() -> Iterator[bytes]:
        for row in rows:
            counted[0] += 1
            yield _digest([list(key), [row[i] for i in idx]]) + _digest(row)

    written = duplicates = 0
    with tempfile.TemporaryDirectory(dir=tmp) as runs, open(manifest, "wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
            io.TextIOWrapper(gz, encoding="ascii", newline="\n") as out:
        previous = None
        for record in _sorted(records(), Path(runs), chunk):
            written += 1
            duplicates += record[:32] == previous
            previous = record[:32]
            out.write(f"{record[:32].hex()},{record[32:].hex()}\n")
    return HashStats(counted[0], written, written - duplicates, duplicates, key, note)
