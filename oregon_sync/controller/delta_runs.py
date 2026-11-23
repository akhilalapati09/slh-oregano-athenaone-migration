"""The delta bootstrap (Phase 2): what the delta's bootstrap results add to the run, and its completion - the touched
patients and their batches. bootstrap.Bootstrap registers these for phase "delta".

    runs = DeltaRuns(state, objects, "acme")
    run, batches = runs.plan(run, batches)    # when ping, list_patients, snapshot_pm and changed_ehr are all done
snapshot_pm records the snapshot's tables, changed_ehr the changed EHR ids (stored as changed_ehr_ids.csv.gz) and the next
watermark; plan diffs the PM snapshot against the one of the `pm` mark's run (deltas.diff_snapshot over streamed objects; a
table missing on the old side counts as all added), adds the EHR-changed patients and the patients new since that run's
patient list, and plans batches - or ends the run `empty` when nothing was touched. A DeltaError or a malformed patient list
fails the run (no partial diff is ever used). Logs carry ids, counts, codes and table names only."""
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

from oregon_sync.common import keys
from oregon_sync.common.protocol import Result
from oregon_sync.controller import deltas, planner
from oregon_sync.controller.controlfiles import (
    CHANGED_IDS, PatientListError, ResultRefused, changed_key, parse_patients, patients_key,
)
from oregon_sync.controller.items import Batch, Run

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)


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
        diffs against nothing (every row added). table_seen[0] names the table being diffed (for the error log)."""
        old_keys = set(self._objects.keys(keys.snapshot_key(self._client, previous, "x")[:-len("x.csv.gz")]))
        for table in run.snapshot_tables:
            table_seen[0] = table
            old_key = keys.snapshot_key(self._client, previous, table)
            with contextlib.ExitStack() as stack:
                new = stack.enter_context(self._objects.open(keys.snapshot_key(self._client, run.run_id, table)))
                if old_key in old_keys:
                    old_rows = deltas.read_snapshot(stack.enter_context(self._objects.open(old_key)))
                else:
                    log.warning("snapshot_table_new run=%s table=%s", run.run_id, table)
                    old_rows = iter(())
                yield table, old_rows, deltas.read_snapshot(new)

    def plan(self, run: Run, batches: list[Batch]) -> tuple[Run, list[Batch]]:
        previous = self._state.get_mark("pm")
        table_seen = [""]
        pairs = self._snapshot_pairs(run, previous, table_seen)
        try:
            pm_diff = deltas.diff_snapshot(pairs)
            table_seen[0] = ""
            with self._objects.open(changed_key(self._client, run.run_id)) as fh:
                ids = deltas.read_changed_ids(fh)
            current = parse_patients(self._objects.read(patients_key(self._client, run.run_id)))
            before = parse_patients(self._objects.read(patients_key(self._client, previous)))
        except (deltas.DeltaError, PatientListError) as exc:
            log.error("delta_diff_failed run=%s code=%s table=%s", run.run_id, exc.code, getattr(exc, "table", "") or
                      table_seen[0])
            return replace(run, status="failed"), []
        finally:
            pairs.close()
        index = {r.patient_id: r.patient_profile_id for r in current if r.patient_id}
        touched = deltas.touched_patients(pm_diff, ids.ids, index)
        new = deltas.new_patients([r.patient_profile_id for r in before], [r.patient_profile_id for r in current])
        patients = touched.patients | new
        counts = {"patients": len(patients), "from_pm": touched.from_pm, "from_ehr": touched.from_ehr, "both": touched.both,
                  "new": len(new), "unknown_ehr_ids": touched.unknown_ehr_ids, "invalid_ehr_ids": ids.invalid}
        log.info("delta_planned run=%s %s", run.run_id, " ".join(f"{k}={v}" for k, v in counts.items()))
        if not patients:
            return replace(run, status="empty", touched=counts), []
        existing = {b.batch_id for b in batches}
        planned = planner.plan_batches(run.run_id, patients, with_attachments=run.manifest_sha256 is not None)
        return replace(run, status="extracting", touched=counts), [b for b in planned if b.batch_id not in existing]
