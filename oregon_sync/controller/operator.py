"""Operator commands of the controller that need only the state store and the object store (no queue, no loop):
status (counts and ids only), etl-done, approve-load, reject-load, resume and fail-run. main.py wires them to the CLI.

    ops = Operator(state, objects, "acme", time.time)
    for line in ops.status(None): print(line)          # the active run; ControllerError(NO_RUN) for an unknown --run
    ops.etl_done(7, None)                              # the operator's ETL run 7 exported: stage building may build
    ops.approve_load("L001", "Ops Reviewer")           # copies to approved/, then marks the load approved
    ops.reject_load("L001", "Ops Reviewer", "WRONG_ETL_RUN")   # the load is rejected, its run failed (failed_in=approval)
    ops.resume(None)                                   # agent_unavailable -> planning / extracting; failed in loading -> loading
    ops.fail_run(None, "POISON_EHR_BATCH")             # give up on a run (e.g. a command the agent never finishes)
A refused request raises ControllerError(code); every state write is conditional. Output carries ids, counts and codes only."""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from oregon_sync.controller import loads, marks, planner, scheduler
from oregon_sync.controller.items import STEP_STATUSES, STEPS, Load, Run, bump, resumed, utc_iso

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)

_LOAD_ID = re.compile(r"L[0-9]{3,}")
_APPROVER = re.compile(r"[A-Za-z0-9 ._@-]{1,64}")
_REASON = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")  # an identifier-shaped code, never free text
FINISHED = ("failed", "delivered", "empty")
PENDING_WARNINGS = {
    "composite": ("warning: appointments not diffed - changes pending until Appointment Record Number 1 carries the PM "
                  "appointment id"),
    "duplicate_keys": ("warning: appointments not diffed - a repeated Appointment Record Number 1: changes pending until it "
                       "is fixed at the source or the appointments are re-migrated"),
    "baseline_duplicate_keys": ("warning: appointments not diffed - a repeated Appointment Record Number 1 in the baseline: "
                                "carried into every later load, a source fix cannot clear it; needs a re-migration of the "
                                "appointments"),
}


class ControllerError(RuntimeError):
    """A refused operator request; carries a stable code and, at most, a file name as detail."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code} {detail}".strip())
        self.code = code
        self.detail = detail


class Operator:
    def __init__(self, state: StateStorePort, objects: ObjectStore, client: str, now: Callable[[], float]):
        self._state, self._objects, self._client, self._now = state, objects, client, now

    def _run(self, run_id: str | None) -> Run | None:
        """The named run (ControllerError NO_RUN when it does not exist) or the active one (None when there is none)."""
        if run_id is not None:
            run = self._state.get_run(run_id)
            if run is None:
                raise ControllerError("NO_RUN")
            return run
        active = self._state.get_active_run_id()
        return self._state.get_run(active) if active is not None else None

    def status(self, run_id: str | None) -> list[str]:
        """Counts and ids only (no patient ids): run, batches by step status, what is outstanding (bootstrap kinds, batch id/step
        pairs) so a stuck command is visible, bootstrap progress and marks; while loading / building the staged batches, the
        ETL run (or the wait for etl-done) and the load id."""
        run = self._run(run_id)
        marks = " ".join(f"mark_{name}={self._state.get_mark(name)}" for name in ("pm", "ehr", "migration_done", "last_load"))
        schedule = f"schedule={scheduler.PAUSED if scheduler.is_paused(self._state.get_mark('schedule')) else scheduler.ACTIVE}"
        if run is None:
            return ["run=none", marks, schedule]
        batches = self._state.batches(run.run_id)
        lines = [f"run={run.run_id} phase={run.phase} status={run.status} started_at={run.started_at}", f"batches={len(batches)}"]
        for step in STEPS:
            counts = Counter(b.steps[step] for b in batches if step in b.steps)
            if counts:
                lines.append(f"step={step} " + " ".join(f"{s}={counts[s]}" for s in STEP_STATUSES if counts[s]))
        outstanding = len(run.bootstrap) + planner.outstanding(batches)
        steps = [f"{b.batch_id}/{s}" for b in batches for s in STEPS if b.steps.get(s) == "sent"]
        lines += [
            f"outstanding_commands={outstanding} bootstrap_outstanding={len(run.bootstrap)}",
            f"outstanding_bootstrap={','.join(sorted(run.bootstrap.values())) or 'none'}",
            f"outstanding_steps={','.join(steps) or 'none'}",
            f"bootstrap_done={','.join(sorted(run.bootstrap_done))}",
            f"{marks} pending_marks={','.join(sorted(run.pending_marks))}",
            f"last_result_at={utc_iso(run.last_result_at)}",
        ]
        if run.status in ("loading", "building"):
            lines.append(f"batches_loaded={sum(b.loaded_at is not None for b in batches)}/{len(batches)}")
        if run.status == "building":
            lines.append("waiting_for=etl-done" if run.etl_run is None else f"etl_run={run.etl_run}")
        if run.load_id is not None:
            lines.append(f"load_id={run.load_id}")
        if run.failed_in is not None:
            lines.append(f"failed_in={run.failed_in}")   # loading / extracting: `resume` continues the run
        if run.build_refused is not None:
            lines.append(f"build_refused={run.build_refused}")   # fix the cause, then etl-done again
        if run.full_snapshot:
            lines.append("full_snapshot=true")
        if run.invalid_pm_ids:
            lines.append(f"invalid_pm_ids={run.invalid_pm_ids}")   # their EHR data is not extracted: fix the id at the source
        if run.phase == "delta" and run.touched:
            lines.append("touched " + " ".join(f"{k}={v}" for k, v in run.touched.items()))
        if run.phase == "delta" and run.status not in scheduler.IN_PROGRESS:
            lines.append(f"outcome={run.status}")
        warning = self.pending_warning(run.load_id) if run.load_id is not None else None
        if warning:
            lines.append(warning)
        lines.append(schedule)
        return lines

    def etl_done(self, etl_run: int, run_id: str | None) -> Run:
        """The operator ran the ETL (etl/run_etl.py --src-db <staging>) as run `etl_run` after the batches were staged: checks
        that its export reached S3, was written after the run's last batch was staged (ETL_EXPORT_STALE) and, for a delta,
        that it is newer than the ETL run of the baseline load's run (ETL_RUN_NOT_NEWER), then stores it on the building
        run (conditional put); stage building then builds the load. A building run may be pointed at a newer ETL run (e.g.
        after a refused build)."""
        if type(etl_run) is not int or etl_run <= 0:
            raise ControllerError("BAD_ETL_RUN")
        run = self._required_run(run_id)
        if run.status != "building":
            raise ControllerError("NOT_BUILDING")
        marker = loads.export_prefix(self._client, etl_run) + loads.EXPORT_CHECK_FILE
        if marker not in self._objects.keys(marker):
            raise ControllerError("ETL_EXPORT_MISSING")
        staged = [b.loaded_at for b in self._state.batches(run.run_id) if b.loaded_at is not None]
        if staged and self._objects.modified_at(marker) < max(staged):
            raise ControllerError("ETL_EXPORT_STALE", f"etl_run={etl_run}")
        baseline = self._baseline_etl_run() if run.phase == "delta" else None
        if baseline is not None and etl_run <= baseline:
            raise ControllerError("ETL_RUN_NOT_NEWER", f"baseline etl_run={baseline}")
        stored = bump(replace(run, etl_run=etl_run, build_refused=None))
        self._state.put_run(stored, run.version)
        log.info("etl_done run=%s etl_run=%d", run.run_id, etl_run)
        return stored

    def _baseline_etl_run(self) -> int | None:
        """The ETL run the last approved load (the delta's baseline) was built from; None when it cannot be told (the delta
        build then refuses on its own)."""
        load_id = self._state.get_mark("last_load")
        load = self._state.get_load(load_id) if load_id is not None else None
        run = self._state.get_run(load.run_id) if load is not None and load.run_id is not None else None
        return run.etl_run if run is not None else None

    def _decidable_load(self, load_id: str, by: str) -> Load:
        if not _LOAD_ID.fullmatch(load_id):
            raise ControllerError("BAD_LOAD_ID")
        if not _APPROVER.fullmatch(by):
            raise ControllerError("BAD_APPROVER")
        load = self._state.get_load(load_id)
        if load is None:
            raise ControllerError("NO_LOAD")
        return load

    def approve_load(self, load_id: str, by: str, allow_unbalanced: bool = False) -> int:
        """Delivers a load in four steps: (1) server-side copies of exactly the athena files recorded on the load (load.files;
        never _hashes/, _state/, the reconciliation or a stale key) into its approved/ folder; (2) the load approved; (3) the
        run's marks (pending pm / ehr, last_load = this load, migration_done for a migration run - marks.commit_run_marks);
        (4) its run delivered - last, so a finished run always has its marks (the scheduler starts the next delta only when
        the run is finished, and that delta diffs against last_load). The states a crash can leave and what each allows:
            load awaiting, run awaiting (copies partly done)  -> approve-load repeats; reject-load / fail-run still allowed
            load approved, marks partly or all written,       -> approve-load finishes; reject-load and fail-run:
            run awaiting                                         APPROVAL_IN_PROGRESS; start-run --phase delta:
                                                                 APPROVAL_IN_PROGRESS
            run delivered                                     -> done: approve-load changes nothing
        A load with no files (a delta that refused a file and has nothing else to send) is approved only with
        allow_unbalanced: no copies, the marks move, the refused files' baselines stay carried.
        Refused before step 1: LOAD_UNBALANCED unless allow_unbalanced, RUN_FAILED / RUN_NOT_AWAITING_APPROVAL when its run
        is not awaiting approval, EMPTY_LOAD, LOAD_FILE_MISSING (a recorded file absent: nothing is copied). Returns the
        file count."""
        load = self._decidable_load(load_id, by)
        if load.status not in ("awaiting_approval", "approved"):
            raise ControllerError("NOT_AWAITING_APPROVAL")
        run = self._state.get_run(load.run_id) if load.run_id is not None else None
        if load.status == "awaiting_approval":
            if not load.balanced and not allow_unbalanced:
                raise ControllerError("LOAD_UNBALANCED")
            if run is not None and run.status == "failed":
                raise ControllerError("RUN_FAILED")
            if run is not None and run.status != "awaiting_approval":
                raise ControllerError("RUN_NOT_AWAITING_APPROVAL")
            if not load.files and not allow_unbalanced:
                raise ControllerError("EMPTY_LOAD")   # an unbalanced load with nothing to send moves the marks only
            prefix = loads.load_prefix(self._client, load_id)
            present = set(self._objects.keys(prefix))
            missing = sorted(name for name in load.files if prefix + name not in present)
            if missing:
                raise ControllerError("LOAD_FILE_MISSING", missing[0])
            for name in sorted(load.files):
                self._objects.copy(prefix + name, prefix + "approved/" + name)
            self._state.put_load(bump(replace(load, status="approved", approved_by=by, approved_at=utc_iso(self._now()))),
                                 load.version)
            log.info("load_approved load=%s files=%d balanced=%s", load_id, len(load.files), load.balanced)  # no name
        if run is not None and run.status in ("awaiting_approval", "delivered") and run.load_id == load_id:
            marks.commit_run_marks(self._state, run, load_id)   # idempotent: a delivered run's missing marks are written
            if run.status == "awaiting_approval":
                self._state.put_run(bump(replace(run, status="delivered")), run.version)
                log.info("run_delivered run=%s load=%s", run.run_id, load_id)
        return len(load.files)

    def pending_warning(self, load_id: str) -> str | None:
        """The warning line when the load carried its appointment baseline forward (its appointment changes still wait)."""
        load = self._state.get_load(load_id) if _LOAD_ID.fullmatch(load_id) else None
        return PENDING_WARNINGS.get(load.appointments_pending) if load is not None and load.appointments_pending else None

    def reject_load(self, load_id: str, by: str, reason: str) -> Load:
        """The operator refuses a load: it becomes rejected (never approvable) and its run failed with failed_in="approval",
        so a new migration run may start. Load first, then run; a repeat after a crash in between repairs the run."""
        if not _REASON.fullmatch(reason):
            raise ControllerError("BAD_REASON")
        load = self._decidable_load(load_id, by)
        if load.status == "approved":
            raise ControllerError("APPROVAL_IN_PROGRESS")   # approve-load began: only its retry may finish
        if load.status not in ("awaiting_approval", "rejected"):
            raise ControllerError("NOT_AWAITING_APPROVAL")
        if load.status == "awaiting_approval":
            load = bump(replace(load, status="rejected", rejected_by=by, rejected_at=utc_iso(self._now()),
                                rejected_reason=reason))
            self._state.put_load(load, load.version - 1)
        run = self._state.get_run(load.run_id) if load.run_id is not None else None
        if run is not None and run.status not in FINISHED:
            self._state.put_run(bump(replace(run, status="failed", failed_in="approval")), run.version)
        log.warning("load_rejected load=%s reason=%s run=%s", load_id, load.rejected_reason, load.run_id)
        return load

    def _required_run(self, run_id: str | None) -> Run:
        run = self._run(run_id)
        if run is None:
            raise ControllerError("NO_RUN")
        return run

    def resume(self, run_id: str | None) -> Run:
        """An agent_unavailable run back to planning / extracting with a fresh silence clock (conditional put); the running
        service picks it up on its next tick and re-sends the outstanding commands with their same ids. A failed run of
        the active run resumes where it failed (Strategy registry keyed by failed_in, see _RESUME_FAILED)."""
        run = self._required_run(run_id)
        if run.status == "failed":
            resume_failed = self._RESUME_FAILED.get(run.failed_in or "")
            if resume_failed is None:
                raise ControllerError("NOT_RESUMABLE")
            if run.run_id != self._state.get_active_run_id():
                raise ControllerError("NOT_ACTIVE")   # only the active run is moved on by the service
            stored = resume_failed(self, run)
            log.info("run_resumed run=%s status=%s reason=operator failed_in=%s", run.run_id, stored.status, run.failed_in)
            return stored
        if run.status != "agent_unavailable":
            raise ControllerError("NOT_AGENT_UNAVAILABLE")
        stored = bump(resumed(run, self._now()))
        self._state.put_run(stored, run.version)
        log.info("run_resumed run=%s status=%s reason=operator", run.run_id, stored.status)
        return stored

    def _resume_loading(self, run: Run) -> Run:
        """Back to loading with the unloaded batches' load attempts and backoff reset (every batch is still verified:
        nothing is extracted again)."""
        for batch in self._state.batches(run.run_id):
            if batch.loaded_at is None and (batch.load_attempts or batch.load_failed_at is not None):
                self._state.put_batch(bump(replace(batch, load_attempts=0, load_failed_at=None)), batch.version)
        stored = bump(replace(run, status="loading", failed_in=None))
        self._state.put_run(stored, run.version)
        return stored

    def _resume_extracting(self, run: Run) -> Run:
        """Every failed step back to planned with no attempts and no command id (the service sends it with a new id);
        verified and sent steps are untouched. The run goes back to extracting with a fresh silence clock."""
        for batch in self._state.batches(run.run_id):
            failed = [s for s, status in batch.steps.items() if status == "failed"]
            if failed:
                self._state.put_batch(bump(replace(
                    batch, steps={**batch.steps, **{s: "planned" for s in failed}},
                    attempts={**batch.attempts, **{s: 0 for s in failed}},
                    command_ids={s: c for s, c in batch.command_ids.items() if s not in failed},
                    sent_at={s: t for s, t in batch.sent_at.items() if s not in failed})), batch.version)
        stored = bump(replace(run, status="extracting", failed_in=None, last_result_at=self._now()))
        self._state.put_run(stored, run.version)
        return stored

    _RESUME_FAILED = {"loading": _resume_loading, "extracting": _resume_extracting}

    def sync_now(self, full_snapshot: bool = False) -> str:
        """Asks the service loop for a delta cycle now (the sync_request mark, cleared once the loop started that delta).
        full_snapshot: the delta touches every listed patient, ignoring the previous PM snapshot (re-baseline after an
        unusable snapshot; re-extracts every patient). Refused with NO_MIGRATION before the migration was approved."""
        if self._state.get_mark("migration_done") is None:
            raise ControllerError("NO_MIGRATION")
        current = self._state.get_mark("sync_request")
        full = full_snapshot or (current is not None and current.startswith(scheduler.PENDING_FULL))   # full wins
        request = (scheduler.PENDING_FULL if full else scheduler.PENDING) + utc_iso(self._now())
        self._state.set_mark("sync_request", request, current)
        log.info("sync_requested")
        return request

    def pause_schedule(self, by: str) -> str:
        """No interval-triggered delta until resume_schedule (a sync-now request is still honoured: the final delta of a
        cutover freeze). The schedule mark records the time and the operator (compare-and-set). Returns 'paused'."""
        return self._set_schedule(scheduler.PAUSED, by)

    def resume_schedule(self, by: str) -> str:
        return self._set_schedule(scheduler.ACTIVE, by)

    def _set_schedule(self, state: str, by: str) -> str:
        if not _APPROVER.fullmatch(by):
            raise ControllerError("BAD_APPROVER")
        current = self._state.get_mark("schedule")
        self._state.set_mark("schedule", f"{state}|{utc_iso(self._now())}|{by}", current)
        log.info("schedule_%s", state)   # the operator's name is stored with the mark, not logged
        return state

    def fail_run(self, run_id: str | None, reason: str) -> Run:
        """Marks a run failed (conditional put), e.g. for a command the agent can never finish; the reason code is logged with
        the run id. Marks are not touched. A finished run (failed / delivered / empty) is refused."""
        if not _REASON.fullmatch(reason):
            raise ControllerError("BAD_REASON")
        run = self._required_run(run_id)
        if run.status in FINISHED:
            raise ControllerError("RUN_FINISHED")
        load = self._state.get_load(run.load_id) if run.load_id is not None else None
        if run.status == "awaiting_approval" and load is not None and load.status == "approved":
            raise ControllerError("APPROVAL_IN_PROGRESS")
        stored = bump(replace(run, status="failed", failed_in="operator"))
        self._state.put_run(stored, run.version)
        log.warning("run_failed_by_operator run=%s reason=%s previous=%s", run.run_id, reason, run.status)
        return stored
