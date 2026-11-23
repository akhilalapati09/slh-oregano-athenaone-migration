"""Unit tests for oregon_sync/controller/stages.py: stage `loading` (one batch into staging per tick) and stage `building`
(waits for the operator's etl-done, then builds the load), over the in-memory fakes (tests/fakes.py). Synthetic data only.
   py -m pytest oregon_sync/controller/tests/test_stages.py -q"""
from __future__ import annotations

import dataclasses
import logging

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError, ReadTimeoutError

from oregon_sync.controller import stages
from oregon_sync.controller.box import BoxError
from oregon_sync.controller.items import Batch, Load, Run
from oregon_sync.controller.tests import test_loads
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, FakeBox

RUN_ID = "R20261123120000"


def loading_run(env, batches: int = 3, status: str = "loading", ids=None) -> Run:
    """A run whose batches are all verified, stored in the fake state; batch n holds patients 900n01..900n02."""
    run = Run(RUN_ID, "migration", status, None, "2026-11-23T12:00:00Z", 5, pending_marks={"pm": RUN_ID})
    env.state.runs[RUN_ID] = run
    env.state.active = RUN_ID
    for n, batch_id in enumerate(ids or [f"B{n:04d}" for n in range(1, batches + 1)], start=1):
        batch = Batch(RUN_ID, batch_id, (900000 + 100 * n + 1, 900000 + 100 * n + 2), {"pm": "verified", "ehr": "verified"},
                      {}, {"pm": f"c{n}p", "ehr": f"c{n}e"}, {}, 3)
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
    assert box.loads == [("B0001", (900101, 900102), True, True)] and box.ensured == 1
    first = env.state.batches(RUN_ID)[0]
    assert (first.loaded_at, first.load_attempts, first.version) == (env.clock.t, 0, 4)
    assert first.load_counts == {"PatientProfile": {"landed": 2, "loaded": 2, "nulled": 0},
                                 "ehr_s01_problems": {"landed": 2, "loaded": 2, "nulled": 1}}
    assert [b.loaded_at for b in env.state.batches(RUN_ID)[1:]] == [None, None]
    env.clock.t += 30
    stage(run)
    assert box.loads[1] == ("B0002", (900201, 900202), False, True)   # reference tables with the lowest batch only
    assert env.state.batches(RUN_ID)[1].loaded_at == env.clock.t


def test_loading_follows_the_planner_batch_order_and_expects_ehr_files_only_where_ehr_was_extracted(env, ctx, box):
    run = loading_run(env, ids=["B10000", "B9999"])          # zero-padded ids: shorter is lower, as the planner orders
    batch = env.state.batch_map[(RUN_ID, "B10000")]
    env.state.batch_map[(RUN_ID, "B10000")] = dataclasses.replace(batch, command_ids={"pm": "c1p"})  # no PM ids: no EHR
    stage = stages.LoadingStage(ctx)
    stage(run)
    stage(run)
    assert [(b[0], b[2], b[3]) for b in box.loads] == [("B9999", True, True), ("B10000", False, False)]


def test_loading_moves_to_building_once_the_last_batch_is_loaded(env, ctx, box):
    run = loading_run(env, batches=2)
    stage = stages.LoadingStage(ctx)
    assert stage(run).status == "loading"
    assert stage(run) == dataclasses.replace(run, status="building")
    assert [b[0] for b in box.loads] == ["B0001", "B0002"]
    assert stage(run).status == "building" and len(box.loads) == 2   # nothing left to load: no box call


def test_loading_box_error_is_retried_after_backoff_then_the_run_fails_after_max_attempts(env, ctx, box, caplog):
    run = loading_run(env)
    box.fail = [BoxError("SSM_FAILED"), BoxError("BOX_NOT_READY"), BoxError("SSM_FAILED"),
                BoxError("SQL_FAILED", "PatientProfile")]
    stage = stages.LoadingStage(ctx)
    with caplog.at_level("INFO", logger="test.stages"):
        assert stage(run) == run and env.state.batches(RUN_ID)[0].load_attempts == 1
        assert env.state.batches(RUN_ID)[0].load_failed_at == env.clock.t
        env.clock.t += stages.LOAD_BACKOFF_S[0]
        assert stage(run) == run and env.state.batches(RUN_ID)[0].load_attempts == 2
        env.clock.t += stages.LOAD_BACKOFF_S[1]
        assert stage(run) == run and env.state.batches(RUN_ID)[0].load_attempts == 3
        env.clock.t += stages.LOAD_BACKOFF_S[2]
        assert stage(run) == dataclasses.replace(run, status="failed", failed_in="loading")
    assert stages.MAX_LOAD_ATTEMPTS == 4 and [b[0] for b in box.loads] == ["B0001"] * 4
    assert env.state.batches(RUN_ID)[0].loaded_at is None
    assert "code=SSM_FAILED" in caplog.text and "stage_load_failed run=R20261123120000 batch=B0001 code=SQL_FAILED" in caplog.text
    assert "9001" not in caplog.text                         # no patient ids in logs


def test_loading_success_resets_the_consecutive_failure_counter(env, ctx, box):
    run = loading_run(env)
    box.fail = [BoxError("SSM_FAILED"), BoxError("SSM_FAILED")]
    stage = stages.LoadingStage(ctx)
    stage(run)
    env.clock.t += 3600
    stage(run)
    env.clock.t += 3600
    assert stage(run) == run                                 # third try succeeds
    batch = env.state.batches(RUN_ID)[0]
    assert (batch.load_attempts, batch.load_failed_at) == (0, None) and batch.loaded_at is not None


def test_loading_waits_out_the_backoff_before_the_next_attempt(env, ctx, box):
    run = loading_run(env)
    box.fail = [BoxError("SSM_FAILED"), BoxError("SSM_FAILED"), BoxError("SSM_FAILED")]
    stage = stages.LoadingStage(ctx)
    stage(run)
    assert stages.LOAD_BACKOFF_S == (300, 900, 2700)         # 5, 15, 45 minutes after the 1st, 2nd, 3rd failure
    env.clock.t += 299
    assert stage(run) == run and len(box.loads) == 1 and box.ensured == 1   # still waiting: no box call at all
    env.clock.t += 1
    stage(run)
    assert len(box.loads) == 2
    env.clock.t += 899
    stage(run)
    assert len(box.loads) == 2
    env.clock.t += 1
    stage(run)
    assert len(box.loads) == 3
    env.clock.t += 2699
    stage(run)
    assert len(box.loads) == 3
    env.clock.t += 1
    stage(run)
    assert len(box.loads) == 4 and env.state.batches(RUN_ID)[0].loaded_at == env.clock.t


@pytest.mark.parametrize("error,code", [
    (ClientError({"Error": {"Code": "InvalidInstanceId"}}, "SendCommand"), "InvalidInstanceId"),
    (ClientError({"Error": {"Code": "ThrottlingException"}}, "DescribeInstances"), "ThrottlingException"),
    (EndpointConnectionError(endpoint_url="https://ssm.example"), "EndpointConnectionError"),
    (NoCredentialsError(), "NoCredentialsError"),
])
def test_loading_counts_an_aws_error_as_a_failed_attempt_with_its_code(env, ctx, box, caplog, error, code):
    run = loading_run(env)
    box.fail = [error]
    with caplog.at_level("INFO", logger="test.stages"):
        assert stages.LoadingStage(ctx)(run) == run
    assert env.state.batches(RUN_ID)[0].load_attempts == 1 and f"code={code} attempt=1" in caplog.text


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


# ---- stage building -----------------------------------------------------------------------------------------------------------

def building_run(env, etl_run=None, load_id=None) -> Run:
    run = Run(RUN_ID, "migration", "building", load_id, "2026-11-23T12:00:00Z", 9, pending_marks={"pm": RUN_ID},
              etl_run=etl_run)
    env.state.runs[RUN_ID] = run
    env.state.active = RUN_ID
    return run


def test_building_waits_for_etl_done_and_logs_it_once(env, ctx, caplog):
    run = building_run(env)
    stage = stages.BuildingStage(ctx)
    with caplog.at_level("INFO", logger="test.stages"):
        assert stage(run) == run and stage(run) == run and stage(run) == run
    assert caplog.text.count("stage_waiting run=R20261123120000 for=etl-done") == 1
    assert env.state.load_counter == 0 and env.objects.data == {}


def test_building_takes_the_load_id_once_before_any_file_is_written(env, ctx):
    test_loads.put_export(env)
    test_loads.put_batches(env)
    run = building_run(env, etl_run=7)
    stage = stages.BuildingStage(ctx)
    with_id = stage(run)
    assert with_id == dataclasses.replace(run, load_id="L001") and env.state.load_counter == 1
    assert env.objects.keys(f"{CLIENT}/athena-loads/") == []                # the controller stores the id first
    built = stage(with_id)
    assert built == dataclasses.replace(with_id, status="awaiting_approval") and env.state.load_counter == 1
    assert env.state.loads["L001"].status == "awaiting_approval"


def test_building_retries_a_refused_build_after_etl_done_repeats_the_same_etl_run(env, ctx):
    test_loads.put_export(env, skip=("clientrecordnumber",))
    test_loads.put_batches(env)
    run = building_run(env, etl_run=7, load_id="L001")
    stage = stages.BuildingStage(ctx)
    refused = stage(run)
    assert refused == dataclasses.replace(run, build_refused="EXPORT_FILE_MISSING") and env.state.loads == {}
    assert stages.BuildingStage(ctx)(refused) == refused     # persisted: a restarted stage does not rebuild either
    test_loads.put_export(env)                               # the operator re-copies the file and repeats etl-done 7
    retried = dataclasses.replace(refused, build_refused=None, version=run.version + 1)   # what etl-done stores
    assert stage(retried).status == "awaiting_approval"


def transient_errors():
    return [ClientError({"Error": {"Code": "SlowDown"}}, "GetObject"), ReadTimeoutError(endpoint_url="https://s3.example"),
            ConnectionResetError("reset")]


@pytest.mark.parametrize("error", transient_errors(), ids=["SlowDown", "ReadTimeoutError", "ConnectionResetError"])
def test_building_retries_a_transient_error_later_with_backoff(env, ctx, caplog, error):
    test_loads.put_export(env)
    test_loads.put_batches(env)
    run = building_run(env, etl_run=7, load_id="L001")
    real, calls = env.objects.download, []

    def flaky(key, path):
        calls.append(key)
        if len(calls) <= 2:
            raise error
        real(key, path)

    env.objects.download = flaky
    stage = stages.BuildingStage(ctx)
    with caplog.at_level("INFO", logger="test.stages"):
        assert stage(run) == run                             # transient: nothing escapes the stage
        assert stage(run) == run and len(calls) == 1         # not before the backoff
        env.clock.t += stages.BUILD_RETRY_S[0]
        assert stage(run) == run and len(calls) == 2         # second transient failure: a longer wait
        env.clock.t += stages.BUILD_RETRY_S[0]
        assert stage(run) == run and len(calls) == 2
        env.clock.t += stages.BUILD_RETRY_S[1]
        assert stage(run).status == "awaiting_approval"
    assert "load_build_retry run=R20261123120000 load=L001" in caplog.text and "load_refused" not in caplog.text


@pytest.mark.parametrize("error,code", [
    (ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject"), "AccessDenied"),
    (NoCredentialsError(), "NoCredentialsError"),
    (OSError(28, "No space left on device"), "OSError"),
])
def test_building_refuses_a_permanent_error_once(env, ctx, caplog, error, code):
    test_loads.put_export(env)
    test_loads.put_batches(env)
    run = building_run(env, etl_run=7, load_id="L001")

    def broken(key, path):
        raise error

    env.objects.download = broken
    stage = stages.BuildingStage(ctx)
    with caplog.at_level("INFO", logger="test.stages"):
        refused = stage(run)
        assert refused == dataclasses.replace(run, build_refused=code) and stage(refused) == refused
    assert caplog.text.count(f"load_refused run=R20261123120000 load=L001 etl_run=7 code={code}") == 1


def test_building_refuses_a_missing_export_and_waits_for_a_newer_etl_run(env, ctx, caplog):
    test_loads.put_export(env, skip=("clientrecordnumber",))
    test_loads.put_batches(env)
    run = building_run(env, etl_run=7, load_id="L001")
    stage = stages.BuildingStage(ctx)
    downloads = []
    real = env.objects.download
    env.objects.download = lambda key, path: (downloads.append(key), real(key, path))
    with caplog.at_level("INFO", logger="test.stages"):
        refused = stage(run)
        assert stage(refused) == refused                                     # refused once, not retried every tick
    assert caplog.text.count("load_refused run=R20261123120000 load=L001 etl_run=7 code=EXPORT_FILE_MISSING "
                             "file=clientrecordnumber.csv") == 1
    assert env.state.loads == {} and downloads == []
    test_loads.put_export(env)                                               # the operator re-exports as ETL run 8
    for key in [k for k in env.objects.data if k.startswith(f"{CLIENT}/extracts/run_7/")]:
        env.objects.data[key.replace("run_7", "run_8")] = env.objects.data[key]
    built = stage(dataclasses.replace(refused, etl_run=8, build_refused=None))
    assert built.status == "awaiting_approval" and built.build_refused is None


def test_building_through_the_controller_commits_marks_only_with_the_built_load(env, ctx):
    test_loads.put_export(env)
    test_loads.put_batches(env)
    building_run(env)
    ctl = env.controller(stages.registry(ctx))
    ctl.tick()
    assert env.state.runs[RUN_ID].status == "building" and env.state.marks == {}
    env.state.runs[RUN_ID] = dataclasses.replace(env.state.runs[RUN_ID], etl_run=7)
    ctl.tick()                                                               # the load id is stored
    assert env.state.runs[RUN_ID].load_id == "L001" and "pm" not in env.state.marks and env.state.loads == {}
    ctl.tick()                                                               # built
    run = env.state.runs[RUN_ID]
    assert run.status == "awaiting_approval" and env.state.loads["L001"].status == "awaiting_approval"
    assert env.state.marks == {}                                             # marks move on approval only


# ---- M5 re-review follow-ups ------------------------------------------------------------------------------------------------

def test_loading_a_batch_already_at_max_attempts_fails_the_run_without_a_box_call(env, ctx, box):
    run = loading_run(env)                                   # killed after the last failed attempt, before the run write
    batch = env.state.batch_map[(RUN_ID, "B0001")]
    env.state.batch_map[(RUN_ID, "B0001")] = dataclasses.replace(batch, load_attempts=stages.MAX_LOAD_ATTEMPTS,
                                                                 load_failed_at=env.clock.t)
    assert stages.LoadingStage(ctx)(run) == dataclasses.replace(run, status="failed", failed_in="loading")
    assert box.loads == [] and box.ensured == 0


def test_building_a_run_whose_load_was_rejected_fails_it_in_approval(env, ctx):
    run = building_run(env, etl_run=7, load_id="L001")      # reject-load killed after the load write
    env.state.loads["L001"] = Load("L001", "rejected", {"demographicsmatch.csv": 4}, None, None, 2, RUN_ID)
    assert stages.BuildingStage(ctx)(run) == dataclasses.replace(run, status="failed", failed_in="approval")


@pytest.mark.parametrize("code", ["ProvisionedThroughputExceededException", "ThrottlingException", "RequestLimitExceeded"])
def test_building_retries_a_dynamodb_throttle(env, ctx, code):
    test_loads.put_export(env)
    test_loads.put_batches(env)
    run = building_run(env, etl_run=7, load_id="L001")
    real, calls = env.state.get_load, []

    def throttled(load_id):
        calls.append(load_id)
        if len(calls) == 1:
            raise ClientError({"Error": {"Code": code}}, "GetItem")
        return real(load_id)

    env.state.get_load = throttled
    stage = stages.BuildingStage(ctx)
    assert stage(run) == run                                 # retried later, not refused
    env.clock.t += stages.BUILD_RETRY_S[0]
    assert stage(run).status == "awaiting_approval"


# ---- final review minor 7l -----------------------------------------------------------------------------------------------

def test_loading_counts_an_unexpected_exception_as_a_failed_attempt_named_by_its_class(env, ctx, box, caplog):
    run = loading_run(env, batches=1)
    box.fail = [KeyError("synthetic")] * stages.MAX_LOAD_ATTEMPTS
    stage = stages.LoadingStage(ctx)
    with caplog.at_level("WARNING", logger="test.stages"):
        assert stage(run) == run
    batch = env.state.batches(RUN_ID)[0]
    assert (batch.load_attempts, batch.load_failed_at, batch.loaded_at) == (1, env.clock.t, None)
    text = " | ".join(caplog.messages)
    assert "code=KeyError at=oregon_sync.controller.tests.fakes:" in text and "synthetic" not in text   # no message
    for backoff in stages.LOAD_BACKOFF_S:
        env.clock.t += backoff
        run = stage(run)
    assert (run.status, run.failed_in) == ("failed", "loading")
