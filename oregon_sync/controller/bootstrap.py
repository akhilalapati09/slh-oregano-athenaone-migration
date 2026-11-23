"""Bootstrap of a run: the agent's patient list (parse_patients) and what each bootstrap result changes, as per-phase data
(PHASE_BOOTSTRAP: which kinds a phase sends; the phase's registry: what each verified result adds; the phase's completion
step). No queue access here: the loop (service.py) persists the Outcome, THEN sends its commands, THEN deletes the result.

    boot = Bootstrap(state, objects, "acme", "bucket", time.time, new_id)
    command = boot.command(run, command_id, "changed_ehr", now)   # params from the stored marks (since = ehr mark - 1 h)
    outcome = boot.apply(run, batches, result)     # result.command_id is one of run.bootstrap
    rows = parse_patients(gz_bytes)                # PatientListError(code) on a malformed file
migration: list_patients plans batches over every listed patient; complete -> extracting.
delta: the handlers and the completion step of delta_runs.DeltaRuns (the touched patients and their batches).
A result that is not ok, an unverified artifact, a malformed patient list or watermark is re-sent with a NEW command id
until planner.MAX_ATTEMPTS sends of that kind, then the run fails. Errors and logs carry ids, counts and codes only."""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from oregon_sync.common.protocol import PROTOCOL_VERSION, Command, Result
from oregon_sync.controller import deltas, planner
from oregon_sync.controller.controlfiles import (
    RUN_BATCH, PatientListError, PatientRow, ResultRefused, invalid_pm_ids, parse_patients, patients_key,
)
from oregon_sync.controller.delta_runs import DeltaRuns
from oregon_sync.controller.items import PHASE_BOOTSTRAP, Batch, PatientState, Run, utc_iso
from oregon_sync.controller.verify import verify_artifact

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

__all__ = ["RUN_BATCH", "Bootstrap", "Outcome", "PatientListError", "PatientRow", "is_watermark", "parse_patients"]

log = logging.getLogger(__name__)

_WATERMARK = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")  # the agent's EhrSource.server_time() format


@dataclass(frozen=True)
class Outcome:
    """What one result changes: the run to store, batches to store (version 0 = new) and commands to send after both."""
    run: Run
    batches: list[Batch]
    commands: list[Command]


def is_watermark(value: object) -> bool:
    if not isinstance(value, str) or not _WATERMARK.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


Handler = Callable[[Run, list[Batch], Result], tuple[Run, list[Batch]]]


class Bootstrap:
    def __init__(self, state: StateStorePort, objects: ObjectStore, client: str, bucket: str, now: Callable[[], float],
                 new_id: Callable[[], str]):
        self._state, self._objects = state, objects
        self._client, self._bucket = client, bucket
        self._now, self._new_id = now, new_id
        self._pm_ids: tuple[str, dict[int, str | None]] | None = None  # (run_id, profile id -> PM PatientId), rebuilt on restart
        delta = DeltaRuns(state, objects, client)

        def nothing(run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
            return run, []

        # Strategy registries per phase: what a verified bootstrap result adds to the run, and the completion step
        self._on_ok: dict[str, dict[str, Handler]] = {
            "migration": {"ping": nothing, "list_patients": self._list_patients, "snapshot_pm": self._snapshot_pm,
                          "snapshot_ehr_mark": self._snapshot_ehr_mark},
            "delta": {"ping": nothing, "list_patients": delta.patient_list_present, "snapshot_pm": delta.snapshot_tables,
                      "changed_ehr": delta.changed_ehr},
        }
        self._on_complete: dict[str, Callable[[Run, list[Batch]], tuple[Run, list[Batch]]]] = {
            "migration": lambda run, batches: (replace(run, status="extracting"), []), "delta": delta.plan,
        }

    def command(self, run: Run, command_id: str, kind: str, now: float) -> Command:
        """A bootstrap command; changed_ehr asks from the stored EHR watermark minus the overlap (stable across re-sends)."""
        params = {"since": deltas.since_for(self._state.get_mark("ehr"))} if kind == "changed_ehr" else {}
        return Command(command_id, run.run_id, kind, params, utc_iso(now), PROTOCOL_VERSION)

    def apply(self, run: Run, batches: list[Batch], result: Result) -> Outcome:
        """The outcome of the bootstrap result `result` (its command id is outstanding in run.bootstrap)."""
        kind = run.bootstrap[result.command_id]
        run = replace(run, bootstrap={cid: k for cid, k in run.bootstrap.items() if cid != result.command_id})
        try:
            if result.kind != kind or result.status != "ok":
                raise ResultRefused(result.error_code or f"STATUS_{result.status.upper()}")
            self._verify(result)
            run, new_batches = self._on_ok[run.phase][kind](run, batches, result)
        except (ResultRefused, PatientListError) as exc:
            return self._retry(run, kind, exc.code)
        done = run.bootstrap_done + (() if kind in run.bootstrap_done else (kind,))
        run = replace(run, bootstrap_done=done)
        if set(PHASE_BOOTSTRAP[run.phase]) <= set(done):
            run, more = self._on_complete[run.phase](run, batches + new_batches)
            new_batches = new_batches + more
            log.info("bootstrap_done run=%s phase=%s status=%s batches=%d", run.run_id, run.phase, run.status,
                     len(batches) + len(new_batches))
        return Outcome(run, new_batches, [])

    def patient_ids(self, run: Run) -> dict[int, str | None]:
        """Profile id -> PM PatientId from the run's patient list, re-read from the object store after a restart."""
        if self._pm_ids is None or self._pm_ids[0] != run.run_id:
            rows = parse_patients(self._objects.read(self._patients_key(run.run_id)))
            self._pm_ids = (run.run_id, {r.patient_profile_id: r.patient_id or None for r in rows})
        return self._pm_ids[1]

    def _verify(self, result: Result) -> None:
        for artifact in result.artifacts:
            verdict = verify_artifact(self._objects, self._bucket, artifact)
            if verdict != "verified":
                raise ResultRefused(f"ARTIFACT_{verdict.upper()}")

    def _retry(self, run: Run, kind: str, code: str) -> Outcome:
        attempts = run.bootstrap_attempts.get(kind, 0)
        log.warning("bootstrap_failed run=%s kind=%s code=%s attempts=%d", run.run_id, kind, code, attempts)
        if attempts >= planner.MAX_ATTEMPTS:
            return Outcome(replace(run, status="failed"), [], [])
        command_id = self._new_id()
        now = self._now()
        run = replace(run, bootstrap={**run.bootstrap, command_id: kind},
                      bootstrap_attempts={**run.bootstrap_attempts, kind: attempts + 1}, bootstrap_sent_at=now)
        return Outcome(run, [], [self.command(run, command_id, kind, now)])

    def _patients_key(self, run_id: str) -> str:
        return patients_key(self._client, run_id)

    def _list_patients(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """Patient states for every listed patient and batches over ALL of them (excluded ones too, so the ETL can explain the
        exclusion). Re-applying it creates only the batches still missing, so a crash mid-way never duplicates one."""
        key = self._patients_key(run.run_id)
        if key not in {a.s3_key for a in result.artifacts}:
            raise ResultRefused("NO_PATIENT_LIST")
        rows = parse_patients(self._objects.read(key))
        self._state.set_patients(PatientState(r.patient_profile_id, r.patient_id, run.run_id, None,
                                              "pending" if r.included else "excluded") for r in rows)
        self._pm_ids = (run.run_id, {r.patient_profile_id: r.patient_id or None for r in rows})
        existing = {b.batch_id for b in batches}
        planned = planner.plan_batches(run.run_id, [r.patient_profile_id for r in rows],
                                       with_attachments=run.manifest_sha256 is not None)
        invalid = invalid_pm_ids(rows)
        log.info("patients_listed run=%s patients=%d included=%d invalid_pm_ids=%d", run.run_id, len(rows),
                 sum(r.included for r in rows), invalid)
        return replace(run, invalid_pm_ids=invalid), [b for b in planned if b.batch_id not in existing]

    def _snapshot_pm(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        if not result.artifacts:
            raise ResultRefused("NO_ARTIFACTS")
        return replace(run, pending_marks={**run.pending_marks, "pm": run.run_id}), []

    def _snapshot_ehr_mark(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        watermark = result.data.get("ehr_watermark")
        if not is_watermark(watermark):
            raise ResultRefused("BAD_WATERMARK")
        return replace(run, pending_marks={**run.pending_marks, "ehr": watermark}), []
