"""Row hashes of the athena files of a load: the canonical row encoding, the key registry and the sorted hash manifest
(<load>/_hashes/<name>.csv.gz) that a delta load merge-joins against the previous load's manifest. A manifest's first line
is '#key=<JSON list of the key column names>', for a file with volatile columns followed by '#volatile=<JSON list>'
(open_manifest reads both back as a ManifestKey: a delta must refuse to diff two manifests whose ManifestKeys differ),
then one 'key_hash,row_hash' line per row, sorted by key_hash. Volatile columns (FileSpec.volatile: values stamped at
extraction time, e.g. the EHR queries' Extraction Date = SYSDATE) stay in the data file but are left out of the row hash,
so a row extracted again on a later day is unchanged.

    row_hash(["TESTPATIENT", "01/15/1970"])                          # SHA-256 hex of the whole row
    key_hash(("Client Record Number 1",), ("PMX1",))                 # SHA-256 hex of the key columns AND their values
    stats = hash_csv(Path("demographicsmatch.csv"), "demographicsmatch", ATHENA_FILES["demographicsmatch"],
                     Path("demographicsmatch.csv.gz"), Path("/tmp/work"))
    with open_manifest(Path("demographicsmatch.csv.gz")) as (key, lines): ...   # key columns, (key_hash, row_hash) pairs

Encoding: the JSON array of the values (strings as read from the CSV; separators and quotes inside a value cannot
collide); the key hash also carries the key column names, so a file whose key changes never matches its old manifest.
Memory: the manifest is sorted in runs of SORT_CHUNK records (64 bytes each, about 105 bytes per record in memory, so
about 105 MB per run) spilled to disk and merged - a file of any size sorts within that bound. CSV fields may be up to
CSV_FIELD_LIMIT characters (set process-wide on import; the csv default of 131072 is too small for free-text notes).
Errors carry a code and the file name, never a value: CSV_HEADER_MISSING, DUPLICATE_HEADER, CSV_ROW_WIDTH, CSV_PARSE,
CSV_ENCODING, KEY_COLUMN_MISSING."""
from __future__ import annotations

import contextlib
import csv
import gzip
import hashlib
import heapq
import io
import itertools
import json
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

SORT_CHUNK = 1_000_000
RECORD = 64                     # key digest (32 bytes) + row digest (32 bytes)
CSV_ENCODING = "utf-8-sig"      # the ETL export and the agent's files are UTF-8 (a BOM, if any, is not part of the header)
CSV_FIELD_LIMIT = 64 * 1024 * 1024   # characters per field: far above any value of the files (notes are cut at 4000)
MANIFEST_KEY_PREFIX, MANIFEST_VOLATILE_PREFIX = "#key=", "#volatile="
APPOINTMENT_KEY = ("Appointment Record Number 1",)
APPOINTMENT_COMPOSITE = ("Client Record Number", "Appointment Date", "Start Time", "Provider Name", "Department")
APPOINTMENT_NOTE = ("appointment key: composite or not unique - appointment deltas are NOT safe to derive while the key is "
                    "composite or duplicate_keys > 0 (a rescheduled appointment would appear as a cancellation plus a new "
                    "appointment, and appointments sharing a key cannot be told apart) until Appointment Record Number 1 "
                    "carries the PM appointment id")

csv.field_size_limit(CSV_FIELD_LIMIT)


class LoadError(RuntimeError):
    """A load that cannot be built as asked (shared by the load builder): a stable code and a file / segment name only."""

    def __init__(self, code: str, file: str = ""):
        super().__init__(code + (f" file={file}" if file else ""))
        self.code = code
        self.file = file


@dataclass(frozen=True)
class FileSpec:
    """source: where the file comes from; key: the columns identifying a row; fallback: the key used instead when any row
    has an empty preferred key (decided per file from the data); hashed: False for worksheets and lookup outputs;
    volatile: columns stamped at extraction time, left out of the row hash (missing from the header: a LoadError)."""
    source: str
    key: tuple[str, ...] = ()
    fallback: tuple[str, ...] = ()
    hashed: bool = True
    volatile: tuple[str, ...] = ()


@dataclass(frozen=True)
class ManifestKey:
    """What a manifest's digests depend on: the key columns and the columns left out of the row hash."""
    columns: tuple[str, ...]
    volatile: tuple[str, ...] = ()


EXTRACTION_DATE = ("Extraction Date",)   # TO_CHAR(SYSDATE, 'MM/DD/YYYY') in the S01-S04 queries: a run stamp


def _ehr(segment: str, *key: str, volatile: tuple[str, ...] = ()) -> FileSpec:
    return FileSpec(f"ehr {segment}", tuple(key), volatile=volatile)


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
    "EHR_S01_problems": _ehr("S01", "src_problem_id", volatile=EXTRACTION_DATE),
    "EHR_S02_medications": _ehr("S02", "src_medication_id", volatile=EXTRACTION_DATE),
    "EHR_S03_allergies": _ehr("S03", "src_allergy_id", volatile=EXTRACTION_DATE),
    "EHR_S04_immunizations": _ehr("S04", "src_immunization_id", volatile=EXTRACTION_DATE),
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

def csv_records(fh: IO[str], name: str) -> Iterator[list[str]]:
    """The header (non-empty, no duplicate names), then every data row of an open text file. A malformed or oversized field
    is CSV_PARSE, a byte that is not UTF-8 CSV_ENCODING - with the file name only."""
    reader = csv.reader(fh)
    try:
        header = next(reader, None)
        if not header:
            raise LoadError("CSV_HEADER_MISSING", name)
        if len(set(header)) != len(header):
            raise LoadError("DUPLICATE_HEADER", name)
        yield header
        yield from reader
    except UnicodeDecodeError:
        raise LoadError("CSV_ENCODING", name) from None
    except csv.Error:
        raise LoadError("CSV_PARSE", name) from None


def csv_rows(path: Path, name: str) -> Iterator[list[str]]:
    """The header, then every data row; each row must be as wide as the header."""
    with open(path, encoding=CSV_ENCODING, newline="") as fh:
        records = csv_records(fh, name)
        header = next(records)
        yield header
        for row in records:
            if len(row) != len(header):
                raise LoadError("CSV_ROW_WIDTH", name)
            yield row


def count_rows(path: Path, name: str) -> int:
    return sum(1 for _ in csv_rows(path, name)) - 1


def _indexes(header: list[str], columns: tuple[str, ...], name: str) -> list[int]:
    missing = [c for c in columns if c not in header]
    if missing:
        raise LoadError("KEY_COLUMN_MISSING", name)
    return [header.index(c) for c in columns]


def _choose_key(path: Path, name: str, spec: FileSpec) -> tuple[tuple[str, ...], str | None]:
    if not spec.fallback:
        return spec.key, None
    rows = csv_rows(path, name)
    idx = _indexes(next(rows), spec.key, name)
    seen = filled = 0
    for row in rows:
        seen += 1
        filled += all(row[i].strip() for i in idx)
    return (spec.key, None) if filled == seen else (spec.fallback, APPOINTMENT_NOTE)   # an empty file keeps the preferred key


@contextlib.contextmanager
def open_manifest(path: Path) -> Iterator[tuple[ManifestKey, Iterator[tuple[str, str]]]]:
    """A manifest's ManifestKey (its #key= and optional #volatile= lines) and its (key_hash, row_hash) lines in file (= key)
    order, streamed."""
    with gzip.open(path, "rt", encoding="ascii", newline="") as fh:
        first = fh.readline().rstrip("\n")
        if not first.startswith(MANIFEST_KEY_PREFIX):
            raise LoadError("MANIFEST_KEY_MISSING", path.name)
        columns = tuple(json.loads(first[len(MANIFEST_KEY_PREFIX):]))
        second = fh.readline().rstrip("\n")
        volatile: tuple[str, ...] = ()
        pending: list[str] = []
        if second.startswith(MANIFEST_VOLATILE_PREFIX):
            volatile = tuple(json.loads(second[len(MANIFEST_VOLATILE_PREFIX):]))
        elif second:
            pending.append(second)
        lines = itertools.chain(pending, (line.rstrip("\n") for line in fh))
        yield ManifestKey(columns, volatile), (tuple(line.split(",", 1)) for line in lines)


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


def digested_rows(path: Path, name: str, key: tuple[str, ...], volatile: tuple[str, ...] = ()
                  ) -> tuple[list[str], Iterator[tuple[list[str], bytes]]]:
    """The header and, streamed, every data row with its 64-byte record (key digest + row digest without the volatile
    columns) - the same digests as the manifest's, so a row can be selected by its (key_hash, row_hash)."""
    rows = csv_rows(path, name)
    try:
        header = next(rows)
        idx = _indexes(header, key, name)
        if any(c not in header for c in volatile):
            raise LoadError("VOLATILE_COLUMN_MISSING", name)
        stable = [i for i, c in enumerate(header) if c not in volatile]
    except BaseException:
        rows.close()
        raise

    def records() -> Iterator[tuple[list[str], bytes]]:
        try:
            for row in rows:
                yield row, _digest([list(key), [row[i] for i in idx]]) + _digest([row[i] for i in stable])
        finally:
            rows.close()

    return header, records()


def write_manifest(path: Path, key: ManifestKey, lines: Iterable[tuple[str, str]]) -> tuple[int, int]:
    """A manifest from (key_hash, row_hash) lines already sorted by key: its #key= (and #volatile=) lines, then one line
    each (gzip mtime 0). Returns (lines written, lines whose key equals the previous one)."""
    written = duplicates = 0
    previous = None
    with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
            io.TextIOWrapper(gz, encoding="ascii", newline="\n") as out:
        out.write(f"{MANIFEST_KEY_PREFIX}{json.dumps(list(key.columns), ensure_ascii=True)}\n")
        if key.volatile:
            out.write(f"{MANIFEST_VOLATILE_PREFIX}{json.dumps(list(key.volatile), ensure_ascii=True)}\n")
        for key_hash, row_hash in lines:
            written += 1
            duplicates += key_hash == previous
            previous = key_hash
            out.write(f"{key_hash},{row_hash}\n")
    return written, duplicates


def hash_csv(path: Path, name: str, spec: FileSpec, manifest: Path, tmp: Path, chunk: int = SORT_CHUNK) -> HashStats:
    """Streams the CSV once (twice when the key has a fallback), writes the gzip manifest (its #key= line, then the sorted
    lines; mtime 0: the same file gives the same bytes) and returns the counts. An appointment file (a spec with a
    fallback) carries APPOINTMENT_NOTE when its key is the composite or not unique. Sort runs live in a private folder
    under tmp, removed on return."""
    key, note = _choose_key(path, name, spec)
    _header, rows = digested_rows(path, name, key, spec.volatile)
    counted = [0]

    def records() -> Iterator[bytes]:
        for _row, record in rows:
            counted[0] += 1
            yield record

    with tempfile.TemporaryDirectory(dir=tmp) as runs:
        lines = ((r[:32].hex(), r[32:].hex()) for r in _sorted(records(), Path(runs), chunk))
        written, duplicates = write_manifest(manifest, ManifestKey(key, spec.volatile), lines)
    if spec.fallback and duplicates:
        note = APPOINTMENT_NOTE
    return HashStats(counted[0], written, written - duplicates, duplicates, key, note)
