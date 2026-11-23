"""The Phase 2 delta load builder: only the rows that are new or changed since the baseline load (the last_load mark - the
last approved or empty load), under <client>/athena-loads/<load_id>/, waiting for approve-load. Nothing reaches athena.

    load = build_delta_load(ctx, run)     # run.phase == "delta", run.load_id and run.etl_run set; Load awaiting / empty

Per file, the current rows' (key_hash, row_hash) - row_hash manifests - are merge-joined as sorted streams with the
baseline load's manifest (never when the two #key= lines differ: `key changed since baseline`, not diffed, unbalanced):
    demographicsmatch, patientinsurance, encounter_history   new or changed rows sent; keys gone counted `removed`, not sent
    clientrecordnumber                                         new keys only (athena imports it as insert, no update)
    appointment_future + appointment_history                   diffed JOINTLY (a row moving from future to history as time
        passes is unchanged); new / changed rows go to the file they are in now; a key in the baseline (either file) and in
        neither current file is a deleted appointment: its baseline row, read back by digest, goes to appointment_cancel.csv
        with Appointment Cancel Reason = 'deleted in source' - never silently dropped. Not diffed at all (`appointments: not
        diffed - unsafe key`, unbalanced) when either load's appointment key is the composite fallback or not unique.
    clinical/<EHR output>, documents                           this run's rows (touched patients only) whose digest pair is
        not in the baseline manifest, of patients still in demographicsmatch (an excluded patient's rows are only
        counted, `excluded`). LIMITATION: deleted clinical entries are not detected - the run does not say which
        baseline keys belonged to the touched patients (`clinical: additions and changes only`).
    provider_worksheet, EHR_S00 and the lookup outputs         not part of a delta.
The selected rows are read back from the current file by a second streaming pass (only the set of changed digests is held
in memory). Every load carries FULL-STATE manifests (_hashes/: the whole current export for the PM files; the baseline
merged with this run's rows for clinical files and documents - a key in this run replaces the baseline's) and _state/
copies of the two appointment files (where the next delta reads a deleted appointment's row back), so it can be the next
baseline. Nothing to send (and no cancellation, no refused file): the load is `empty` and holds only those artefacts and
reconciliation.json. A rejected delta leaves the marks where they were: the next cycle diffs against the same baseline
and finds the same changes again. Idempotent like the full load. Errors are LoadError(code, file name); logs carry ids,
counts and codes only."""
from __future__ import annotations

import contextlib
import heapq
import json
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING

from oregon_sync.controller import loads
from oregon_sync.controller.items import Load, Run
from oregon_sync.controller.planner import batch_order
from oregon_sync.controller.row_hash import (
    APPOINTMENT_KEY, ATHENA_FILES, LoadError, ManifestKey, digested_rows, hash_csv, open_manifest, write_manifest,
)

if TYPE_CHECKING:
    from oregon_sync.controller.stages import StageContext

UPDATE_FILES = ("demographicsmatch", "patientinsurance", "encounter_history")
INSERT_FILES = ("clientrecordnumber",)
APPOINTMENT_FILES = ("appointment_future", "appointment_history")
DELTA_EXPORT = UPDATE_FILES + INSERT_FILES + APPOINTMENT_FILES
CANCEL = "appointment_cancel"
CANCEL_COLUMN, CANCEL_REASON = "Appointment Cancel Reason", "deleted in source"
STATE_DIR = "_state"
UNSAFE = ("appointments: not diffed - unsafe key (baseline carried forward; changes pending until Appointment Record "
          "Number 1 carries the PM appointment id in both the baseline and the current export)")
REPEATED = ("appointments: not diffed - repeated appointment id (baseline carried forward; changes pending until the "
            "repeated Appointment Record Number 1 is fixed at the source or the appointments are re-migrated)")
REPEATED_IN_BASELINE = ("appointments: not diffed - repeated appointment id in the baseline (carried into every later load; "
                        "a source fix cannot clear it - the appointments need a re-migration)")
KEY_CHANGED = "key changed since baseline"
NOTES = ("clientrecordnumber: import as insert (no update)", "clinical: additions and changes only",
         "provider_worksheet, EHR_S00 and lookup outputs: not part of a delta load")
Line = tuple[str, str]


# ---- pure merge-join of sorted manifest streams ----------------------------------------------------------------------------

def _groups(lines: Iterable[tuple[str, object]]) -> Iterator[tuple[str, list]]:
    for key_hash, items in groupby(lines, key=lambda line: line[0]):
        yield key_hash, [value for _, value in items]


def _join(current: Iterator[tuple[str, list]], baseline: Iterator[tuple[str, list]]
          ) -> Iterator[tuple[str, list | None, list | None]]:
    """(key_hash, current values or None, baseline values or None) in key order."""
    c, b = next(current, None), next(baseline, None)
    while c is not None or b is not None:
        if b is None or (c is not None and c[0] < b[0]):
            yield c[0], c[1], None
            c = next(current, None)
        elif c is None or b[0] < c[0]:
            yield b[0], None, b[1]
            b = next(baseline, None)
        else:
            yield c[0], c[1], b[1]
            c, b = next(current, None), next(baseline, None)


def _record(key_hash: str, row_hash: str) -> bytes:
    return bytes.fromhex(key_hash + row_hash)


@dataclass
class Counts:
    added: int = 0
    changed: int = 0
    removed: int = 0
    unchanged: int = 0
    send: set[bytes] = field(default_factory=set)

    def entry(self, key: tuple[str, ...], sent: int) -> dict:
        return {"added": self.added, "changed": self.changed, "removed": self.removed, "unchanged": self.unchanged,
                "to_send": len(self.send), "sent": sent, "key": list(key)}


def diff(current: Iterable[Line], baseline: Iterable[Line], insert_only: bool = False) -> Counts:
    """A PM file: new keys' rows (and, unless insert_only, the changed rows of a known key) are to be sent."""
    counts = Counts()
    for key_hash, now, before in _join(_groups(current), _groups(baseline)):
        if before is None:
            counts.added += 1
            counts.send |= {_record(key_hash, r) for r in now}
        elif now is None:
            counts.removed += 1
        elif sorted(now) == sorted(before):
            counts.unchanged += 1
        else:
            counts.changed += 1
            if not insert_only:
                counts.send |= {_record(key_hash, r) for r in now if r not in before}
    return counts


def merged_state(run: Iterable[Line], baseline: Iterable[Line], counts: Counts) -> Iterator[Line]:
    """Clinical / documents: the full-state manifest lines (a key in this run replaces the baseline's), counting this run's
    new and changed rows into `counts` as the stream is consumed."""
    for key_hash, now, before in _join(_groups(run), _groups(baseline)):
        if now is None:
            yield from ((key_hash, r) for r in before)
            continue
        if before is None:
            counts.added += 1
            counts.send |= {_record(key_hash, r) for r in now}
        elif sorted(now) == sorted(before):
            counts.unchanged += 1
        else:
            counts.changed += 1
            counts.send |= {_record(key_hash, r) for r in now if r not in before}
        yield from ((key_hash, r) for r in now)


@dataclass
class AppointmentDiff:
    added: int = 0
    changed: int = 0
    deleted: int = 0
    unchanged: int = 0
    send: dict[str, set[bytes]] = field(default_factory=lambda: {f: set() for f in APPOINTMENT_FILES})
    cancel: dict[str, set[bytes]] = field(default_factory=lambda: {f: set() for f in APPOINTMENT_FILES})


def diff_appointments(current: Iterable[tuple[str, tuple[str, str]]], baseline: Iterable[tuple[str, tuple[str, str]]]
                      ) -> AppointmentDiff:
    """Both appointment files at once, lines (key_hash, (row_hash, file)) in key order: a key in either current file is
    still there, wherever it moved; a baseline key in neither current file is a deleted appointment."""
    result = AppointmentDiff()
    for key_hash, now, before in _join(_groups(current), _groups(baseline)):
        if before is None:
            result.added += 1
            for row, file in now:
                result.send[file].add(_record(key_hash, row))
        elif now is None:
            result.deleted += 1
            for row, file in before:
                result.cancel[file].add(_record(key_hash, row))
        elif sorted(r for r, _ in now) == sorted(r for r, _ in before):
            result.unchanged += 1
        else:
            result.changed += 1
            known = {r for r, _ in before}
            for row, file in now:
                if row not in known:
                    result.send[file].add(_record(key_hash, row))
    return result


def _tagged(lines: Iterable[Line], file: str) -> Iterator[tuple[str, tuple[str, str]]]:
    return ((key_hash, (row_hash, file)) for key_hash, row_hash in lines)


# ---- the builder ----------------------------------------------------------------------------------------------------------

class _Delta:
    def __init__(self, ctx: StageContext, run: Run, baseline: Load, sink: loads.AthenaSink, tmp: Path):
        self.ctx, self.run, self.baseline, self.sink, self.tmp = ctx, run, baseline, sink, tmp
        self.artefacts = loads.FileSink(ctx.objects, ctx.client)
        self.base_prefix = loads.load_prefix(ctx.client, baseline.load_id)
        self.base_keys = set(ctx.objects.keys(self.base_prefix))
        self.files: dict[str, int] = {}
        self.keys: dict[str, tuple[str, ...]] = {}
        self.duplicates: dict[str, int] = {}
        self.refused = False     # a file refused for a changed key: the load is not balanced
        self.pending: str | None = None   # why appointments were not diffed (composite / [baseline_]duplicate_keys)

    def deliver(self, name: str, path: Path, rows: int) -> None:
        if rows:
            self.sink.deliver(self.run.load_id, {name: path})
            self.files[name] = rows

    def manifest(self, spec_name: str, file_name: str, path: Path, key: tuple[str, ...], duplicates: int) -> None:
        self.artefacts.deliver(self.run.load_id, {f"{loads.HASHES_DIR}/{spec_name}.csv.gz": path})
        self.keys[file_name], self.duplicates[file_name] = key, duplicates

    def baseline_manifest(self, spec_name: str) -> Path | None:
        key = f"{self.base_prefix}{loads.HASHES_DIR}/{spec_name}.csv.gz"
        if key not in self.base_keys:
            return None
        path = self.tmp / f"base-{spec_name}.csv.gz"
        loads.download(self.ctx.objects, key, path, spec_name)
        return path

    def current(self, spec_name: str, src: Path) -> tuple[Path, object]:
        path = self.tmp / f"cur-{spec_name}.csv.gz"
        return path, hash_csv(src, spec_name, ATHENA_FILES[spec_name], path, self.tmp)

    def select(self, src: Path, name: str, key: ManifestKey, wanted: set[bytes], out: Path) -> int:
        header, rows = digested_rows(src, name, key.columns, key.volatile)
        written = 0
        with loads.csv_out(out) as fh:
            writer = loads.csv_writer(fh)
            writer.writerow(header)
            for row, record in rows:
                if record in wanted:
                    writer.writerow(row)
                    written += 1
        return written

    def carry(self, spec_name: str, file_name: str, key: ManifestKey | None = None) -> None:
        """The baseline's manifest copied unchanged as this load's full state: a file not diffed in this cycle (or with no
        rows in it) contributes no current state, so its changes stay pending for a later cycle - deferred, not lost."""
        new_prefix = loads.load_prefix(self.ctx.client, self.run.load_id)
        self.ctx.objects.copy(f"{self.base_prefix}{loads.HASHES_DIR}/{spec_name}.csv.gz",
                              f"{new_prefix}{loads.HASHES_DIR}/{spec_name}.csv.gz")
        self.keys[file_name] = key.columns if key is not None else self.baseline.keys.get(file_name, ())
        self.duplicates[file_name] = self.baseline.duplicate_keys.get(file_name, 0)

    def carry_state(self, name: str) -> None:
        """An appointment file's state copy carried from the baseline (its _state copy, else its full data file)."""
        state = f"{self.base_prefix}{STATE_DIR}/{name}.csv"
        source = state if state in self.base_keys else f"{self.base_prefix}{name}.csv"
        self.ctx.objects.copy(source, f"{loads.load_prefix(self.ctx.client, self.run.load_id)}{STATE_DIR}/{name}.csv")

    # ---- PM files ----

    def pm_file(self, name: str, export: str) -> dict:
        src = self.tmp / f"{name}.csv"
        loads.download(self.ctx.objects, f"{export}{name}.csv", src, f"{name}.csv")
        manifest, stats = self.current(name, src)
        base = self.baseline_manifest(name)
        if base is None:
            raise LoadError("OBJECT_MISSING", f"{name}.csv.gz")
        with open_manifest(manifest) as (key, now), open_manifest(base) as (base_key, before):
            counts = diff(now, before, insert_only=name in INSERT_FILES) if key == base_key else None
        if counts is None:
            self.refused = True
            self.carry(name, f"{name}.csv", base_key)
            return {"note": KEY_CHANGED, "rows": stats.rows, "key": list(key.columns)}
        sent = self.select(src, name, key, counts.send, self.tmp / f"out-{name}.csv") if counts.send else 0
        self.deliver(f"{name}.csv", self.tmp / f"out-{name}.csv", sent)
        self.manifest(name, f"{name}.csv", manifest, key.columns, stats.duplicate_keys)
        return counts.entry(key.columns, sent)

    # ---- appointments ----

    def appointments(self, export: str) -> dict:
        """Both files as a unit. Their key kind - 'id' when every file with rows is keyed by Appointment Record Number 1,
        else 'composite' - must be the same in the baseline and now (else KEY_CHANGED: refused); a composite key or a
        repeated key (either load) is unsafe (UNSAFE: pending). Either way the baseline is carried forward."""
        sources, manifests, stats = {}, {}, {}
        for name in APPOINTMENT_FILES:
            sources[name] = self.tmp / f"{name}.csv"
            loads.download(self.ctx.objects, f"{export}{name}.csv", sources[name], f"{name}.csv")
            manifests[name], stats[name] = self.current(name, sources[name])
        bases = {name: self.baseline_manifest(name) for name in APPOINTMENT_FILES}
        if any(b is None for b in bases.values()):
            raise LoadError("OBJECT_MISSING", "appointment manifests")
        base_keys, base_rows = {}, {}
        for name in APPOINTMENT_FILES:
            with open_manifest(bases[name]) as (key, lines):
                base_keys[name], base_rows[name] = key, sum(1 for _ in lines)
        current_kind = _kind({n: (stats[n].key, stats[n].rows) for n in APPOINTMENT_FILES})
        baseline_kind = _kind({n: (base_keys[n].columns, base_rows[n]) for n in APPOINTMENT_FILES})
        in_baseline = any(self.baseline.duplicate_keys.get(f"{n}.csv") for n in APPOINTMENT_FILES)
        repeated = in_baseline or any(stats[n].duplicate_keys for n in APPOINTMENT_FILES)
        rows = {f"{n}.csv": stats[n].rows for n in APPOINTMENT_FILES}
        if current_kind != baseline_kind or current_kind == "composite" or repeated:
            if current_kind != baseline_kind:
                self.refused = True
                note = KEY_CHANGED
            else:
                self.pending = ("composite" if current_kind == "composite"
                                else "baseline_duplicate_keys" if in_baseline else "duplicate_keys")
                note = {"composite": UNSAFE, "duplicate_keys": REPEATED, "baseline_duplicate_keys": REPEATED_IN_BASELINE}[
                    self.pending]
            for name in APPOINTMENT_FILES:
                self.carry(name, f"{name}.csv", base_keys[name])
                self.carry_state(name)
            return {"note": note, "rows": rows}
        with contextlib.ExitStack() as stack:
            now = [stack.enter_context(open_manifest(manifests[n]))[1] for n in APPOINTMENT_FILES]
            before = [stack.enter_context(open_manifest(bases[n]))[1] for n in APPOINTMENT_FILES]
            result = diff_appointments(
                heapq.merge(*(_tagged(lines, n) for n, lines in zip(APPOINTMENT_FILES, now, strict=True))),
                heapq.merge(*(_tagged(lines, n) for n, lines in zip(APPOINTMENT_FILES, before, strict=True))))
        entry = {"added": result.added, "changed": result.changed, "deleted": result.deleted, "unchanged": result.unchanged}
        for name in APPOINTMENT_FILES:
            out = self.tmp / f"out-{name}.csv"
            sent = self.select(sources[name], name, ManifestKey(APPOINTMENT_KEY), result.send[name], out) \
                if result.send[name] else 0
            self.deliver(f"{name}.csv", out, sent)
            entry[f"to_send_{name}"], entry[f"sent_{name}"] = len(result.send[name]), sent
        expected = sum(len(c) for c in result.cancel.values())
        entry["to_cancel"], entry["cancellations"] = expected, self.cancellations(result.cancel) if expected else 0
        for name in APPOINTMENT_FILES:
            self.manifest(name, f"{name}.csv", manifests[name], stats[name].key, stats[name].duplicate_keys)
            self.artefacts.deliver(self.run.load_id, {f"{STATE_DIR}/{name}.csv": sources[name]})
        return entry

    def cancellations(self, cancel: dict[str, set[bytes]]) -> int:
        """The deleted appointments' rows read back from the baseline (its _state copy, else its full file), with the cancel
        reason set, into appointment_cancel.csv."""
        out = self.tmp / f"{CANCEL}.csv"
        header_seen: list[str] | None = None
        written = 0
        with loads.csv_out(out) as fh:
            writer = loads.csv_writer(fh)
            for name in APPOINTMENT_FILES:
                if not cancel[name]:
                    continue
                state = f"{self.base_prefix}{STATE_DIR}/{name}.csv"
                key = state if state in self.base_keys else f"{self.base_prefix}{name}.csv"
                path = self.tmp / f"base-{name}.csv"
                loads.download(self.ctx.objects, key, path, f"{name}.csv")
                header, rows = digested_rows(path, name, APPOINTMENT_KEY)
                if CANCEL_COLUMN not in header:
                    rows.close()
                    raise LoadError("KEY_COLUMN_MISSING", CANCEL)
                if header_seen is None:
                    header_seen = header
                    writer.writerow(header)
                elif header != header_seen:
                    rows.close()
                    raise LoadError("APPOINTMENT_HEADER_MISMATCH", CANCEL)
                column = header.index(CANCEL_COLUMN)
                for row, record in rows:
                    if record in cancel[name]:
                        writer.writerow(row[:column] + [CANCEL_REASON] + row[column + 1:])
                        written += 1
        self.deliver(f"{CANCEL}.csv", out, written)
        return written

    # ---- clinical files and documents ----

    def run_file(self, spec_name: str, file_name: str, src: Path, rows_in: int) -> dict:
        run_manifest, _stats = self.current(spec_name, src)
        base = self.baseline_manifest(spec_name)
        state = self.tmp / f"state-{spec_name}.csv.gz"
        counts = Counts()
        with open_manifest(run_manifest) as (key, now), contextlib.ExitStack() as stack:
            base_key, before = stack.enter_context(open_manifest(base)) if base is not None else (key, iter(()))
            duplicates = write_manifest(state, key, merged_state(now, before, counts))[1] if base_key == key else None
        if duplicates is None:
            self.refused = True
            self.carry(spec_name, file_name, base_key)
            return {"note": KEY_CHANGED, "rows_in": rows_in, "key": list(key.columns)}
        sent = self.select(src, spec_name, key, counts.send, self.tmp / f"out-{spec_name}.csv") if counts.send else 0
        self.deliver(file_name, self.tmp / f"out-{spec_name}.csv", sent)
        self.manifest(spec_name, file_name, state, key.columns, duplicates)
        entry = counts.entry(key.columns, sent) | {"rows_in": rows_in}
        del entry["removed"]
        return entry


def _kind(files: dict[str, tuple[tuple[str, ...], int]]) -> str:
    """'id' when every appointment file with rows is keyed by the PM appointment id, else 'composite'."""
    return "id" if all(key == APPOINTMENT_KEY for key, rows in files.values() if rows) else "composite"


def _balanced(recon: dict) -> bool:
    """Every diffed file's rows accounted for; a file refused for a changed key is not balanced; appointments that were
    not diffed for an unsafe key do not count either way (pending: their changes wait in the carried baseline)."""
    entries = [*recon["files"].values(), *recon["clinical"].values(), *([recon["documents"]] if recon["documents"] else [])]
    appointments = recon["appointments"]
    if any(e.get("note") == KEY_CHANGED for e in [*entries, appointments]):
        return False
    rows = all(e["sent"] == e["to_send"] for e in entries)
    if appointments.get("note") in (UNSAFE, REPEATED, REPEATED_IN_BASELINE):
        return rows and all(t["landed"] == t["loaded"] for t in recon["staging"].values())
    appointment_rows = all(appointments[f"sent_{n}"] == appointments[f"to_send_{n}"] for n in APPOINTMENT_FILES)
    staging = all(t["landed"] == t["loaded"] for t in recon["staging"].values())
    return rows and appointment_rows and appointments["cancellations"] == appointments["to_cancel"] and staging


def build_delta_load(ctx: StageContext, run: Run, sink: loads.AthenaSink | None = None) -> Load:
    """Builds delta load run.load_id from ETL run run.etl_run and the run's batch files against the last_load mark's load
    (see the module docstring), then stores the Load item: awaiting_approval, or empty when nothing is to be sent."""
    if run.load_id is None or run.etl_run is None:
        raise LoadError("RUN_NOT_READY")
    existing = ctx.state.get_load(run.load_id)
    if existing is not None and existing.status != "awaiting_approval":
        return existing
    base_id = ctx.state.get_mark("last_load")
    baseline = ctx.state.get_load(base_id) if base_id is not None else None
    if baseline is None:
        raise LoadError("NO_BASELINE")
    export = loads.export_prefix(ctx.client, run.etl_run)
    present = set(ctx.objects.keys(export))
    for name in DELTA_EXPORT:
        if f"{export}{name}.csv" not in present:
            raise LoadError("EXPORT_FILE_MISSING", f"{name}.csv")
    batches = sorted(ctx.state.batches(run.run_id), key=lambda b: batch_order(b.batch_id))
    with tempfile.TemporaryDirectory(prefix="oregon-delta-") as folder:
        tmp = Path(folder)
        delta = _Delta(ctx, run, baseline, sink or loads.FileSink(ctx.objects, ctx.client), tmp)
        files = {f"{name}.csv": delta.pm_file(name, export) for name in UPDATE_FILES + INSERT_FILES}
        appointments = delta.appointments(export)
        clinical, skipped = {}, {}
        exported = loads.column_values(tmp / "demographicsmatch.csv", "demographicsmatch", loads.EHR_PATIENT)
        excluded = loads.Excluded()
        sources = loads.ehr_sources(ctx.objects, ctx.client, run.run_id, batches)
        for segment, parts in sources.items():
            if not ATHENA_FILES[segment].hashed:
                skipped[segment] = len(parts)
                continue
            rows_in, dropped = loads.concat_parts(ctx.objects, parts, tmp / f"{segment}.csv", tmp, segment, exported)
            excluded.rows += dropped.rows
            excluded.patients |= dropped.patients
            clinical[segment] = delta.run_file(segment, f"{loads.CLINICAL_DIR}/{segment}.csv", tmp / f"{segment}.csv",
                                               rows_in) | {"excluded_rows": dropped.rows}
        documents: dict = {}
        attachments = loads.attachment_sources(ctx.objects, ctx.client, run.run_id, batches)
        if attachments:
            counts = loads.documents_file(ctx.objects, attachments, tmp / f"{loads.DOCUMENTS}.csv", tmp, exported)
            excluded.patients |= counts.excluded.patients
            documents = delta.run_file(loads.DOCUMENTS, f"{loads.DOCUMENTS}.csv", tmp / f"{loads.DOCUMENTS}.csv",
                                       counts.uploaded) | {"excluded_rows": counts.excluded.rows}
        for name, spec in ATHENA_FILES.items():
            file_name = f"{loads.CLINICAL_DIR}/{name}.csv" if name.startswith("EHR_") else f"{name}.csv"
            if (spec.source.startswith("ehr") or name == loads.DOCUMENTS) and spec.hashed and file_name not in delta.keys \
                    and f"{delta.base_prefix}{loads.HASHES_DIR}/{name}.csv.gz" in delta.base_keys:
                delta.carry(name, file_name)
        staging = loads.staging_totals(batches)
        staging_balanced = all(t["landed"] == t["loaded"] for t in staging.values())
        no_change = not delta.files and not delta.refused and staging_balanced   # a staging gap is never an empty cycle
        recon = {"load_id": run.load_id, "run_id": run.run_id, "etl_run": run.etl_run, "phase": "delta",
                 "baseline": baseline.load_id, "touched": run.touched, "batches": len(batches), "files": files,
                 "appointments": appointments, "clinical": clinical, "documents": documents,
                 "not_in_delta": skipped, "notes": list(NOTES), "staging": staging, "empty": False,
                 "appointments_pending": delta.pending,
                 "excluded": {"excluded_patients": len(excluded.patients), "excluded_clinical_rows": excluded.rows,
                              "excluded_document_rows": documents.get("excluded_rows", 0)}}
        recon["balanced"] = _balanced(recon)
        empty = recon["empty"] = no_change and recon["balanced"]   # counts that do not add up are never an empty cycle
        report = tmp / loads.RECONCILIATION
        report.write_text(json.dumps(recon, indent=1, sort_keys=True), encoding="utf-8")
        delta.artefacts.deliver(run.load_id, {loads.RECONCILIATION: report})
    built = Load(run.load_id, "empty" if empty else "awaiting_approval", delta.files, None, None,
                 0 if existing is None else existing.version + 1, run.run_id, delta.keys, delta.duplicates, recon["balanced"],
                 appointments_pending=delta.pending)
    ctx.state.put_load(built, None if existing is None else existing.version)
    ctx.log.info("delta_built run=%s load=%s baseline=%s files=%d rows=%d status=%s balanced=%s", run.run_id, run.load_id,
                 baseline.load_id, len(delta.files), sum(delta.files.values()), built.status, recon["balanced"])
    return built
