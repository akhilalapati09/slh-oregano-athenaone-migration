"""The Phase 1 load builder: turns a finished migration run into athena import files under <client>/athena-loads/<load_id>/,
waiting for the operator's approve-load. Nothing here reaches athena.

    load = build_full_load(ctx, run)      # run.load_id and run.etl_run set -> Load(status="awaiting_approval")

Inputs -> outputs (every file streamed S3 -> temp file -> S3, one file at a time; temp files removed on return):
    <client>/extracts/run_<N>/<name>.csv       -> <name>.csv                  the ETL export of the operator's ETL run N
    batches' ehr/EHR_Sxx_<query>.csv.gz        -> clinical/EHR_Sxx_<query>.csv  concatenated in batch order, one header
    batches' attachments/attachments.csv.gz    -> documents.csv               uploaded rows only, without status/reason
plus the operator artefacts (never copied to approved/): _hashes/<name>.csv.gz (row_hash.hash_csv) and reconciliation.json
(counts, keys and codes only). Clinical rows and documents of a patient the ETL excluded (not in demographicsmatch:
not included, obsolete, merged) are not delivered, only counted (`excluded`). Athena files go through an AthenaSink
(Strategy: FileSink now). Idempotent: a re-run after a
crash rewrites the same keys under the same load id and ends in the same state; an approved load is never rebuilt.

Population check: the run's PM PatientIds (the control patients.csv.gz, held in memory, never logged) against the patient
key of demographicsmatch, patientinsurance and clientrecordnumber (in_run / not_in_run), and every run patient counted
exported (in demographicsmatch) or excluded (no PatientId / not included / dropped by an ETL rule): an ETL run of the wrong
source database or an older run is not `balanced`.

Errors: LoadError(code, file name) for every data fault (EXPORT_FILE_MISSING, OBJECT_MISSING, GZIP_CORRUPT, CSV_PARSE,
CSV_ENCODING, ...); AWS / network errors other than a missing object propagate for the building stage to classify. Logs
carry ids, counts and codes only."""
from __future__ import annotations

import contextlib
import csv
import gzip
import json
import re
import tempfile
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.controller.controlfiles import RUN_BATCH, PatientListError, PatientRow, parse_patients
from oregon_sync.controller.items import LOAD_COUNT_FIELDS, Batch, Load, Run
from oregon_sync.controller.planner import batch_order
from oregon_sync.controller.row_hash import (
    ATHENA_FILES, CSV_ENCODING, LoadError, count_rows, csv_records, csv_rows, hash_csv,
)

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore
    from oregon_sync.controller.stages import StageContext

__all__ = ["AthenaSink", "FileSink", "LoadError", "build_full_load", "export_prefix", "load_prefix"]

LOADS_DIR = "athena-loads"
HASHES_DIR = "_hashes"                  # operator artefacts in the load folder: never copied to approved/
RECONCILIATION = "reconciliation.json"
EXPORT_CHECK_FILE = "demographicsmatch.csv"   # etl-done: proof that the ETL run's export reached S3
PM_FILES = ("demographicsmatch", "patientinsurance", "appointment_future", "appointment_history", "encounter_history",
            "clientrecordnumber", "provider_worksheet")
LOOKUP_SEGMENTS = ("EHR_S05_vitals_B", "EHR_S06_social_history_B")   # no patient id: identical per batch
CLINICAL_DIR = "clinical"
DOCUMENTS = "documents"
ATTACHMENT_STATUS, ATTACHMENT_REASON, UPLOADED = "status", "reason", "uploaded"
PATIENT_LIST = "patients.csv.gz"
PATIENT_KEYS = {"demographicsmatch": "Client Record Number 1", "patientinsurance": "Client Record Number 1",
                "clientrecordnumber": "Client Record Number"}   # the PM PatientId column of each patient file
DEMOGRAPHICS_CATEGORY, CRN_CATEGORY = "Record Number Category 1", "Record Number Category"
EHR_PATIENT, DOCUMENT_PATIENT = "Client Record Number 1", "PM_PATIENT_ID"   # the PM patient of a clinical / document row
MISSING_CODES = ("NoSuchKey", "404", "NotFound")
_LOAD_ID = re.compile(r"L[0-9]{3,}")
_CODE = re.compile(r"[A-Za-z_]{1,40}")


def export_prefix(client: str, etl_run: int) -> str:
    """Where etl/run_etl.py step 55_export puts ETL run N's athena files."""
    return f"{client}/extracts/run_{etl_run}/"


def load_prefix(client: str, load_id: str) -> str:
    if not _LOAD_ID.fullmatch(load_id):
        raise ValueError("invalid load id")
    return f"{client}/{LOADS_DIR}/{load_id}/"


# ---- sink -----------------------------------------------------------------------------------------------------------------

class AthenaSink(Protocol):
    def deliver(self, load_id: str, files: dict[str, Path]) -> None: ...


class FileSink:
    """Writes files to <client>/athena-loads/<load_id>/<name>. A name is '/'-separated id components (keys.is_id) and may
    not start with approved/ (approve-load's folder); every name is checked before anything is uploaded."""

    def __init__(self, objects: ObjectStore, client: str):
        self._objects, self._client = objects, client

    def deliver(self, load_id: str, files: dict[str, Path]) -> None:
        prefix = load_prefix(self._client, load_id)
        for name in files:
            parts = name.split("/")
            if not all(keys.is_id(p) for p in parts) or parts[0] == "approved":
                raise LoadError("BAD_FILE_NAME")
        for name, path in files.items():
            self._objects.upload(path, prefix + name)


# ---- streaming helpers ------------------------------------------------------------------------------------------------------

class _Counted:
    """Counts the rows read from a source while they pass to the writer (the 'rows in' of the reconciliation)."""

    def __init__(self, rows: Iterable[list[str]]):
        self._rows, self.n = rows, 0

    def __iter__(self) -> Iterator[list[str]]:
        for row in self._rows:
            self.n += 1
            yield row


def _write_rows(writer, rows: Iterable[list[str]]) -> None:
    writer.writerows(rows)


def _missing(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code", "") in MISSING_CODES


def download(objects: ObjectStore, key: str, path: Path, name: str) -> None:
    try:
        objects.download(key, path)
    except ClientError as exc:
        if _missing(exc):
            raise LoadError("OBJECT_MISSING", name) from None
        raise


def _gunzipped(records: Iterator[list[str]], name: str) -> Iterator[list[str]]:
    try:
        yield from records
    except (gzip.BadGzipFile, EOFError, zlib.error):
        raise LoadError("GZIP_CORRUPT", name) from None


@contextlib.contextmanager
def _part(objects: ObjectStore, key: str, tmp: Path, name: str) -> Iterator[tuple[list[str], Iterator[list[str]]]]:
    """One batch file (gzip CSV) downloaded to tmp: (header, rows); the local copy is removed on exit."""
    local = tmp / "part.csv.gz"
    try:
        download(objects, key, local, name)
        with gzip.open(local, "rt", encoding=CSV_ENCODING, newline="") as fh:
            records = _gunzipped(csv_records(fh, name), name)
            header = next(records)
            yield header, records
    finally:
        local.unlink(missing_ok=True)


def csv_out(path: Path):
    return open(path, "w", encoding="utf-8", newline="")


def csv_writer(fh):
    return csv.writer(fh, lineterminator="\r\n")   # the ETL export's dialect (etl/run_etl.py TO_CSV)


def patient_id(value: str) -> str:
    """The one normalisation of a PM PatientId compared across files (export, clinical, documents): surrounding blanks."""
    return value.strip()


@dataclass
class Excluded:
    """Rows of patients the ETL excluded (not in demographicsmatch): never delivered, only counted."""
    rows: int = 0
    patients: set[str] = field(default_factory=set)   # their PM PatientIds, in memory only (never logged or written)


def _kept(rows: Iterable[list[str]], column: int | None, keep: set[str] | None, excluded: Excluded) -> Iterator[list[str]]:
    for row in rows:
        if keep is not None and column is not None and len(row) > column and patient_id(row[column]) not in keep:
            excluded.rows += 1
            excluded.patients.add(row[column])
        else:
            yield row


def concat_parts(objects: ObjectStore, sources: list[str], out: Path, tmp: Path, name: str,
                 keep: set[str] | None = None) -> tuple[int, Excluded]:
    """The batches' files of one EHR output, header once (every later header must be identical), without the rows whose
    PM patient (Client Record Number 1) is not in `keep`; returns (rows in, the excluded rows)."""
    header: list[str] | None = None
    rows_in = 0
    excluded = Excluded()
    with csv_out(out) as fh:
        writer = csv_writer(fh)
        for key in sources:
            with _part(objects, key, tmp, name) as (part_header, rows):
                if header is None:
                    header = part_header
                    writer.writerow(header)
                elif part_header != header:
                    raise LoadError("EHR_HEADER_MISMATCH", name)
                column = header.index(EHR_PATIENT) if EHR_PATIENT in header else None
                counted = _Counted(rows)
                _write_rows(writer, _kept(counted, column, keep, excluded))
                rows_in += counted.n
    return rows_in, excluded


def column_values(path: Path, name: str, column: str) -> set[str]:
    """The distinct values of one column (the PM PatientIds of demographicsmatch), streamed; held in memory only."""
    rows = csv_rows(path, name)
    try:
        header = next(rows)
        if column not in header:
            raise LoadError("KEY_COLUMN_MISSING", name)
        index = header.index(column)
        return {patient_id(row[index]) for row in rows}
    finally:
        rows.close()


def _code(value: str) -> str:
    return value if _CODE.fullmatch(value) else "OTHER"


@dataclass
class _DocumentCounts:
    rows_in: int = 0
    uploaded: int = 0
    other: Counter[str] = field(default_factory=Counter)   # rows not uploaded, by status/reason code
    excluded: Excluded = field(default_factory=Excluded)   # rows of patients the ETL excluded


def _uploaded(rows: Iterable[list[str]], header: list[str], counts: _DocumentCounts,
              patients: set[str] | None) -> Iterator[list[str]]:
    """The uploaded rows of patients in `patients` without status/reason; every row counted."""
    status, reason = header.index(ATTACHMENT_STATUS), header.index(ATTACHMENT_REASON)
    keep = [i for i in range(len(header)) if i not in (status, reason)]
    patient = header.index(DOCUMENT_PATIENT) if DOCUMENT_PATIENT in header else None
    for row in rows:
        counts.rows_in += 1
        if len(row) != len(header):
            raise LoadError("CSV_ROW_WIDTH", DOCUMENTS)
        if patients is not None and patient is not None and patient_id(row[patient]) not in patients:
            counts.excluded.rows += 1
            counts.excluded.patients.add(row[patient])
        elif row[status] == UPLOADED:
            counts.uploaded += 1
            yield [row[i] for i in keep]
        else:
            counts.other[f"{_code(row[status])}/{_code(row[reason])}"] += 1


def documents_file(objects: ObjectStore, sources: list[str], out: Path, tmp: Path,
                   keep: set[str] | None = None) -> _DocumentCounts:
    """The attachments metadata of every batch, uploaded rows of patients in `keep` only, without status/reason (identical
    headers required)."""
    header: list[str] | None = None
    counts = _DocumentCounts()
    with csv_out(out) as fh:
        writer = csv_writer(fh)
        for key in sources:
            with _part(objects, key, tmp, DOCUMENTS) as (part_header, rows):
                if header is None:
                    if not {ATTACHMENT_STATUS, ATTACHMENT_REASON} <= set(part_header):
                        raise LoadError("ATTACHMENT_COLUMNS_MISSING", DOCUMENTS)
                    header = part_header
                    writer.writerow([c for c in header if c not in (ATTACHMENT_STATUS, ATTACHMENT_REASON)])
                elif part_header != header:
                    raise LoadError("ATTACHMENT_HEADER_MISMATCH", DOCUMENTS)
                _write_rows(writer, _uploaded(rows, header, counts, keep))
    return counts


def ehr_sources(objects: ObjectStore, client: str, run_id: str, batches: list[Batch]) -> dict[str, list[str]]:
    """EHR output name -> its batch files in batch order (a lookup output: the lowest batch's only)."""
    sources: dict[str, list[str]] = {}
    for batch in batches:
        prefix = keys.batch_prefix(client, run_id, batch.batch_id) + "ehr/"
        for key in objects.keys(prefix):
            segment = key[len(prefix):].removesuffix(".csv.gz")
            if not segment.startswith("EHR_") or segment not in ATHENA_FILES:
                raise LoadError("EHR_SEGMENT_UNKNOWN", segment if keys.is_id(segment) else "")
            if segment not in LOOKUP_SEGMENTS or segment not in sources:
                sources.setdefault(segment, []).append(key)
    return dict(sorted(sources.items()))


def attachment_sources(objects: ObjectStore, client: str, run_id: str, batches: list[Batch]) -> list[str]:
    found = []
    for batch in batches:
        key = keys.part_key(client, run_id, batch.batch_id, "attachments", "attachments.csv.gz")
        if key in objects.keys(key):
            found.append(key)
    return found


# ---- the run's population ---------------------------------------------------------------------------------------------------

def _patient_list(objects: ObjectStore, client: str, run_id: str) -> dict[int, PatientRow]:
    key = keys.part_key(client, run_id, RUN_BATCH, "control", PATIENT_LIST)
    try:
        return {r.patient_profile_id: r for r in parse_patients(objects.read(key))}
    except ClientError as exc:
        if _missing(exc):
            raise LoadError("OBJECT_MISSING", PATIENT_LIST) from None
        raise
    except PatientListError:
        raise LoadError("PATIENT_LIST_INVALID", PATIENT_LIST) from None


class _Population:
    """Who the load is for: the run's patients (every batch profile) and their PM PatientIds; scan() counts a patient file's
    patient keys in / not in the run (clientrecordnumber: only rows of demographicsmatch's record category - the others,
    e.g. the EHR MRN rows, are counted as other_category)."""

    def __init__(self, listed: dict[int, PatientRow], profiles: list[int]):
        self.listed, self.profiles = listed, profiles
        self.run_ids = {patient_id(r.patient_id) for p in profiles if (r := listed.get(p)) and patient_id(r.patient_id)}
        self.exported: set[str] = set()
        self.categories: set[str] = set()
        self.files: dict[str, dict[str, int]] = {}

    def scan(self, name: str, path: Path) -> None:
        crn = name == "clientrecordnumber"
        rows = csv_rows(path, name)
        try:
            self._scan(name, crn, rows)
        finally:
            rows.close()   # the file is closed before the load folder is removed, also on a refusal

    def _scan(self, name: str, crn: bool, rows: Iterator[list[str]]) -> None:
        header = next(rows)
        category_column = CRN_CATEGORY if crn else DEMOGRAPHICS_CATEGORY
        if PATIENT_KEYS[name] not in header or (name != "patientinsurance" and category_column not in header):
            raise LoadError("KEY_COLUMN_MISSING", name)   # demographicsmatch's category drives the clientrecordnumber check
        key = header.index(PATIENT_KEYS[name])
        category = header.index(category_column) if category_column in header else None
        counts = {"in_run": 0, "not_in_run": 0} | ({"other_category": 0} if crn else {})
        for row in rows:
            if crn and row[category] not in self.categories:
                counts["other_category"] += 1
                continue
            if name == "demographicsmatch" and category is not None:
                self.categories.add(row[category])
            value = patient_id(row[key])
            if value in self.run_ids:
                counts["in_run"] += 1
                if name == "demographicsmatch":
                    self.exported.add(value)
            else:
                counts["not_in_run"] += 1
        self.files[f"{name}.csv"] = counts

    def summary(self) -> dict:
        by = {"no_patient_id": 0, "not_included": 0, "dropped_by_etl": 0}
        exported = unlisted = 0
        for profile in self.profiles:
            row = self.listed.get(profile)
            pid = patient_id(row.patient_id) if row else ""
            if row is None:
                unlisted += 1
            elif pid and pid in self.exported:
                exported += 1
            else:
                by["no_patient_id" if not pid else "not_included" if not row.included else "dropped_by_etl"] += 1
        return {"files": self.files, "patients": len(self.profiles), "exported": exported, "excluded": sum(by.values()),
                "excluded_by": by, "unlisted": unlisted}


# ---- the builder ------------------------------------------------------------------------------------------------------------

class _Load:
    """One load being written: each finished file is hashed (when its FileSpec says so), its manifest and the file
    delivered, and the local copies removed; files / entries collect the rows and the reconciliation per file."""

    def __init__(self, ctx: StageContext, load_id: str, sink: AthenaSink, tmp: Path):
        self.ctx, self.load_id, self.sink, self.tmp = ctx, load_id, sink, tmp
        self.artefacts = FileSink(ctx.objects, ctx.client)
        self.files: dict[str, int] = {}
        self.entries: dict[str, dict] = {}

    def finish(self, name: str, spec_name: str, path: Path) -> int:
        spec = ATHENA_FILES[spec_name]
        manifest = self.tmp / "manifest.csv.gz"
        try:
            if spec.hashed:
                stats = hash_csv(path, spec_name, spec, manifest, self.tmp)
                entry = {"rows": stats.rows, "manifest_rows": stats.manifest_rows, "distinct_keys": stats.distinct_keys,
                         "duplicate_keys": stats.duplicate_keys, "key": list(stats.key)}
                if stats.note:
                    entry["note"] = stats.note
                self.artefacts.deliver(self.load_id, {f"{HASHES_DIR}/{spec_name}.csv.gz": manifest})
            else:
                entry = {"rows": count_rows(path, spec_name), "hashed": False}
            self.sink.deliver(self.load_id, {name: path})
        finally:
            path.unlink(missing_ok=True)
            manifest.unlink(missing_ok=True)
        self.files[name], self.entries[name] = entry["rows"], entry
        return entry["rows"]


def staging_totals(batches: list[Batch]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for batch in batches:
        for table, counts in batch.load_counts.items():
            total = totals.setdefault(table, dict.fromkeys(LOAD_COUNT_FIELDS, 0))
            for name in LOAD_COUNT_FIELDS:
                total[name] += counts[name]
    return dict(sorted(totals.items()))


def _balanced(recon: dict) -> bool:
    files = all(e["rows"] == e.get("manifest_rows", e["rows"]) for e in recon["files"].values())
    clinical = all(c["rows_in"] == c["rows_out"] + c["excluded_rows"] for c in recon["clinical"].values())
    docs = recon["documents"]
    documents = (docs["rows_in"] == docs["uploaded"] + sum(docs["not_uploaded"].values()) + docs["excluded_rows"]
                 and docs["uploaded"] == docs["rows_out"])
    staging = all(t["landed"] == t["loaded"] for t in recon["staging"].values())
    people = recon["population"]
    population = (all(f["not_in_run"] == 0 for f in people["files"].values())
                  and people["exported"] + people["excluded"] == people["patients"] and people["exported"] > 0)
    return files and clinical and documents and staging and population


def build_full_load(ctx: StageContext, run: Run, sink: AthenaSink | None = None) -> Load:
    """Builds load run.load_id from ETL run run.etl_run and the run's batch files (see the module docstring), then stores
    the Load item (awaiting_approval, files = name -> rows; conditional put). Every expected export file is checked before
    anything is written (EXPORT_FILE_MISSING)."""
    if run.load_id is None or run.etl_run is None:
        raise LoadError("RUN_NOT_READY")
    existing = ctx.state.get_load(run.load_id)
    if existing is not None and existing.status != "awaiting_approval":
        return existing
    export = export_prefix(ctx.client, run.etl_run)
    present = set(ctx.objects.keys(export))
    for name in PM_FILES:
        if f"{export}{name}.csv" not in present:
            raise LoadError("EXPORT_FILE_MISSING", f"{name}.csv")
    batches = sorted(ctx.state.batches(run.run_id), key=lambda b: batch_order(b.batch_id))
    population = _Population(_patient_list(ctx.objects, ctx.client, run.run_id),
                             [p for b in batches for p in b.patient_profile_ids])
    clinical: dict[str, dict[str, int]] = {}
    excluded = Excluded()
    with tempfile.TemporaryDirectory(prefix="oregon-load-") as folder:
        tmp = Path(folder)
        load = _Load(ctx, run.load_id, sink or FileSink(ctx.objects, ctx.client), tmp)
        for name in PM_FILES:
            download(ctx.objects, f"{export}{name}.csv", tmp / f"{name}.csv", f"{name}.csv")
            if name in PATIENT_KEYS:
                population.scan(name, tmp / f"{name}.csv")
            load.finish(f"{name}.csv", name, tmp / f"{name}.csv")
        for segment, sources in ehr_sources(ctx.objects, ctx.client, run.run_id, batches).items():
            rows_in, dropped = concat_parts(ctx.objects, sources, tmp / f"{segment}.csv", tmp, segment, population.exported)
            excluded.rows += dropped.rows
            excluded.patients |= dropped.patients
            rows_out = load.finish(f"{CLINICAL_DIR}/{segment}.csv", segment, tmp / f"{segment}.csv")
            clinical[segment] = {"rows_in": rows_in, "rows_out": rows_out, "batches": len(sources),
                                 "excluded_rows": dropped.rows}
        documents = {"rows_in": 0, "uploaded": 0, "rows_out": 0, "excluded_rows": 0, "not_uploaded": {}}
        attachments = attachment_sources(ctx.objects, ctx.client, run.run_id, batches)
        if attachments:
            counts = documents_file(ctx.objects, attachments, tmp / f"{DOCUMENTS}.csv", tmp, population.exported)
            excluded.patients |= counts.excluded.patients
            rows_out = load.finish(f"{DOCUMENTS}.csv", DOCUMENTS, tmp / f"{DOCUMENTS}.csv")
            documents = {"rows_in": counts.rows_in, "uploaded": counts.uploaded, "rows_out": rows_out,
                         "excluded_rows": counts.excluded.rows,
                         "not_uploaded": dict(sorted(counts.other.items()))}
        recon = {"load_id": run.load_id, "run_id": run.run_id, "etl_run": run.etl_run, "batches": len(batches),
                 "patients": sum(len(b.patient_profile_ids) for b in batches), "files": load.entries, "clinical": clinical,
                 "documents": documents, "staging": staging_totals(batches), "population": population.summary(),
                 "excluded": {"excluded_patients": len(excluded.patients), "excluded_clinical_rows": excluded.rows,
                              "excluded_document_rows": documents["excluded_rows"]}}
        recon["balanced"] = _balanced(recon)
        report = tmp / RECONCILIATION
        report.write_text(json.dumps(recon, indent=1, sort_keys=True), encoding="utf-8")
        load.artefacts.deliver(run.load_id, {RECONCILIATION: report})
    hashed = {name: entry for name, entry in load.entries.items() if "key" in entry}
    built = Load(run.load_id, "awaiting_approval", load.files, None, None, 0 if existing is None else existing.version + 1,
                 run.run_id, {name: tuple(e["key"]) for name, e in hashed.items()},
                 {name: e["duplicate_keys"] for name, e in hashed.items()}, recon["balanced"])
    ctx.state.put_load(built, None if existing is None else existing.version)
    ctx.log.info("load_built run=%s load=%s etl_run=%d files=%d rows=%d balanced=%s", run.run_id, run.load_id, run.etl_run,
                 len(load.files), sum(load.files.values()), recon["balanced"])
    return built
