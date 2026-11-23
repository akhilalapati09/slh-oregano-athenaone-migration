"""Unit tests for oregon_sync/controller/stages.py: stage `loading` (one batch into staging per tick) and stage `building`
(waits for the operator's etl-done, then builds the load), over the in-memory fakes (tests/fakes.py). Synthetic data only.
   py -m pytest oregon_sync/controller/tests/test_stages.py -q"""
from __future__ import annotations

import dataclasses
import logging

import pytest

from oregon_sync.controller import stages
from oregon_sync.controller.box import BoxError
from oregon_sync.controller.items import Batch, Run
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox

RUN_ID = "R20261123120000"


def loading_run(env, batches: int = 3, status: str = "loading") -> Run:
    """A run whose batches are all verified, stored in the fake state; batch n holds patients 900n01..900n02."""
    run = Run(RUN_ID, "migration", status, None, "2026-11-23T12:00:00Z", 5, pending_marks={"pm": RUN_ID})
    env.state.runs[RUN_ID] = run
    env.state.active = RUN_ID
    for n in range(1, batches + 1):
        batch = Batch(RUN_ID, f"B{n:04d}", (900000 + 100 * n + 1, 900000 + 100 * n + 2), {"pm": "verified", "ehr": "verified"},
                      {}, {}, {}, 3)
        env.state.batch_map[(RUN_ID, batch.batch_id)] = batch
    return run


@pytest.fixture
def box():
    return FakeBox()


@pytest.fixture
def ctx(env, box):
    return stages.StageContext(env.state, env.objects, box, env.clock, CLIENT, BUCKET, logging.getLogger("test.stages"))


# ---- stage loading ------------------------------------------------------------------------------------------------------------

def test_loading_loads_one_batch_per_tick_in_order_and_persists_loaded_at(env, ctx, box):
    run = loading_run(env)
    stage = stages.LoadingStage(ctx)
    assert stage(run) == run                                # one batch, the run itself unchanged
    assert box.loads == [("B0001", (900101, 900102), True)] and box.ensured == 1
    first = env.state.batches(RUN_ID)[0]
    assert (first.loaded_at, first.load_attempts, first.version) == (env.clock.t, 0, 4)
    assert first.load_counts == {"PatientProfile": {"landed": 2, "loaded": 2, "nulled": 0},
                                 "ehr_s01_problems": {"landed": 2, "loaded": 2, "nulled": 1}}
    assert [b.loaded_at for b in env.state.batches(RUN_ID)[1:]] == [None, None]
    env.clock.t += 30
    stage(run)
    assert box.loads[1] == ("B0002", (900201, 900202), False)   # reference tables with the lowest batch only
    assert env.state.batches(RUN_ID)[1].loaded_at == env.clock.t


def test_loading_moves_to_building_once_the_last_batch_is_loaded(env, ctx, box):
    run = loading_run(env, batches=2)
    stage = stages.LoadingStage(ctx)
    assert stage(run).status == "loading"
    assert stage(run) == dataclasses.replace(run, status="building")
    assert [b[0] for b in box.loads] == ["B0001", "B0002"]
    assert stage(run).status == "building" and len(box.loads) == 2   # nothing left to load: no box call


def test_loading_box_error_is_retried_next_tick_then_the_run_fails_after_max_attempts(env, ctx, box, caplog):
    run = loading_run(env)
    box.fail = [BoxError("SSM_FAILED"), BoxError("BOX_NOT_READY"), BoxError("SQL_FAILED", "PatientProfile")]
    stage = stages.LoadingStage(ctx)
    with caplog.at_level("INFO", logger="test.stages"):
        assert stage(run) == run and env.state.batches(RUN_ID)[0].load_attempts == 1
        assert stage(run) == run and env.state.batches(RUN_ID)[0].load_attempts == 2
        assert stage(run) == dataclasses.replace(run, status="failed")
    assert stages.MAX_LOAD_ATTEMPTS == 3 and [b[0] for b in box.loads] == ["B0001"] * 3
    assert env.state.batches(RUN_ID)[0].loaded_at is None
    assert "code=SSM_FAILED" in caplog.text and "stage_load_failed run=R20261123120000 batch=B0001 code=SQL_FAILED" in caplog.text
    assert "9001" not in caplog.text                         # no patient ids in logs


def test_loading_success_resets_the_consecutive_failure_counter(env, ctx, box):
    run = loading_run(env)
    box.fail = [BoxError("SSM_FAILED"), BoxError("SSM_FAILED")]
    stage = stages.LoadingStage(ctx)
    stage(run)
    stage(run)
    assert stage(run) == run                                 # third try succeeds
    assert env.state.batches(RUN_ID)[0].load_attempts == 0 and env.state.batches(RUN_ID)[0].loaded_at is not None


def test_loading_killed_after_the_box_load_reloads_the_same_batch(env, ctx, box):
    run = loading_run(env)
    env.state.crash_on.add("put_batch")                      # the task dies after the box loaded B0001, before the write
    with pytest.raises(RuntimeError):
        stages.LoadingStage(ctx)(run)
    stages.LoadingStage(ctx)(run)                            # restarted: B0001 again (the box load is idempotent)
    assert [b[0] for b in box.loads] == ["B0001", "B0001"] and env.state.batches(RUN_ID)[0].loaded_at is not None


def test_loading_through_the_controller_reaches_building(env, ctx, box):
    loading_run(env, batches=2)
    ctl = env.controller(stages.registry(ctx))
    ctl.tick()
    ctl.tick()
    assert env.state.runs[RUN_ID].status == "building" and len(box.loads) == 2
