"""Unit tests for oregon_sync/controller/operator.py: status and approve-load over the in-memory fakes (tests/fakes.py).
Synthetic data only; no network.
   py -m pytest oregon_sync/controller/tests/test_operator.py -q"""
from __future__ import annotations

import dataclasses

import pytest

from oregon_sync.controller.items import Load, Run
from oregon_sync.controller.operator import ControllerError
from oregon_sync.controller.state import StaleState
from oregon_sync.controller.tests.fakes import CLIENT, OLD_MARKS, bootstrap, run_of, silence

# ---- status -------------------------------------------------------------------------------------------------------------------

def test_status_reports_counts_of_active_run(env):
    env.state.marks = dict(OLD_MARKS)
    bootstrap(env)
    lines = env.operator().status(None)
    text = "\n".join(lines)
    assert lines[0] == "run=R20261123120000 phase=migration status=extracting started_at=2026-11-23T12:00:00Z"
    assert "batches=1" in text and "step=pm sent=1" in text and "step=ehr sent=1" in text
    assert "outstanding_commands=2 bootstrap_outstanding=0" in text
    assert "bootstrap_done=list_patients,ping,snapshot_ehr_mark,snapshot_pm" in text
    assert f"mark_pm={OLD_MARKS['pm']} mark_ehr={OLD_MARKS['ehr']} mark_migration_done=None pending_marks=ehr,pm" in text
    assert "outstanding_steps=B0001/pm,B0001/ehr" in text and "outstanding_bootstrap=none" in text
    assert "9000" not in text and "PMX" not in text   # no patient ids


def test_status_of_named_and_missing_runs(env):
    bootstrap(env)
    assert env.operator().status("R20261123120000")[0].startswith("run=R20261123120000 ")
    with pytest.raises(ControllerError) as err:
        env.operator().status("R19990101000000")
    assert err.value.code == "NO_RUN"
    env.state.active = None
    assert env.operator().status(None)[0] == "run=none"


# ---- approve-load -------------------------------------------------------------------------------------------------------------

def awaiting(env, load_id: str, status: str = "awaiting_approval") -> None:
    env.state.loads[load_id] = Load(load_id, status, {"patients.csv": 2}, None, None, 4)


def test_approve_load_copies_only_that_load(env):
    for load_id in ("L001", "L002", "L0010"):       # L0010 shares the L001 prefix without its trailing slash
        awaiting(env, load_id)
        for name in ("patients.csv", "sub/encounters.csv"):
            env.objects.put(f"{CLIENT}/athena-loads/{load_id}/{name}", f"synthetic {load_id} {name}".encode())
    env.objects.put(f"{CLIENT}/athena-loads/L001/approved/patients.csv", b"earlier partial copy")
    copied = env.operator().approve_load("L001", "Ops Reviewer")
    assert copied == 2
    assert env.objects.copies == [
        (f"{CLIENT}/athena-loads/L001/patients.csv", f"{CLIENT}/athena-loads/L001/approved/patients.csv"),
        (f"{CLIENT}/athena-loads/L001/sub/encounters.csv", f"{CLIENT}/athena-loads/L001/approved/sub/encounters.csv"),
    ]
    assert not any(k.startswith(f"{CLIENT}/athena-loads/L002/approved/") for k in env.objects.data)
    assert not any(k.startswith(f"{CLIENT}/athena-loads/L0010/approved/") for k in env.objects.data)
    load = env.state.loads["L001"]
    assert (load.status, load.approved_by, load.approved_at, load.version) == (
        "approved", "Ops Reviewer", "2026-11-23T12:00:00Z", 5)
    assert env.state.loads["L002"].status == "awaiting_approval" and env.state.loads["L0010"].status == "awaiting_approval"


@pytest.mark.parametrize("load_id,by,status,code", [
    ("L001", "Ops Reviewer", "building", "NOT_AWAITING_APPROVAL"),
    ("L001", "Ops Reviewer", "approved", "NOT_AWAITING_APPROVAL"),
    ("L009", "Ops Reviewer", None, "NO_LOAD"),
    ("L001", "x" * 65, "awaiting_approval", "BAD_APPROVER"),
    ("L001", "", "awaiting_approval", "BAD_APPROVER"),
    ("L001", "name; rm -rf", "awaiting_approval", "BAD_APPROVER"),
    ("../L001", "Ops Reviewer", "awaiting_approval", "BAD_LOAD_ID"),
])
def test_approve_load_refusals_change_nothing(env, load_id, by, status, code):
    if status is not None:
        awaiting(env, "L001", status)
    env.objects.put(f"{CLIENT}/athena-loads/L001/patients.csv", b"synthetic")
    before = dict(env.state.loads)
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load(load_id, by)
    assert err.value.code == code
    assert env.objects.copies == [] and env.state.loads == before


def test_approve_load_with_no_files_is_refused(env):
    awaiting(env, "L001")
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "EMPTY_LOAD"


def test_approve_load_status_changes_only_after_every_copy(env):
    awaiting(env, "L001")
    for name in ("a.csv", "b.csv"):
        env.objects.put(f"{CLIENT}/athena-loads/L001/{name}", b"synthetic")
    real_copy = env.objects.copy

    def flaky_copy(source_key, dest_key):
        if source_key.endswith("b.csv") and not flaky_copy.failed:
            flaky_copy.failed = True
            raise ConnectionError("network")
        real_copy(source_key, dest_key)

    flaky_copy.failed = False
    env.objects.copy = flaky_copy
    with pytest.raises(ConnectionError):
        env.operator().approve_load("L001", "Ops Reviewer")
    assert env.state.loads["L001"].status == "awaiting_approval"
    assert env.operator().approve_load("L001", "Ops Reviewer") == 2      # the retry is safe
    assert env.state.loads["L001"].status == "approved"


# ---- resume and fail-run ------------------------------------------------------------------------------------------------------

def test_status_lists_outstanding_bootstrap_kinds_and_steps_by_id_only(env):
    env.controller().start_run(None)
    text = "\n".join(env.operator().status(None))
    assert "outstanding_bootstrap=list_patients,ping,snapshot_ehr_mark,snapshot_pm" in text
    assert "outstanding_steps=none" in text


def test_resume_command_restarts_an_unavailable_run_with_its_command_ids(env):
    ctl = bootstrap(env)
    batch = env.state.batches(run_of(env).run_id)[0]
    assert silence(env, ctl) == 3
    run = env.operator().resume(None)
    assert run.status == "extracting" and run_of(env) == run and run.last_result_at == env.clock.t
    sent = len(env.queue.sent)
    ctl.tick()
    resent = env.queue.sent[sent:]
    assert {c.command_id for c in resent} == set(batch.command_ids.values())   # same ids: idempotent through the journal
    env.agent.answer()
    ctl.tick()
    assert run_of(env).status == "loading"


def test_resume_command_during_bootstrap_goes_back_to_planning(env):
    ctl = env.controller()
    ctl.start_run(None)
    ids = dict(run_of(env).bootstrap)
    assert silence(env, ctl) == 3
    assert env.operator().resume(run_of(env).run_id).status == "planning"
    ctl.tick()
    assert {c.command_id: c.kind for c in env.queue.sent[4:]} == ids


def test_resume_command_refuses_a_run_that_is_not_unavailable(env):
    bootstrap(env)
    before = run_of(env)
    with pytest.raises(ControllerError) as err:
        env.operator().resume(None)
    assert err.value.code == "NOT_AGENT_UNAVAILABLE" and run_of(env) == before
    env.state.active = None
    with pytest.raises(ControllerError) as err:
        env.operator().resume(None)
    assert err.value.code == "NO_RUN"


@pytest.mark.parametrize("unavailable", [False, True])
def test_fail_run_marks_the_run_failed(env, unavailable, caplog):
    env.state.marks = dict(OLD_MARKS)
    ctl = bootstrap(env)
    if unavailable:
        assert silence(env, ctl) == 3
    before = run_of(env)
    with caplog.at_level("INFO", logger="oregon_sync.controller.operator"):
        failed = env.operator().fail_run(None, "POISON_EHR_BATCH")
    assert failed.status == "failed" and failed.version == before.version + 1 and run_of(env) == failed
    assert "reason=POISON_EHR_BATCH" in caplog.text and env.state.marks == OLD_MARKS
    sent = len(env.queue.sent)
    ctl.tick()
    assert len(env.queue.sent) == sent           # a failed run gets no more commands


@pytest.mark.parametrize("reason", ["", "has space", "1starts_with_digit", "x" * 65, "PMX-900001"])
def test_fail_run_rejects_a_reason_that_is_not_a_code(env, reason):
    bootstrap(env)
    before = run_of(env)
    with pytest.raises(ControllerError) as err:
        env.operator().fail_run(None, reason)
    assert err.value.code == "BAD_REASON" and run_of(env) == before


@pytest.mark.parametrize("status", ["failed", "delivered", "empty"])
def test_fail_run_refuses_a_finished_run(env, status):
    bootstrap(env)
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status=status)
    with pytest.raises(ControllerError) as err:
        env.operator().fail_run(env.state.active, "MANUAL")
    assert err.value.code == "RUN_FINISHED"


def test_fail_run_put_is_conditional(env):
    bootstrap(env)
    env.state.stale_on.add("put_run")
    with pytest.raises(StaleState):
        env.operator().fail_run(None, "MANUAL")
    assert run_of(env).status == "extracting"


# ---- etl-done -----------------------------------------------------------------------------------------------------------------

EXPORT = f"{CLIENT}/extracts/run_7/"


def building_run(env, status: str = "building", etl_run=None) -> Run:
    run = Run("R20261123120000", "migration", status, None, "2026-11-23T12:00:00Z", 6, etl_run=etl_run)
    env.state.runs[run.run_id] = run
    env.state.active = run.run_id
    return run


def test_etl_done_stores_the_etl_run_after_checking_the_export(env, caplog):
    run = building_run(env)
    env.objects.put(EXPORT + "demographicsmatch.csv", b"synthetic")
    with caplog.at_level("INFO", logger="oregon_sync.controller.operator"):
        stored = env.operator().etl_done(7, None)
    assert stored == dataclasses.replace(run, etl_run=7, version=7) == run_of(env)
    assert "etl_done run=R20261123120000 etl_run=7" in caplog.text


def test_etl_done_may_point_a_building_run_at_a_newer_etl_run(env):
    building_run(env, etl_run=7)
    env.objects.put(f"{CLIENT}/extracts/run_8/demographicsmatch.csv", b"synthetic")
    assert env.operator().etl_done(8, "R20261123120000").etl_run == 8


@pytest.mark.parametrize("etl_run,status,files,code", [
    (0, "building", ["demographicsmatch.csv"], "BAD_ETL_RUN"),
    (-7, "building", ["demographicsmatch.csv"], "BAD_ETL_RUN"),
    (True, "building", ["demographicsmatch.csv"], "BAD_ETL_RUN"),
    (7, "loading", ["demographicsmatch.csv"], "NOT_BUILDING"),
    (7, "awaiting_approval", ["demographicsmatch.csv"], "NOT_BUILDING"),
    (7, "building", [], "ETL_EXPORT_MISSING"),
    (7, "building", ["demographicsmatch.csv.u", "raw/patient.csv"], "ETL_EXPORT_MISSING"),
])
def test_etl_done_refusals_change_nothing(env, etl_run, status, files, code):
    run = building_run(env, status)
    for name in files:
        env.objects.put(EXPORT + name, b"synthetic")
    with pytest.raises(ControllerError) as err:
        env.operator().etl_done(etl_run, None)
    assert err.value.code == code and run_of(env) == run


def test_etl_done_without_a_run_is_refused(env):
    with pytest.raises(ControllerError) as err:
        env.operator().etl_done(7, None)
    assert err.value.code == "NO_RUN"


# ---- status during loading / building -----------------------------------------------------------------------------------------

def test_status_shows_staging_progress_the_etl_wait_and_the_load_id(env):
    bootstrap(env)
    env.agent.answer()
    env.controller().tick()                                  # all verified: loading (no stage registered here)
    text = "\n".join(env.operator().status(None))
    assert "status=loading" in text and "batches_loaded=0/1" in text and "waiting_for" not in text
    batch = env.state.batches(run_of(env).run_id)[0]
    env.state.batch_map[(batch.run_id, batch.batch_id)] = dataclasses.replace(batch, loaded_at=env.clock.t)
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="building")
    text = "\n".join(env.operator().status(None))
    assert "batches_loaded=1/1" in text and "waiting_for=etl-done" in text and "load_id=" not in text
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), etl_run=7, load_id="L001")
    lines = env.operator().status(None)
    assert "etl_run=7" in lines and "load_id=L001" in lines and "waiting_for=etl-done" not in lines


# ---- approve-load skips the operator artefacts --------------------------------------------------------------------------------

def test_approve_load_skips_hash_manifests_and_the_reconciliation(env):
    awaiting(env, "L001")
    for name in ("demographicsmatch.csv", "clinical/EHR_S01_problems.csv", "_hashes/demographicsmatch.csv.gz",
                 "reconciliation.json"):
        env.objects.put(f"{CLIENT}/athena-loads/L001/{name}", b"synthetic")
    assert env.operator().approve_load("L001", "Ops Reviewer") == 2
    assert sorted(dest.removeprefix(f"{CLIENT}/athena-loads/L001/") for _, dest in env.objects.copies) == [
        "approved/clinical/EHR_S01_problems.csv", "approved/demographicsmatch.csv"]
