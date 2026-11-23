"""Unit tests for oregon_sync/controller/operator.py: status and approve-load over the in-memory fakes (tests/fakes.py).
Synthetic data only; no network.
   py -m pytest oregon_sync/controller/tests/test_operator.py -q"""
from __future__ import annotations

import pytest

from oregon_sync.controller.items import Load
from oregon_sync.controller.operator import ControllerError
from oregon_sync.controller.tests.fakes import CLIENT, OLD_MARKS, bootstrap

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
    assert f"mark_pm={OLD_MARKS['pm']} mark_ehr={OLD_MARKS['ehr']} pending_marks=ehr,pm" in text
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
    for load_id in ("L001", "L002"):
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
    load = env.state.loads["L001"]
    assert (load.status, load.approved_by, load.approved_at, load.version) == (
        "approved", "Ops Reviewer", "2026-11-23T12:00:00Z", 5)
    assert env.state.loads["L002"].status == "awaiting_approval"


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
