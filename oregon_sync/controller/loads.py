"""The Phase 1 load builder: turns a finished migration run into athena import files under <client>/athena-loads/<load_id>/,
waiting for the operator's approve-load. Nothing here reaches athena.

    load = build_full_load(ctx, run)      # run.load_id and run.etl_run set -> Load(status="awaiting_approval")

Inputs -> outputs (every file streamed S3 -> temp file -> S3, one file at a time; temp files removed on return):
    <client>/extracts/run_<N>/<name>.csv       -> <name>.csv                  the ETL export of the operator's ETL run N
    batches' ehr/EHR_Sxx_<query>.csv.gz        -> clinical/EHR_Sxx_<query>.csv  concatenated in batch order, one header
    batches' attachments/attachments.csv.gz    -> documents.csv               uploaded rows only, without status/reason
plus the operator artefacts (never copied to approved/): _hashes/<name>.csv.gz (row_hash.hash_csv) and reconciliation.json
(counts, keys and codes only). Athena files go through an AthenaSink (Strategy: FileSink now). Idempotent: a re-run after a
crash rewrites the same keys under the same load id and ends in the same state; an approved load is never rebuilt. Errors
are LoadError(code, file name); logs carry ids, counts and codes only."""
from __future__ import annotations

import contextlib
import csv
import gzip
import json
import re
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from oregon_sync.common import keys
from oregon_sync.controller.items import LOAD_COUNT_FIELDS, Batch, Load, Run
from oregon_sync.controller.planner import _order as batch_order  # the planner's batch order (B9999 before B10000)
from oregon_sync.controller.row_hash import ATHENA_FILES, CSV_ENCODING, LoadError, count_rows, hash_csv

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


@contextlib.contextmanager
def _part(objects: ObjectStore, key: str, tmp: Path, name: str) -> Iterator[tuple[list[str], Iterator[list[str]]]]:
    """One batch file (gzip CSV) downloaded to tmp: (header, rows); the local copy is removed on exit."""
    local = tmp / "part.csv.gz"
    try:
        objects.download(key, local)
        with gzip.open(local, "rt", encoding=CSV_ENCODING, newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                raise LoadError("CSV_HEADER_MISSING", name)
            yield header, reader
    finally:
        local.unlink(missing_ok=True)


def _csv_out(path: Path):
    return open(path, "w", encoding="utf-8", newline="")


def _writer(fh):
    return csv.writer(fh, lineterminator="\r\n")   # the ETL export's dialect (etl/run_etl.py TO_CSV)


def _concat(objects: ObjectStore, sources: list[str], out: Path, tmp: Path, name: str) -> int:
    """The batches' files of one EHR output, header once (every later header must be identical); returns rows in."""
    header: list[str] | None = None
    rows_in = 0
    with _csv_out(out) as fh:
        writer = _writer(fh)
        for key in sources:
            with _part(objects, key, tmp, name) as (part_header, rows):
                if header is None:
                    header = part_header
                    writer.writerow(header)
                elif part_header != header:
                    raise LoadError("EHR_HEADER_MISMATCH", name)
                counted = _Counted(rows)
                _write_rows(writer, counted)
                rows_in += counted.n
    return rows_in


def _code(value: str) -> str:
    return value if _CODE.fullmatch(value) else "OTHER"


@dataclass
class _DocumentCounts:
    rows_in: int = 0
    uploaded: int = 0
    other: Counter[str] = field(default_factory=Counter)   # rows not uploaded, by status/reason code


def _uploaded(rows: Iterable[list[str]], header: list[str], counts: _DocumentCounts) -> Iterator[list[str]]:
    """The uploaded rows without status/reason; every row counted."""
    status, reason = header.index(ATTACHMENT_STATUS), header.index(ATTACHMENT_REASON)
    keep = [i for i in range(len(header)) if i not in (status, reason)]
    for row in rows:
        counts.rows_in += 1
        if len(row) != len(header):
            raise LoadError("CSV_ROW_WIDTH", DOCUMENTS)
        if row[status] == UPLOADED:
            counts.uploaded += 1
            yield [row[i] for i in keep]
        else:
            counts.other[f"{_code(row[status])}/{_code(row[reason])}"] += 1


def _documents(objects: ObjectStore, sources: list[str], out: Path, tmp: Path) -> _DocumentCounts:
    """The attachments metadata of every batch, uploaded rows only, without status/reason (identical headers required)."""
    header: list[str] | None = None
    counts = _DocumentCounts()
    with _csv_out(out) as fh:
        writer = _writer(fh)
        for key in sources:
            with _part(objects, key, tmp, DOCUMENTS) as (part_header, rows):
                if header is None:
                    if not {ATTACHMENT_STATUS, ATTACHMENT_REASON} <= set(part_header):
                        raise LoadError("ATTACHMENT_COLUMNS_MISSING", DOCUMENTS)
                    header = part_header
                    writer.writerow([c for c in header if c not in (ATTACHMENT_STATUS, ATTACHMENT_REASON)])
                elif part_header != header:
                    raise LoadError("ATTACHMENT_HEADER_MISMATCH", DOCUMENTS)
                _write_rows(writer, _uploaded(rows, header, counts))
    return counts


def _ehr_sources(objects: ObjectStore, client: str, run_id: str, batches: list[Batch]) -> dict[str, list[str]]:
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


def _attachment_sources(objects: ObjectStore, client: str, run_id: str, batches: list[Batch]) -> list[str]:
    found = []
    for batch in batches:
        key = keys.part_key(client, run_id, batch.batch_id, "attachments", "attachments.csv.gz")
        if key in objects.keys(key):
            found.append(key)
    return found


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


def _staging(batches: list[Batch]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for batch in batches:
        for table, counts in batch.load_counts.items():
            total = totals.setdefault(table, dict.fromkeys(LOAD_COUNT_FIELDS, 0))
            for name in LOAD_COUNT_FIELDS:
                total[name] += counts[name]
    return dict(sorted(totals.items()))


def _balanced(recon: dict) -> bool:
    files = all(e["rows"] == e.get("manifest_rows", e["rows"]) for e in recon["files"].values())
    clinical = all(c["rows_in"] == c["rows_out"] for c in recon["clinical"].values())
    docs = recon["documents"]
    documents = (docs["rows_in"] == docs["uploaded"] + sum(docs["not_uploaded"].values())
                 and docs["uploaded"] == docs["rows_out"])
    staging = all(t["landed"] == t["loaded"] for t in recon["staging"].values())
    return files and clinical and documents and staging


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
    clinical: dict[str, dict[str, int]] = {}
    with tempfile.TemporaryDirectory(prefix="oregon-load-") as folder:
        tmp = Path(folder)
        load = _Load(ctx, run.load_id, sink or FileSink(ctx.objects, ctx.client), tmp)
        for name in PM_FILES:
            ctx.objects.download(f"{export}{name}.csv", tmp / f"{name}.csv")
            load.finish(f"{name}.csv", name, tmp / f"{name}.csv")
        for segment, sources in _ehr_sources(ctx.objects, ctx.client, run.run_id, batches).items():
            rows_in = _concat(ctx.objects, sources, tmp / f"{segment}.csv", tmp, segment)
            rows_out = load.finish(f"{CLINICAL_DIR}/{segment}.csv", segment, tmp / f"{segment}.csv")
            clinical[segment] = {"rows_in": rows_in, "rows_out": rows_out, "batches": len(sources)}
        documents = {"rows_in": 0, "uploaded": 0, "rows_out": 0, "not_uploaded": {}}
        attachments = _attachment_sources(ctx.objects, ctx.client, run.run_id, batches)
        if attachments:
            counts = _documents(ctx.objects, attachments, tmp / f"{DOCUMENTS}.csv", tmp)
            rows_out = load.finish(f"{DOCUMENTS}.csv", DOCUMENTS, tmp / f"{DOCUMENTS}.csv")
            documents = {"rows_in": counts.rows_in, "uploaded": counts.uploaded, "rows_out": rows_out,
                         "not_uploaded": dict(sorted(counts.other.items()))}
        recon = {"load_id": run.load_id, "run_id": run.run_id, "etl_run": run.etl_run, "batches": len(batches),
                 "patients": sum(len(b.patient_profile_ids) for b in batches), "files": load.entries, "clinical": clinical,
                 "documents": documents, "staging": _staging(batches)}
        recon["balanced"] = _balanced(recon)
        report = tmp / RECONCILIATION
        report.write_text(json.dumps(recon, indent=1, sort_keys=True), encoding="utf-8")
        load.artefacts.deliver(run.load_id, {RECONCILIATION: report})
    built = Load(run.load_id, "awaiting_approval", load.files, None, None, 0 if existing is None else existing.version + 1)
    ctx.state.put_load(built, None if existing is None else existing.version)
    ctx.log.info("load_built run=%s load=%s etl_run=%d files=%d rows=%d balanced=%s", run.run_id, run.load_id, run.etl_run,
                 len(load.files), sum(load.files.values()), recon["balanced"])
    return built
