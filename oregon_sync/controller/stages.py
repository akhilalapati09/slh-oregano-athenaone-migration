"""The controller's stages after extraction (the stage seam of service.Controller, keyed by run status):

    loading   one verified batch per tick into the staging database on the box (Box.load_batch), lowest batch first;
              every batch loaded -> building
    building  waits for the operator's `etl-done --etl-run N` (the ETL runs from a workstation against the staging
              database), takes the load id once, then builds the load (loads.build_full_load for a migration run,
              delta_loads.build_delta_load for a delta) -> awaiting_approval, or empty for a delta with nothing to send

    ctx = StageContext(state, objects, box, time.time, "acme", "bucket", logging.getLogger("oregon_sync.controller.stages"))
    ctl = Controller(state, queue, objects, "acme", "bucket", time.time, new_id, stages=registry(ctx))
Each stage is a Callable[[Run], Run]: it may write batches and load files itself, but the run it returns is stored by the
controller (one writer of the run). Restart-safe: a stage killed at any line re-runs from the stored state. Nothing but a
programming error escapes a stage: box / AWS / network faults are failed load attempts (loading) or retried / refused
builds (building). Logs carry ids, counts and codes only."""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from botocore import exceptions as bexc

from oregon_sync.controller import delta_loads, loads
from oregon_sync.controller.box import BoxError, LoadCount
from oregon_sync.controller.items import LOAD_COUNT_FIELDS, Run, bump
from oregon_sync.controller.planner import batch_order

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

MAX_LOAD_ATTEMPTS = 4                # consecutive failed loads of one batch before the run is failed
LOAD_BACKOFF_S = (300, 900, 2700)    # wait after the 1st / 2nd / 3rd failed load (SQL Server starting, stage init not run)
BUILD_RETRY_S = (60, 300, 900)  # wait after the 1st / 2nd / every later transient build error
# AWS error codes / exception classes worth retrying later (the same idea as the agent's uploader.is_transient)
TRANSIENT_CODES = frozenset({
    "SlowDown", "RequestTimeout", "InternalError", "ServiceUnavailable", "ExpiredToken", "ExpiredTokenException",
    "RequestExpired", "Throttling", "ThrottlingException", "RequestThrottled", "RequestLimitExceeded",
    "ProvisionedThroughputExceededException", "TransactionConflictException",   # DynamoDB throttles inside a build
})
CONNECTION_ERRORS = (ConnectionError, TimeoutError, bexc.ConnectionError, bexc.HTTPClientError)
LOAD_FAULTS = (BoxError, bexc.ClientError, bexc.BotoCoreError, ConnectionError, TimeoutError)


def fault_code(exc: BaseException) -> str:
    """A stable code to log for a fault: the box's code, the AWS error code, else the exception class name."""
    if isinstance(exc, BoxError):
        return exc.code
    if isinstance(exc, bexc.ClientError):
        return exc.response.get("Error", {}).get("Code", "") or "ClientError"
    return type(exc).__name__


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, bexc.ClientError):
        return fault_code(exc) in TRANSIENT_CODES
    return isinstance(exc, CONNECTION_ERRORS)


class BoxPort(Protocol):
    def ensure_running(self) -> None: ...

    def load_batch(self, client: str, run_id: str, batch_id: str, patient_profile_ids: Sequence[int],
                   include_reference: bool, expect_ehr: bool) -> dict[str, LoadCount]: ...


@dataclass(frozen=True)
class StageContext:
    state: StateStorePort
    objects: ObjectStore
    box: BoxPort
    now: Callable[[], float]
    client: str
    bucket: str
    log: logging.Logger


def _counts(counts: dict[str, LoadCount]) -> dict[str, dict[str, int]]:
    return {table: dict(zip(LOAD_COUNT_FIELDS, (c.landed, c.loaded, c.nulled), strict=True)) for table, c in counts.items()}


class LoadingStage:
    """One batch per call, in the planner's batch order, so a tick stays one box load long and progress is stored between
    batches. The reference tables travel with the lowest batch (as the planner asked the agent); EHR files are expected
    only from a batch whose EHR step was sent (no PM PatientId in a batch: nothing extracted). A BoxError or an AWS /
    network error is a failed attempt, counted on the batch with its time; the next attempt waits LOAD_BACKOFF_S; the
    MAX_LOAD_ATTEMPTS-th consecutive failure fails the run (failed_in="loading": `resume` can send it back)."""

    def __init__(self, ctx: StageContext):
        self._ctx = ctx

    def __call__(self, run: Run) -> Run:
        ctx = self._ctx
        batches = sorted(ctx.state.batches(run.run_id), key=lambda b: batch_order(b.batch_id))
        pending = [b for b in batches if b.loaded_at is None]
        if not pending:
            return replace(run, status="building")
        batch = pending[0]
        if batch.load_attempts >= MAX_LOAD_ATTEMPTS:   # killed after the last failed attempt, before the run write
            return replace(run, status="failed", failed_in="loading")
        if batch.load_failed_at is not None and ctx.now() < batch.load_failed_at + LOAD_BACKOFF_S[batch.load_attempts - 1]:
            return run
        try:
            ctx.box.ensure_running()
            counts = ctx.box.load_batch(ctx.client, run.run_id, batch.batch_id, batch.patient_profile_ids,
                                        include_reference=batch.batch_id == batches[0].batch_id,
                                        expect_ehr="ehr" in batch.command_ids)
        except LOAD_FAULTS as exc:
            attempts, code = batch.load_attempts + 1, fault_code(exc)
            ctx.state.put_batch(bump(replace(batch, load_attempts=attempts, load_failed_at=ctx.now())), batch.version)
            if attempts >= MAX_LOAD_ATTEMPTS:
                ctx.log.error("stage_load_failed run=%s batch=%s code=%s attempts=%d", run.run_id, batch.batch_id, code,
                              attempts)
                return replace(run, status="failed", failed_in="loading")
            ctx.log.warning("stage_load_retry run=%s batch=%s code=%s attempt=%d", run.run_id, batch.batch_id, code,
                            attempts)
            return run
        ctx.state.put_batch(bump(replace(batch, loaded_at=ctx.now(), load_attempts=0, load_failed_at=None,
                                         load_counts=_counts(counts))), batch.version)
        ctx.log.info("batch_staged run=%s batch=%s remaining=%d", run.run_id, batch.batch_id, len(pending) - 1)
        return run if len(pending) > 1 else replace(run, status="building")


class BuildingStage:
    """Waits (logged once per run) until the operator's etl-done stored run.etl_run; then returns the run with a load id
    from the state store's counter (stored by the controller BEFORE any file is written, so a re-run reuses it); then
    builds the load and returns the run awaiting_approval. A transient AWS / network error is retried on a later tick after
    BUILD_RETRY_S; a LoadError (e.g. EXPORT_FILE_MISSING) or a permanent AWS / local I/O error refuses the build: logged
    once and stored on the run (build_refused, shown by `status`), not retried until the operator fixes the cause and runs
    etl-done again (the same or a newer ETL run), which clears it. A load already rejected (reject-load killed after the
    load write) fails the run in approval."""

    def __init__(self, ctx: StageContext):
        self._ctx = ctx
        self._waiting: str | None = None                       # run id already logged as waiting for etl-done
        self._retry: tuple[tuple, int, float] | None = None    # (attempt, transient failures, not before)

    def __call__(self, run: Run) -> Run:
        ctx = self._ctx
        if run.etl_run is None:
            if self._waiting != run.run_id:
                ctx.log.info("stage_waiting run=%s for=etl-done", run.run_id)
                self._waiting = run.run_id
            return run
        if run.load_id is None:
            load_id = ctx.state.next_load_id()
            ctx.log.info("load_id_assigned run=%s load=%s", run.run_id, load_id)
            return replace(run, load_id=load_id)
        if run.build_refused is not None:
            return run
        attempt = (run.run_id, run.load_id, run.etl_run, run.version)
        failures = 0
        if self._retry is not None and self._retry[0] == attempt:
            failures = self._retry[1]
            if ctx.now() < self._retry[2]:
                return run
        build = delta_loads.build_delta_load if run.phase == "delta" else loads.build_full_load
        try:
            load = build(ctx, run)
        except loads.LoadError as exc:
            return self._refuse(run, attempt, exc.code, exc.file)
        except (bexc.ClientError, bexc.BotoCoreError, OSError) as exc:
            if not is_transient(exc):
                return self._refuse(run, attempt, fault_code(exc), "")
            wait = BUILD_RETRY_S[min(failures, len(BUILD_RETRY_S) - 1)]
            self._retry = (attempt, failures + 1, ctx.now() + wait)
            ctx.log.warning("load_build_retry run=%s load=%s code=%s failures=%d wait_s=%d", run.run_id, run.load_id,
                            fault_code(exc), failures + 1, wait)
            return run
        self._retry = None
        if load.status == "rejected":
            return replace(run, status="failed", failed_in="approval")
        if load.status == "empty":   # a delta with nothing to send: no approval, the seam moves the marks
            return replace(run, status="empty")
        return replace(run, status="awaiting_approval")

    def _refuse(self, run: Run, attempt: tuple, code: str, file: str) -> Run:
        self._ctx.log.error("load_refused run=%s load=%s etl_run=%d code=%s file=%s", run.run_id, run.load_id, run.etl_run,
                            code, file)
        self._retry = None
        return replace(run, build_refused=code)


def registry(ctx: StageContext) -> dict[str, Callable[[Run], Run]]:
    """The stages main.py registers with the controller."""
    return {"loading": LoadingStage(ctx), "building": BuildingStage(ctx)}
