"""The controller's stages after extraction (the stage seam of service.Controller, keyed by run status):

    loading   one verified batch per tick into the staging database on the box (Box.load_batch), lowest batch first;
              every batch loaded -> building
    building  waits for the operator's `etl-done --etl-run N` (the ETL runs from a workstation against the staging
              database), takes the load id once, then builds the load (loads.build_full_load) -> awaiting_approval

    ctx = StageContext(state, objects, box, time.time, "acme", "bucket", logging.getLogger("oregon_sync.controller.stages"))
    ctl = Controller(state, queue, objects, "acme", "bucket", time.time, new_id, stages=registry(ctx))
Each stage is a Callable[[Run], Run]: it may write batches and load files itself, but the run it returns is stored by the
controller (one writer of the run). Restart-safe: a stage killed at any line re-runs from the stored state. Logs carry ids,
counts and codes only."""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from oregon_sync.controller.box import BoxError, LoadCount
from oregon_sync.controller.items import LOAD_COUNT_FIELDS, Run, bump

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

MAX_LOAD_ATTEMPTS = 3   # consecutive failed loads of one batch before the run is failed


class BoxPort(Protocol):
    def ensure_running(self) -> None: ...

    def load_batch(self, client: str, run_id: str, batch_id: str, patient_profile_ids: Sequence[int],
                   include_reference: bool) -> dict[str, LoadCount]: ...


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
    return {table: dict(zip(LOAD_COUNT_FIELDS, (c.landed, c.loaded, c.nulled))) for table, c in counts.items()}


class LoadingStage:
    """One batch per call, so a tick stays one box load long and progress is stored between batches. A BoxError is
    counted on the batch and retried on the next tick; MAX_LOAD_ATTEMPTS consecutive failures fail the run."""

    def __init__(self, ctx: StageContext):
        self._ctx = ctx

    def __call__(self, run: Run) -> Run:
        ctx = self._ctx
        batches = ctx.state.batches(run.run_id)
        pending = [b for b in batches if b.loaded_at is None]
        if not pending:
            return replace(run, status="building")
        batch = pending[0]
        try:
            ctx.box.ensure_running()
            counts = ctx.box.load_batch(ctx.client, run.run_id, batch.batch_id, batch.patient_profile_ids,
                                        include_reference=batch.batch_id == batches[0].batch_id)
        except BoxError as exc:
            attempts = batch.load_attempts + 1
            ctx.state.put_batch(bump(replace(batch, load_attempts=attempts)), batch.version)
            if attempts >= MAX_LOAD_ATTEMPTS:
                ctx.log.error("stage_load_failed run=%s batch=%s code=%s attempts=%d", run.run_id, batch.batch_id, exc.code,
                              attempts)
                return replace(run, status="failed")
            ctx.log.warning("stage_load_retry run=%s batch=%s code=%s attempt=%d", run.run_id, batch.batch_id, exc.code,
                            attempts)
            return run
        ctx.state.put_batch(bump(replace(batch, loaded_at=ctx.now(), load_attempts=0, load_counts=_counts(counts))),
                            batch.version)
        ctx.log.info("batch_staged run=%s batch=%s remaining=%d", run.run_id, batch.batch_id, len(pending) - 1)
        return run if len(pending) > 1 else replace(run, status="building")


def registry(ctx: StageContext) -> dict[str, Callable[[Run], Run]]:
    """The stages main.py registers with the controller."""
    return {"loading": LoadingStage(ctx)}
