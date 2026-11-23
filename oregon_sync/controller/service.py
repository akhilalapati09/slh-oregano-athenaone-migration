"""The controller loop: starts a run, applies the agent's results (bootstrap ones through bootstrap.Bootstrap), drives the
extract commands, watches the agent's liveness and hands a fully extracted run to the stage seam. All I/O goes through small
ports (queue, object store, state store, clock, id generator); main.py provides the boto3 adapters, tests in-memory fakes.

    ctl = Controller(state, queue, objects, "acme", "bucket", time.time, lambda: uuid.uuid4().hex, stages={})
    ctl.start_run(manifest_sha256=None)      # persists the run and the active pointer, THEN sends the bootstrap commands
    exit_code = ctl.run_forever(stop)        # tick() until stop(): 3 = agent silent, 1 = unexpected error
Ordering (restart-safe at any line): persist -> send, persist -> delete. A StaleState on persist leaves the result message
for redelivery. Logs carry ids, counts, codes and exception class names only."""
from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from oregon_sync.common.protocol import Command, ProtocolError, Result, decode_result
from oregon_sync.controller import marks, planner, results, scheduler
from oregon_sync.controller.scheduler import IN_PROGRESS
from oregon_sync.controller.bootstrap import Bootstrap, Outcome
from oregon_sync.controller.delta_runs import PlanningDeferred
from oregon_sync.controller.items import PHASE_BOOTSTRAP, Batch, Load, PatientState, Run, bump, resumed, utc_iso
from oregon_sync.controller.operator import ControllerError
from oregon_sync.controller.state import StaleState
from oregon_sync.controller.verify import verify_artifact

log = logging.getLogger(__name__)

MAX_MESSAGES = 10
WAIT_S = 20
AGENT_SILENT_S = 7200
WORKING = ("planning", "extracting")
# scheduler.IN_PROGRESS: a run in progress owns the agent and the staging database, no other run may start. agent_unavailable
# is in progress (it waits for the agent or the operator's resume / fail-run); awaiting_approval too (the next delta's
# baseline would be ambiguous until the load is approved or rejected). Finished: delivered, empty, failed.
_SHA256 = re.compile(r"[0-9a-f]{64}")


# ---- ports --------------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Message:
    body: str
    receipt: str


class Queue(Protocol):
    def send(self, command: Command) -> None: ...

    def receive(self, max_messages: int, wait_s: int) -> list[Message]: ...

    def delete(self, receipt: str) -> None: ...


class ObjectStore(Protocol):
    def read(self, key: str) -> bytes: ...

    def keys(self, prefix: str) -> list[str]: ...

    def copy(self, source_key: str, dest_key: str) -> None: ...

    def head_object(self, **kwargs: Any) -> dict: ...  # the S3 call verify_artifact makes

    def modified_at(self, key: str) -> float: ...   # the object's LastModified, epoch seconds (etl-done's staleness check)

    def download(self, key: str, path: Path) -> None: ...   # streamed to a local file (the load builder)

    def upload(self, path: Path, key: str) -> None: ...

    def open(self, key: str) -> contextlib.AbstractContextManager[BinaryIO]: ...   # streamed reads (snapshots, manifests)


class StateStorePort(Protocol):
    def get_run(self, run_id: str) -> Run | None: ...

    def put_run(self, run: Run, expected_version: int | None) -> None: ...

    def batches(self, run_id: str) -> list[Batch]: ...

    def put_batch(self, batch: Batch, expected_version: int | None) -> None: ...

    def set_patients(self, items: Iterable[PatientState]) -> None: ...

    def get_mark(self, name: str) -> str | None: ...

    def set_mark(self, name: str, value: str, expected: str | None) -> None: ...

    def get_load(self, load_id: str) -> Load | None: ...

    def put_load(self, load: Load, expected_version: int | None) -> None: ...

    def get_active_run_id(self) -> str | None: ...

    def set_active_run_id(self, run_id: str, expected: str | None) -> None: ...

    def next_load_id(self) -> str: ...


def _answers_outstanding(run: Run, batches: list[Batch], result: Result) -> bool:
    """True when `result` answers a bootstrap command still outstanding or a step currently sent (same id and kind)."""
    if result.command_id in run.bootstrap:
        return True
    return any(b.steps.get(step) == "sent" and command_id == result.command_id and planner.KIND[step] == result.kind
               for b in batches for step, command_id in b.command_ids.items())


def _merge(batches: list[Batch], changed: Iterable[Batch]) -> list[Batch]:
    by_id = {b.batch_id: b for b in batches} | {b.batch_id: b for b in changed}
    return sorted(by_id.values(), key=lambda b: b.batch_id)


# ---- controller ---------------------------------------------------------------------------------------------------------------

class Controller:
    def __init__(self, state: StateStorePort, queue: Queue, objects: ObjectStore, client: str, bucket: str,
                 now: Callable[[], float], new_id: Callable[[], str], stages: Mapping[str, Callable[[Run], Run]],
                 schedule_hours: int | None = None):
        self._state, self._queue, self._objects = state, queue, objects
        self._bucket = bucket
        self._now, self._new_id = now, new_id
        self._stages = stages
        self._schedule_hours = schedule_hours   # None: the loop never starts a delta by itself
        self._schedule_refused: str | None = None   # the last refused scheduled start (reason/code), logged once
        self._bootstrap = Bootstrap(state, objects, client, bucket, now, new_id)
        self._unstaged: tuple[str, str] | None = None  # (run_id, status) already logged as having no stage

    # ---- start-run --------------------------------------------------------------------------------------------------------

    def start_run(self, manifest_sha256: str | None, phase: str = "migration", full_snapshot: bool = False,
                  request: str | None = None) -> Run:
        """A new migration run owning the agent. Refused with MIGRATION_DONE once a migration load was approved (the
        migration_done mark, written by approve-load), MIGRATION_AWAITING_APPROVAL while a migration run's load waits for
        the operator (approve-load or reject-load first), and RUN_ACTIVE while the active run is not terminal. A migration
        run that failed - in loading, by fail-run, or with a rejected load - can be followed by a new one: no patient's load
        history is written before an approval. A delta run (phase="delta") needs an approved migration (NO_MIGRATION) and
        no run in progress (RUN_ACTIVE); full_snapshot (delta only) touches every listed patient (re-baseline)."""
        if manifest_sha256 is not None and not _SHA256.fullmatch(manifest_sha256):
            raise ControllerError("BAD_MANIFEST_SHA256")
        active_id = self._state.get_active_run_id()
        active = self._state.get_run(active_id) if active_id is not None else None
        if phase == "delta":
            if self._state.get_mark("migration_done") is None or self._state.get_mark("ehr") is None:
                raise ControllerError("NO_MIGRATION")   # a delta asks the EHR from the approved migration's watermark
            if active is not None and active.load_id is not None and active.load_id != self._state.get_mark("last_load"):
                load = self._state.get_load(active.load_id)
                if load is not None and load.status == "approved":   # approve-load stopped before last_load moved
                    raise ControllerError("APPROVAL_IN_PROGRESS")
        elif self._state.get_mark("migration_done") is not None:
            raise ControllerError("MIGRATION_DONE")
        elif active is not None and active.phase == "migration" and active.status == "awaiting_approval":
            raise ControllerError("MIGRATION_AWAITING_APPROVAL")
        if active is not None and active.status in IN_PROGRESS:
            raise ControllerError("RUN_ACTIVE")
        now = self._now()
        kinds = PHASE_BOOTSTRAP[phase]
        commands = {self._new_id(): kind for kind in kinds}
        run_id = "R" + datetime.fromtimestamp(now, UTC).strftime("%Y%m%d%H%M%S")
        run = Run(run_id, phase, "planning", None, utc_iso(now), 0, manifest_sha256, commands,
                  {kind: 1 for kind in kinds}, (), now, {}, now, full_snapshot=full_snapshot and phase == "delta",
                  request=request)
        try:
            self._state.put_run(run, None)
        except StaleState:
            raise ControllerError("RUN_ACTIVE") from None  # another start-run created this run id in the same second
        try:
            self._state.set_active_run_id(run_id, active_id)
        except StaleState:
            log.warning("run_orphaned run=%s reason=concurrent_start_run", run_id)  # never active, nothing sent: inert
            raise ControllerError("RUN_ACTIVE") from None
        for command_id, kind in commands.items():
            self._queue.send(self._bootstrap.command(run, command_id, kind, now))
        log.info("run_started run=%s phase=%s attachments=%s", run_id, run.phase, manifest_sha256 is not None)
        return run

    # ---- the loop ---------------------------------------------------------------------------------------------------------

    def _active_run(self) -> Run | None:
        run_id = self._state.get_active_run_id()
        return self._state.get_run(run_id) if run_id is not None else None

    def _load(self) -> tuple[Run, list[Batch]] | None:
        run = self._active_run()
        return (run, self._state.batches(run.run_id)) if run is not None else None

    def run_forever(self, stop: Callable[[], bool]) -> int:
        """tick() until stop(): 0 stopped, 3 agent judged silent (once, when the run turns agent_unavailable), 1 unexpected error
        (logged by class name; ECS restarts the task and the stored state carries on). A run already agent_unavailable is not
        resumed here: the loop idles on the long poll until the agent answers or the operator runs `resume`."""
        try:
            while not stop():
                code = self.tick()
                if code is not None:
                    return code
        except Exception as exc:  # noqa: BLE001 - class name only (messages can quote data); the exit code reports it
            log.error("controller_stopped code=%s", type(exc).__name__)
            return 1
        return 0

    def tick(self) -> int | None:
        """One iteration: apply the waiting results, move the active run on, then start the next delta when it is due.
        Returns an exit code to stop with, else None."""
        ctx = self._load()
        for message in self._queue.receive(MAX_MESSAGES, WAIT_S):
            ctx = self._handle(message, ctx)
        code = self._advance(*ctx) if ctx is not None else None
        if code is None and self._schedule_hours is not None:
            self._schedule()
        return code

    def _schedule(self) -> None:
        """scheduler.due on the stored marks and the active run (a delta's interval runs from the active delta run's
        start). A sync-now request is cleared (compare-and-set) only after its delta started, so a refusal or a crash in
        between keeps it; a second start is refused while the first run is in progress."""
        active = self._active_run()
        request = self._state.get_mark("sync_request")
        if request is not None and active is not None and active.request == request:
            self._clear_request(request, active.run_id)   # served already (killed before the clear): never run it again
            return
        started = active.started_at if active is not None and active.phase == "delta" else None
        reason = scheduler.due(self._now(), self._state.get_mark("migration_done") is not None,
                               active.status if active is not None else None, started, self._schedule_hours, request,
                               scheduler.is_paused(self._state.get_mark("schedule")))
        if reason is None:
            return
        full = reason == "requested" and request.startswith(scheduler.PENDING_FULL)
        try:
            run = self.start_run(None, "delta", full_snapshot=full, request=request if reason == "requested" else None)
        except (ControllerError, StaleState) as exc:
            refusal = f"{reason}/{getattr(exc, 'code', type(exc).__name__)}"
            if refusal != self._schedule_refused:   # once per state change, not on every tick
                log.warning("delta_not_started reason=%s code=%s", reason, refusal.split("/", 1)[1])
                self._schedule_refused = refusal
            return
        self._schedule_refused = None
        log.info("delta_scheduled run=%s reason=%s full_snapshot=%s", run.run_id, reason, full)
        if reason == "requested":
            self._clear_request(request, run.run_id)

    def _clear_request(self, request: str, run_id: str) -> None:
        try:
            self._state.set_mark("sync_request", scheduler.DONE + utc_iso(self._now()), request)
        except StaleState:
            log.warning("sync_request_changed run=%s action=keep", run_id)   # a newer request: served next time

    def _handle(self, message: Message, ctx: tuple[Run, list[Batch]] | None) -> tuple[Run, list[Batch]] | None:
        try:
            result = decode_result(message.body)
        except ProtocolError as exc:
            log.warning("result_rejected code=%s", exc.code)
            self._queue.delete(message.receipt)
            return ctx
        if (ctx is None or result.run_id != ctx[0].run_id) and self._state.get_active_run_id() == result.run_id:
            ctx = self._load()  # start-run (a separate task) moved the active pointer while this one sat in the long poll
        if ctx is None or result.run_id != ctx[0].run_id:
            log.info("result_ignored run=%s kind=%s reason=not_active", result.run_id, result.kind)
            self._queue.delete(message.receipt)
            return ctx
        run, batches = ctx
        answers = _answers_outstanding(run, batches, result)
        working = run
        if run.status == "agent_unavailable" and answers:
            working = resumed(run, self._now())  # the agent is back: resume and apply in the same conditional write
            log.info("run_resumed run=%s status=%s reason=result", run.run_id, working.status)
        elif run.status not in WORKING:
            log.info("result_ignored run=%s kind=%s reason=%s", result.run_id, result.kind, run.status)
            self._queue.delete(message.receipt)
            return ctx
        try:
            outcome = self._apply(working, batches, result, answers)
            if outcome.run == run and not outcome.batches and not outcome.commands:
                self._queue.delete(message.receipt)  # a late duplicate or an SQS redelivery of an applied result
                return ctx
            for batch in outcome.batches:  # batches before the run: a crash in between is repaired by the redelivery
                self._state.put_batch(batch, None if batch.version == 0 else batch.version - 1)
            stored = bump(outcome.run)
            if stored.status == "empty":   # a delta that touched nothing: no load, no approval - its marks move now
                marks.commit_run_marks(self._state, stored, None)
            self._state.put_run(stored, run.version)
        except StaleState as exc:
            log.warning("stale_state key=%s kind=%s action=keep_message", exc.key[0], result.kind)
            return self._load()
        except PlanningDeferred as exc:   # transient fault while planning a delta: SQS redelivers the result later
            log.warning("result_deferred run=%s kind=%s code=%s action=keep_message", run.run_id, result.kind, exc.code)
            return self._load()
        for command in outcome.commands:
            self._queue.send(command)
        self._queue.delete(message.receipt)
        return stored, _merge(batches, outcome.batches)

    def _apply(self, run: Run, batches: list[Batch], result: Result, answers: bool) -> Outcome:
        if answers:  # only an answer to an outstanding command proves the agent alive; a redelivery does not
            run = replace(run, last_result_at=self._now())
        if result.command_id in run.bootstrap:
            return self._bootstrap.apply(run, batches, result)
        run, changed = results.apply_result(run, batches, result, lambda a: verify_artifact(self._objects, self._bucket, a))
        return Outcome(run, changed, [])

    # ---- moving the run on --------------------------------------------------------------------------------------------------

    def _advance(self, run: Run, batches: list[Batch]) -> int | None:
        now = self._now()
        try:
            outstanding = len(run.bootstrap) + planner.outstanding(batches)
            if run.status in WORKING and outstanding and now - run.last_result_at >= AGENT_SILENT_S:
                self._set_status(run, "agent_unavailable")  # marks untouched: they move only when a load completes
                log.error("agent_silent run=%s outstanding=%d silent_s=%d", run.run_id, outstanding, now - run.last_result_at)
                return 3
            if run.status == "planning" and run.bootstrap and now - run.bootstrap_sent_at > planner.RESEND_AFTER_S:
                self._resend_bootstrap(run, now)
            elif run.status == "extracting":
                self._extract(run, batches, now)
            elif run.status in ("loading", "building"):
                self._run_stage(run)
        except StaleState as exc:
            log.warning("stale_state key=%s action=reload_next_tick", exc.key[0])
        return None

    def _set_status(self, run: Run, status: str) -> Run:
        stored = bump(replace(run, status=status))
        self._state.put_run(stored, run.version)
        log.info("run_status run=%s status=%s", run.run_id, status)
        return stored

    def _resend_bootstrap(self, run: Run, now: float) -> None:
        """Same ids again (the agent's journal answers a finished command from its journal): repairs a lost or unsent command."""
        self._state.put_run(bump(replace(run, bootstrap_sent_at=now)), run.version)
        for command_id, kind in sorted(run.bootstrap.items()):
            self._queue.send(self._bootstrap.command(run, command_id, kind, now))
        log.info("bootstrap_resent run=%s commands=%d", run.run_id, len(run.bootstrap))

    def _extract(self, run: Run, batches: list[Batch], now: float) -> None:
        failed = planner.any_failed(batches)
        if failed:   # `resume` re-plans the failed steps; verified batches are kept
            self._state.put_run(bump(replace(run, status="failed", failed_in="extracting")), run.version)
            log.error("run_failed run=%s steps=%s", run.run_id, ",".join(f"{b}/{s}" for b, s in failed))
            return
        if planner.all_verified(batches):
            self._run_stage(self._set_status(run, "loading"))
            return
        commands, changed = planner.next_commands(run, batches, now, self._new_id, self._bootstrap.patient_ids(run),
                                                  run.manifest_sha256)
        for batch in changed:  # each batch persisted BEFORE its commands are sent; a StaleState stops here
            self._state.put_batch(batch, batch.version - 1)
            for command in (c for c in commands if c.params["batch_id"] == batch.batch_id):
                self._queue.send(command)
        if commands:
            log.info("extracts_sent run=%s commands=%d outstanding=%d", run.run_id, len(commands),
                     planner.outstanding(_merge(batches, changed)))

    def _run_stage(self, run: Run) -> None:
        """Stage seam (M5/M6): the stage registered for the run's status gets the run; a changed run it returns is stored.
        A run that ends `empty` (a delta with nothing to send) has no approval: its marks (marks.commit_run_marks, with its
        empty load as last_load) are committed before the run write - a lost run write re-runs the stage and the marks are
        idempotent. Every other run's marks move with approve-load."""
        stage = self._stages.get(run.status)
        if stage is None:
            if self._unstaged != (run.run_id, run.status):
                log.info("no_stage_configured run=%s status=%s", run.run_id, run.status)
                self._unstaged = (run.run_id, run.status)
            return
        updated = stage(run)
        if updated == run:
            return
        if updated.status == "empty":
            marks.commit_run_marks(self._state, updated, updated.load_id)
        self._state.put_run(bump(replace(updated, version=run.version)), run.version)
        log.info("stage_done run=%s from=%s to=%s", run.run_id, run.status, updated.status)
