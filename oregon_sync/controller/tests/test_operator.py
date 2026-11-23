"""Unit tests for oregon_sync/controller/operator.py: status and approve-load over the in-memory fakes (tests/fakes.py).
Synthetic data only; no network.
   py -m pytest oregon_sync/controller/tests/test_operator.py -q"""
from __future__ import annotations

import dataclasses

import pytest

from oregon_sync.controller.items import Batch, Load, Run
from oregon_sync.controller import operator as operator_module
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
    assert (f"mark_pm={OLD_MARKS['pm']} mark_ehr={OLD_MARKS['ehr']} mark_migration_done=None mark_last_load=None "
            "pending_marks=ehr,pm") in text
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

def awaiting(env, load_id: str, status: str = "awaiting_approval", files=None, balanced=True, run_id=None) -> None:
    files = {"patients.csv": 2, "sub/encounters.csv": 3} if files is None else files
    env.state.loads[load_id] = Load(load_id, status, files, None, None, 4, run_id, balanced=balanced)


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
    ("L001", "Ops Reviewer", "rejected", "NOT_AWAITING_APPROVAL"),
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
    awaiting(env, "L001", files={})
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "EMPTY_LOAD"


def test_approve_load_status_changes_only_after_every_copy(env):
    awaiting(env, "L001", files={"a.csv": 1, "b.csv": 1})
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
    awaiting(env, "L001", files={"demographicsmatch.csv": 4, "clinical/EHR_S01_problems.csv": 5})
    for name in ("demographicsmatch.csv", "clinical/EHR_S01_problems.csv", "_hashes/demographicsmatch.csv.gz",
                 "reconciliation.json"):
        env.objects.put(f"{CLIENT}/athena-loads/L001/{name}", b"synthetic")
    assert env.operator().approve_load("L001", "Ops Reviewer") == 2
    assert sorted(dest.removeprefix(f"{CLIENT}/athena-loads/L001/") for _, dest in env.objects.copies) == [
        "approved/clinical/EHR_S01_problems.csv", "approved/demographicsmatch.csv"]


# ---- fix round 1: approve exactly the load's files, only a balanced load, migration_done on approval -----------------------

def migration_awaiting(env, phase: str = "migration", status: str = "awaiting_approval") -> Run:
    run = Run("R20261123120000", phase, status, "L001", "2026-11-23T12:00:00Z", 8, etl_run=7,
              pending_marks={"pm": "R20261123120000"})
    env.state.runs[run.run_id] = run
    env.state.active = run.run_id
    awaiting(env, "L001", files={"demographicsmatch.csv": 4}, run_id=run.run_id)
    env.objects.put(f"{CLIENT}/athena-loads/L001/demographicsmatch.csv", b"synthetic")
    return run


def test_approve_load_copies_exactly_the_files_recorded_on_the_load(env):
    awaiting(env, "L001", files={"demographicsmatch.csv": 4})
    for name in ("demographicsmatch.csv", "documents.csv"):           # documents.csv: stale, from an interrupted build
        env.objects.put(f"{CLIENT}/athena-loads/L001/{name}", b"synthetic")
    assert env.operator().approve_load("L001", "Ops Reviewer") == 1
    assert env.objects.copies == [(f"{CLIENT}/athena-loads/L001/demographicsmatch.csv",
                                   f"{CLIENT}/athena-loads/L001/approved/demographicsmatch.csv")]


@pytest.mark.parametrize("balanced", [False, None])
def test_approve_load_refuses_an_unbalanced_load_unless_allowed(env, balanced):
    awaiting(env, "L001", files={"demographicsmatch.csv": 4}, balanced=balanced)
    env.objects.put(f"{CLIENT}/athena-loads/L001/demographicsmatch.csv", b"synthetic")
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "LOAD_UNBALANCED" and env.objects.copies == []
    assert env.operator().approve_load("L001", "Ops Reviewer", allow_unbalanced=True) == 1
    assert env.state.loads["L001"].status == "approved"


def test_approving_a_load_delivers_its_run_and_commits_its_marks(env):
    run = migration_awaiting(env)
    env.operator().approve_load("L001", "Ops Reviewer")
    assert env.state.loads["L001"].status == "approved" and env.state.runs[run.run_id].status == "delivered"
    assert env.state.marks == {"pm": run.run_id, "last_load": "L001", "migration_done": run.run_id}


@pytest.mark.parametrize("crash_on,load_status,marks_written", [
    ("put_load", "awaiting_approval", []),                       # after the copies, before the load write
    ("set_mark:1", "approved", []),                              # after the load write, before the first mark
    ("set_mark:3", "approved", ["pm", "last_load"]),             # between two marks
    ("put_run", "approved", ["pm", "last_load", "migration_done"]),   # after every mark, before the run write
])
def test_approve_load_is_retry_safe_after_a_crash_between_any_two_steps(env, crash_on, load_status, marks_written):
    run = migration_awaiting(env)
    if crash_on.startswith("set_mark"):
        real, calls, dying_at = env.state.set_mark, [0], int(crash_on.split(":")[1])

        def dying(name, value, expected):
            calls[0] += 1
            if calls[0] == dying_at:
                env.state.set_mark = real
                raise RuntimeError("killed")
            real(name, value, expected)

        env.state.set_mark = dying
    else:
        env.state.crash_on.add(crash_on)
    with pytest.raises(RuntimeError):
        env.operator().approve_load("L001", "Ops Reviewer")
    assert env.state.loads["L001"].status == load_status
    assert env.state.runs[run.run_id].status == "awaiting_approval"    # the run is delivered last
    assert sorted(env.state.marks) == sorted(marks_written)
    if load_status == "approved":                                    # the approval began: only its retry may finish it
        for refuse in (lambda: env.operator().reject_load("L001", "Ops Reviewer", "X"),
                       lambda: env.operator().fail_run(run.run_id, "MANUAL")):
            with pytest.raises(ControllerError) as err:
                refuse()
            assert err.value.code == "APPROVAL_IN_PROGRESS"
    assert env.operator().approve_load("L001", "Ops Reviewer") == 1   # the retry finishes the remaining steps
    assert env.state.loads["L001"].status == "approved" and env.state.runs[run.run_id].status == "delivered"
    assert env.state.marks == {"pm": run.run_id, "last_load": "L001", "migration_done": run.run_id}


def test_approving_again_after_delivery_changes_nothing(env):
    migration_awaiting(env)
    env.operator().approve_load("L001", "Ops Reviewer")
    before = (dict(env.state.loads), dict(env.state.runs), dict(env.state.marks), len(env.objects.copies))
    env.operator().approve_load("L001", "Ops Reviewer")
    assert before == (dict(env.state.loads), dict(env.state.runs), dict(env.state.marks), len(env.objects.copies))


def test_approving_a_delta_load_writes_no_migration_done_mark(env):
    run = migration_awaiting(env, phase="delta")
    env.operator().approve_load("L001", "Ops Reviewer")
    assert env.state.marks == {"pm": run.run_id, "last_load": "L001"}


def test_rejecting_a_load_leaves_every_mark_untouched(env):
    migration_awaiting(env)
    env.state.marks = {"pm": "R20261101000000", "last_load": "L000"}
    env.operator().reject_load("L001", "Ops Reviewer", "WRONG_ETL_RUN")
    assert env.state.marks == {"pm": "R20261101000000", "last_load": "L000"}


def test_approve_load_refuses_the_load_of_a_failed_run(env):
    migration_awaiting(env, status="failed")
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "RUN_FAILED" and env.state.marks == {} and env.objects.copies == []


# ---- fix round 1: reject-load ----------------------------------------------------------------------------------------------

def test_reject_load_marks_it_rejected_and_fails_its_run_in_approval(env, caplog):
    run = migration_awaiting(env)
    with caplog.at_level("INFO", logger="oregon_sync.controller.operator"):
        load = env.operator().reject_load("L001", "Ops Reviewer", "WRONG_ETL_RUN")
    assert (load.status, load.rejected_by, load.rejected_at, load.rejected_reason) == (
        "rejected", "Ops Reviewer", "2026-11-23T12:00:00Z", "WRONG_ETL_RUN")
    stored = env.state.runs[run.run_id]
    assert (stored.status, stored.failed_in, stored.version) == ("failed", "approval", run.version + 1)
    assert "load_rejected load=L001 reason=WRONG_ETL_RUN" in caplog.text and "Ops Reviewer" not in caplog.text
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "NOT_AWAITING_APPROVAL" and env.objects.copies == [] and env.state.marks == {}


def test_reject_load_repairs_a_run_left_awaiting_after_a_crash(env):
    run = migration_awaiting(env)
    env.state.crash_on.add("put_run")
    with pytest.raises(RuntimeError):
        env.operator().reject_load("L001", "Ops Reviewer", "WRONG_ETL_RUN")
    assert env.state.loads["L001"].status == "rejected" and env.state.runs[run.run_id].status == "awaiting_approval"
    env.operator().reject_load("L001", "Ops Reviewer", "WRONG_ETL_RUN")
    assert env.state.runs[run.run_id].status == "failed"


@pytest.mark.parametrize("load_id,by,reason,status,code", [
    ("../L001", "Ops Reviewer", "X", "awaiting_approval", "BAD_LOAD_ID"),
    ("L001", "", "X", "awaiting_approval", "BAD_APPROVER"),
    ("L001", "Ops Reviewer", "free text", "awaiting_approval", "BAD_REASON"),
    ("L009", "Ops Reviewer", "X", "awaiting_approval", "NO_LOAD"),
    ("L001", "Ops Reviewer", "X", "approved", "APPROVAL_IN_PROGRESS"),
])
def test_reject_load_refusals_change_nothing(env, load_id, by, reason, status, code):
    awaiting(env, "L001", status=status)
    before = dict(env.state.loads)
    with pytest.raises(ControllerError) as err:
        env.operator().reject_load(load_id, by, reason)
    assert err.value.code == code and env.state.loads == before


# ---- fix round 1: resume a run that failed in loading; fail-run records failed_in -----------------------------------------

def test_resume_sends_a_run_failed_in_loading_back_with_its_failed_batch_reset(env):
    bootstrap(env)
    env.agent.answer()
    env.controller().tick()                                             # loading
    run = dataclasses.replace(run_of(env), status="failed", failed_in="loading")
    env.state.runs[run.run_id] = run
    batch = env.state.batches(run.run_id)[0]
    env.state.batch_map[(run.run_id, batch.batch_id)] = dataclasses.replace(batch, load_attempts=3,
                                                                            load_failed_at=env.clock.t)
    stored = env.operator().resume(None)
    assert (stored.status, stored.failed_in, stored.version) == ("loading", None, run.version + 1)
    reset = env.state.batches(run.run_id)[0]
    assert (reset.load_attempts, reset.load_failed_at, reset.steps) == (0, None, batch.steps)   # nothing re-extracted


@pytest.mark.parametrize("failed_in", [None, "approval", "operator"])
def test_resume_refuses_a_run_that_did_not_fail_in_loading(env, failed_in):
    bootstrap(env)
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="failed", failed_in=failed_in)
    with pytest.raises(ControllerError) as err:
        env.operator().resume(None)
    assert err.value.code == "NOT_RESUMABLE"


def test_fail_run_records_that_the_operator_failed_it(env):
    bootstrap(env)
    assert env.operator().fail_run(None, "MANUAL").failed_in == "operator"


def test_etl_done_with_the_same_etl_run_stores_a_new_run_version(env):
    run = building_run(env, etl_run=7)
    env.objects.put(EXPORT + "demographicsmatch.csv", b"synthetic")
    assert env.operator().etl_done(7, None).version == run.version + 1


def test_status_shows_where_a_failed_run_failed(env):
    bootstrap(env)
    assert not any(line.startswith("failed_in=") for line in env.operator().status(None))
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="failed", failed_in="loading")
    assert "failed_in=loading" in env.operator().status(None)


# ---- M5 re-review follow-ups ------------------------------------------------------------------------------------------------

def test_resume_refuses_a_run_failed_in_loading_that_is_no_longer_the_active_run(env):
    bootstrap(env)
    old = dataclasses.replace(run_of(env), status="failed", failed_in="loading")
    env.state.runs[old.run_id] = old
    env.state.active = "R20261124000000"                     # a newer run owns the agent now
    env.state.runs["R20261124000000"] = Run("R20261124000000", "migration", "planning", None, "2026-11-24T00:00:00Z", 0)
    with pytest.raises(ControllerError) as err:
        env.operator().resume(old.run_id)
    assert err.value.code == "NOT_ACTIVE" and env.state.runs[old.run_id] == old


def approval_state(env, load_status: str, run_status: str) -> Run:
    """The intermediate states of approve-load (copies -> load approved -> run delivered -> marks)."""
    run = migration_awaiting(env)
    env.state.loads["L001"] = dataclasses.replace(env.state.loads["L001"], status=load_status)
    env.state.runs[run.run_id] = dataclasses.replace(run, status=run_status)
    return env.state.runs[run.run_id]


@pytest.mark.parametrize("load_status,run_status", [("approved", "awaiting_approval")])   # delivered: marks are written
def test_reject_load_and_fail_run_refuse_once_the_approval_began(env, load_status, run_status):
    run = approval_state(env, load_status, run_status)
    with pytest.raises(ControllerError) as err:
        env.operator().reject_load("L001", "Ops Reviewer", "WRONG_ETL_RUN")
    assert err.value.code == "APPROVAL_IN_PROGRESS"
    with pytest.raises(ControllerError) as err:
        env.operator().fail_run(run.run_id, "MANUAL")
    assert err.value.code == ("APPROVAL_IN_PROGRESS" if run_status == "awaiting_approval" else "RUN_FINISHED")
    env.operator().approve_load("L001", "Ops Reviewer")      # the retry is the way forward
    assert env.state.runs[run.run_id].status == "delivered" and env.state.marks["last_load"] == "L001"


def test_approve_load_refuses_while_its_run_is_not_awaiting_approval(env):
    approval_state(env, "awaiting_approval", "building")     # e.g. a rebuild after etl-done
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "RUN_NOT_AWAITING_APPROVAL" and env.objects.copies == []


def test_approve_load_refuses_a_load_whose_file_is_missing_before_copying_anything(env):
    awaiting(env, "L001", files={"demographicsmatch.csv": 4, "patientinsurance.csv": 2})
    env.objects.put(f"{CLIENT}/athena-loads/L001/demographicsmatch.csv", b"synthetic")
    with pytest.raises(ControllerError) as err:
        env.operator().approve_load("L001", "Ops Reviewer")
    assert (err.value.code, err.value.detail) == ("LOAD_FILE_MISSING", "patientinsurance.csv")
    assert env.objects.copies == [] and env.state.loads["L001"].status == "awaiting_approval"


def test_etl_done_clears_a_refused_build_and_status_shows_it(env):
    run = building_run(env, etl_run=7)
    env.state.runs[run.run_id] = dataclasses.replace(run, build_refused="EXPORT_FILE_MISSING")
    assert "build_refused=EXPORT_FILE_MISSING" in env.operator().status(None)
    env.objects.put(EXPORT + "demographicsmatch.csv", b"synthetic")
    assert env.operator().etl_done(7, None).build_refused is None
    assert not any(line.startswith("build_refused=") for line in env.operator().status(None))


# ---- M6 fix round 1: file-less unbalanced loads, pending appointments ----------------------------------------------------

def test_a_file_less_unbalanced_load_approves_only_with_allow_unbalanced(env):
    run = migration_awaiting(env, phase="delta")
    env.state.loads["L001"] = dataclasses.replace(env.state.loads["L001"], files={}, balanced=False)
    for allow, code in ((False, "LOAD_UNBALANCED"),):
        with pytest.raises(ControllerError) as err:
            env.operator().approve_load("L001", "Ops Reviewer", allow_unbalanced=allow)
        assert err.value.code == code
    assert env.operator().approve_load("L001", "Ops Reviewer", allow_unbalanced=True) == 0
    assert env.objects.copies == [] and env.state.runs[run.run_id].status == "delivered"
    assert env.state.marks == {"pm": run.run_id, "last_load": "L001"}


def test_status_warns_while_a_load_carries_pending_appointments(env):
    run = migration_awaiting(env, phase="delta")
    assert not any(line.startswith("warning:") for line in env.operator().status(run.run_id))
    env.state.loads["L001"] = dataclasses.replace(env.state.loads["L001"], appointments_pending="composite")
    warnings = [line for line in env.operator().status(run.run_id) if line.startswith("warning:")]
    assert warnings == [operator_module.PENDING_WARNINGS["composite"]]
    env.state.loads["L001"] = dataclasses.replace(env.state.loads["L001"], appointments_pending="duplicate_keys")
    assert env.operator().pending_warning("L001") == operator_module.PENDING_WARNINGS["duplicate_keys"]
    assert "repeated" in operator_module.PENDING_WARNINGS["duplicate_keys"]
    assert "re-migration" in operator_module.PENDING_WARNINGS["baseline_duplicate_keys"]



def test_re_approving_a_delivered_run_s_load_writes_its_missing_marks(env):
    run = migration_awaiting(env)                             # approved before the last_load mark existed
    env.state.loads["L001"] = dataclasses.replace(env.state.loads["L001"], status="approved")
    env.state.runs[run.run_id] = dataclasses.replace(run, status="delivered")
    env.state.marks = {"pm": run.run_id, "ehr": "2026-11-23T11:00:00", "migration_done": run.run_id}
    env.operator().approve_load("L001", "Ops Reviewer")
    assert env.state.marks["last_load"] == "L001" and env.state.runs[run.run_id].status == "delivered"
    env.clock.t += 60                                         # a new run id
    assert env.controller().start_run(None, phase="delta").phase == "delta"     # no APPROVAL_IN_PROGRESS any more


# ---- final review fix 2: resume a run that failed in extracting ------------------------------------------------------------

def failed_extract(env):
    env.agent.fail = {"extract_ehr": "QUERY_FAILED"}
    ctl = bootstrap(env)
    for _ in range(8):                                   # three attempts, each answered QUERY_FAILED, then the run fails
        env.agent.answer()
        ctl.tick()
    run = run_of(env)
    assert (run.status, run.failed_in) == ("failed", "extracting")
    return ctl, run


def test_resume_re_plans_the_failed_steps_of_a_run_that_failed_in_extracting(env):
    ctl, run = failed_extract(env)
    failed = env.state.batches(run.run_id)[0]
    verified = dataclasses.replace(failed, batch_id="B0002", steps={"pm": "verified", "ehr": "verified"},
                                   command_ids={"pm": "c-old-pm", "ehr": "c-old-ehr"})
    env.state.batch_map[(run.run_id, "B0002")] = verified
    env.clock.t += 60
    stored = env.operator().resume(None)
    assert (stored.status, stored.failed_in, stored.last_result_at) == ("extracting", None, env.clock.t)
    replanned = env.state.batch_map[(run.run_id, failed.batch_id)]
    assert replanned.steps == {"pm": "verified", "ehr": "planned"} and replanned.attempts["ehr"] == 0
    assert "ehr" not in replanned.command_ids and replanned.command_ids["pm"] == failed.command_ids["pm"]
    assert env.state.batch_map[(run.run_id, "B0002")] == verified
    env.agent.fail = {}
    old_ids = {c.command_id for c in env.queue.sent if c.kind == "extract_ehr"}
    sent = len(env.queue.sent)
    ctl.tick()
    (ehr,) = env.queue.sent[sent:]
    assert ehr.kind == "extract_ehr" and ehr.command_id not in old_ids
    env.agent.answer()
    ctl.tick()
    assert run_of(env).status == "loading"


def test_resume_refuses_a_run_failed_in_extracting_that_is_no_longer_active(env):
    _, run = failed_extract(env)
    env.state.active = "R20261124000000"
    env.state.runs["R20261124000000"] = Run("R20261124000000", "migration", "planning", None, "2026-11-24T00:00:00Z", 0)
    with pytest.raises(ControllerError) as err:
        env.operator().resume(run.run_id)
    assert err.value.code == "NOT_ACTIVE" and env.state.runs[run.run_id] == run


# ---- final review fix 4: the ETL run is tied to the run -------------------------------------------------------------------

def loaded_batch(env, run: Run, loaded_at: float) -> None:
    env.state.batch_map[(run.run_id, "B0001")] = Batch(run.run_id, "B0001", (900001,), {"pm": "verified"}, {"pm": 1},
                                                       {"pm": "c1"}, {"pm": 0.0}, 3, loaded_at=loaded_at)


def test_etl_done_refuses_an_export_written_before_the_last_batch_was_staged(env):
    run = building_run(env)
    env.objects.put(EXPORT + "demographicsmatch.csv", b"synthetic")      # the ETL ran ...
    env.clock.t += 600
    loaded_batch(env, run, env.clock.t)                                  # ... before this batch reached staging
    with pytest.raises(ControllerError) as err:
        env.operator().etl_done(7, None)
    assert err.value.code == "ETL_EXPORT_STALE" and run_of(env) == run


def test_etl_done_accepts_an_export_written_after_every_batch_was_staged(env):
    run = building_run(env)
    loaded_batch(env, run, env.clock.t)
    env.clock.t += 600
    env.objects.put(EXPORT + "demographicsmatch.csv", b"synthetic")
    assert env.operator().etl_done(7, None).etl_run == 7


def delta_building(env) -> Run:
    env.state.runs["R20261123120000"] = Run("R20261123120000", "migration", "delivered", "L001", "2026-11-23T12:00:00Z", 9,
                                            etl_run=7)
    awaiting(env, "L001", status="approved", run_id="R20261123120000")
    env.state.marks["last_load"] = "L001"
    run = Run("R20261124120000", "delta", "building", None, "2026-11-24T12:00:00Z", 6)
    env.state.runs[run.run_id] = run
    env.state.active = run.run_id
    return run


def test_etl_done_refuses_a_delta_etl_run_not_newer_than_the_baseline_loads(env):
    run = delta_building(env)
    env.objects.put(EXPORT + "demographicsmatch.csv", b"synthetic")      # run_7: the one L001 was built from
    with pytest.raises(ControllerError) as err:
        env.operator().etl_done(7, None)
    assert err.value.code == "ETL_RUN_NOT_NEWER" and run_of(env) == run
    env.objects.put(f"{CLIENT}/extracts/run_8/demographicsmatch.csv", b"synthetic")
    assert env.operator().etl_done(8, None).etl_run == 8


def test_s3_objects_modified_at_reads_last_modified_from_head_object():
    from datetime import UTC, datetime
    from oregon_sync.controller.main import S3Objects

    class S3:
        def head_object(self, **kwargs):
            assert kwargs == {"Bucket": "b", "Key": "k"}
            return {"LastModified": datetime(2026, 11, 23, 12, 0, tzinfo=UTC)}

    assert S3Objects(S3(), "b").modified_at("k") == datetime(2026, 11, 23, 12, 0, tzinfo=UTC).timestamp()
