"""The delta bootstrap (Phase 2): what the delta's bootstrap results add to the run, and its completion - the touched
patients and their batches. bootstrap.Bootstrap registers these for phase "delta".

    runs = DeltaRuns(state, objects, "acme")
    run, batches = runs.plan(run, batches)    # when ping, list_patients, snapshot_pm and changed_ehr are all done
snapshot_pm records the snapshot's tables, changed_ehr the changed EHR ids (stored as changed_ehr_ids.csv.gz) and the next
watermark; plan diffs the PM snapshot against the one of the `pm` mark's run (deltas.diff_snapshot over streamed objects; a
table missing on the old side counts as all added), adds the EHR-changed patients and the patients new since that run's
patient list, and plans batches - or ends the run `empty` when nothing was touched. A full-snapshot delta (`sync-now
--full-snapshot`, the re-baseline after an unusable previous snapshot) touches every listed patient instead; the output diff
still sends only real changes. Faults while planning (no partial diff is ever used): a missing object fails the run with
failed_in="planning" and PM_BASELINE_MISSING / PM_SNAPSHOT_MISSING / PATIENT_LIST_MISSING / CHANGED_IDS_MISSING, a
DeltaError or a malformed patient list with its code, any other permanent AWS error with its code; a transient one raises
PlanningDeferred: the loop keeps the result message, so SQS redelivers it and planning runs again. Logs carry ids, counts,
codes and table names only."""
from __future__ import annotations

import contextlib
import csv
import gzip
import logging
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from botocore import exceptions as bexc

from oregon_sync.common import keys
from oregon_sync.common.protocol import Result
from oregon_sync.controller import deltas, planner
from oregon_sync.controller.faults import fault_code, is_missing, is_transient
from oregon_sync.controller.controlfiles import (
    CHANGED_IDS, PatientListError, ResultRefused, changed_key, invalid_pm_ids, normal_pm_id, parse_patients, patients_key,
)
from oregon_sync.controller.items import Batch, Run

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)


class PlanningDeferred(RuntimeError):
    """A transient fault while planning: retry with the same result later (carries the fault code only)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _Missing(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class DeltaRuns:
    def __init__(self, state: StateStorePort, objects: ObjectStore, client: str):
        self._state, self._objects, self._client = state, objects, client

    # ---- results ----------------------------------------------------------------------------------------------------------

    def patient_list_present(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """The delta run's patient list is read when the bootstrap completes (pm index, new patients)."""
        if patients_key(self._client, run.run_id) not in {a.s3_key for a in result.artifacts}:
            raise ResultRefused("NO_PATIENT_LIST")
        return run, []

    def snapshot_tables(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        prefix, suffix = keys.snapshot_key(self._client, run.run_id, "x")[:-len("x.csv.gz")], ".csv.gz"
        tables = sorted(a.s3_key[len(prefix):-len(suffix)] for a in result.artifacts)
        if not tables or not all(a.s3_key.startswith(prefix) and a.s3_key.endswith(suffix) for a in result.artifacts) \
                or not all(keys.is_id(t) for t in tables):
            raise ResultRefused("NO_SNAPSHOT_TABLES")
        return replace(run, snapshot_tables=tuple(tables), pending_marks={**run.pending_marks, "pm": run.run_id}), []

    def changed_ehr(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """The next EHR watermark (never backwards) and the changed ids: the agent's artifact, or the inline list written to
        the same key (one format for the completion step to read)."""
        try:
            watermark = deltas.next_watermark(self._state.get_mark("ehr"), result.data.get("ehr_watermark"))
        except deltas.DeltaError as exc:
            raise ResultRefused(exc.code) from None
        key = changed_key(self._client, run.run_id)
        if result.data.get("pm_patient_ids_artifact") is True:
            if key not in {a.s3_key for a in result.artifacts}:
                raise ResultRefused("NO_IDS_ARTIFACT")
        else:
            ids = result.data.get("pm_patient_ids")
            if not isinstance(ids, list):
                raise ResultRefused("BAD_IDS")
            self._write_ids(key, ids)
        return replace(run, pending_marks={**run.pending_marks, "ehr": watermark}), []

    def _write_ids(self, key: str, ids: list) -> None:
        with tempfile.TemporaryDirectory(prefix="oregon-ids-") as folder:
            path = Path(folder) / CHANGED_IDS
            with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, lineterminator="\n")
                writer.writerow(deltas.CHANGED_IDS_HEADER)
                writer.writerows([str(i)] for i in ids)     # screened by deltas.read_changed_ids when read back
            self._objects.upload(path, key)

    # ---- completion -------------------------------------------------------------------------------------------------------

    def _snapshot_pairs(self, run: Run, previous: str, table_seen: list[str]) -> Iterator[tuple[str, Iterator, Iterator]]:
        """(table, old rows, new rows) per table of this run's snapshot, both files streamed; a table missing on the old side
        diffs against nothing (every row added), a previous snapshot with no table at all is PM_BASELINE_MISSING.
        table_seen[0] names the table being diffed (for the error log)."""
        old_keys = set(self._objects.keys(keys.snapshot_key(self._client, previous, "x")[:-len("x.csv.gz")]))
        if not old_keys:
            raise _Missing("PM_BASELINE_MISSING")
        for table in run.snapshot_tables:
            table_seen[0] = table
            old_key = keys.snapshot_key(self._client, previous, table)
            with contextlib.ExitStack() as stack:
                new = stack.enter_context(self._opened(keys.snapshot_key(self._client, run.run_id, table),
                                                       "PM_SNAPSHOT_MISSING"))
                if old_key in old_keys:
                    old_rows = deltas.read_snapshot(stack.enter_context(self._opened(old_key, "PM_BASELINE_MISSING")))
                else:
                    log.warning("snapshot_table_new run=%s table=%s", run.run_id, table)
                    old_rows = iter(())
                yield table, old_rows, deltas.read_snapshot(new)

    @contextlib.contextmanager
    def _opened(self, key: str, missing: str) -> Iterator:
        try:
            with self._objects.open(key) as fh:
                yield fh
        except Exception as exc:
            if is_missing(exc):
                raise _Missing(missing) from None
            raise

    def _patients(self, run_id: str, missing: str = "PATIENT_LIST_MISSING") -> list:
        try:
            return parse_patients(self._objects.read(patients_key(self._client, run_id)))
        except Exception as exc:
            if is_missing(exc):
                raise _Missing(missing) from None
            raise

    def plan(self, run: Run, batches: list[Batch]) -> tuple[Run, list[Batch]]:
        table_seen = [""]
        try:
            touched, counts = self._touched(run, table_seen)
        except deltas.DeltaError as exc:
            if exc.__cause__ is not None and is_transient(exc.__cause__):   # a dropped connection while reading the gzip
                log.warning("delta_planning_deferred run=%s code=%s", run.run_id, fault_code(exc.__cause__))
                raise PlanningDeferred(fault_code(exc.__cause__)) from None
            return self._failed(run, exc.code, exc.table or table_seen[0])
        except (PatientListError, _Missing) as exc:
            return self._failed(run, exc.code, getattr(exc, "table", "") or table_seen[0])
        except Exception as exc:
            if is_transient(exc):
                log.warning("delta_planning_deferred run=%s code=%s", run.run_id, fault_code(exc))
                raise PlanningDeferred(fault_code(exc)) from None
            if not isinstance(exc, (bexc.ClientError, bexc.BotoCoreError)):
                raise
            return self._failed(run, fault_code(exc), table_seen[0])
        log.info("delta_planned run=%s %s", run.run_id, " ".join(f"{k}={v}" for k, v in counts.items()))
        invalid = invalid_pm_ids(self._patients(run.run_id))
        if not touched:
            return replace(run, status="empty", touched=counts, invalid_pm_ids=invalid), []
        existing = {b.batch_id for b in batches}
        planned = planner.plan_batches(run.run_id, touched, with_attachments=run.manifest_sha256 is not None)
        return (replace(run, status="extracting", touched=counts, invalid_pm_ids=invalid),
                [b for b in planned if b.batch_id not in existing])

    def _failed(self, run: Run, code: str, table: str) -> tuple[Run, list[Batch]]:
        log.error("delta_planning_failed run=%s code=%s table=%s", run.run_id, code, table)
        return replace(run, status="failed", failed_in="planning"), []

    def _touched(self, run: Run, table_seen: list[str]) -> tuple[frozenset[int], dict[str, int]]:
        current = self._patients(run.run_id)
        if run.full_snapshot:
            everyone = frozenset(r.patient_profile_id for r in current)
            return everyone, {"patients": len(everyone), "from_pm": 0, "from_ehr": 0, "both": 0, "new": 0,
                              "unknown_ehr_ids": 0, "invalid_ehr_ids": 0, "excluded_ehr_ids": 0}
        previous = self._state.get_mark("pm")
        pairs = self._snapshot_pairs(run, previous, table_seen)
        try:
            pm_diff = deltas.diff_snapshot(pairs)
        finally:
            pairs.close()
        table_seen[0] = ""
        with self._opened(changed_key(self._client, run.run_id), "CHANGED_IDS_MISSING") as fh:
            ids = deltas.read_changed_ids(fh)
        before = self._patients(previous)
        # an EHR change of a patient flagged not included does not touch them (a PM-side change still re-extracts them,
        # so the ETL can explain the exclusion)
        index = {pm: r.patient_profile_id for r in current if r.included and (pm := normal_pm_id(r.patient_id))}
        not_included = {pm for r in current if not r.included and (pm := normal_pm_id(r.patient_id))}
        excluded_ids = {i for i in ids.ids if i in not_included}
        touched = deltas.touched_patients(pm_diff, [i for i in ids.ids if i not in not_included], index)
        new = deltas.new_patients([r.patient_profile_id for r in before], [r.patient_profile_id for r in current])
        patients = touched.patients | new
        return patients, {"patients": len(patients), "from_pm": touched.from_pm, "from_ehr": touched.from_ehr,
                          "both": touched.both, "new": len(new), "unknown_ehr_ids": touched.unknown_ehr_ids,
                          "invalid_ehr_ids": ids.invalid, "excluded_ehr_ids": len(excluded_ids)}
