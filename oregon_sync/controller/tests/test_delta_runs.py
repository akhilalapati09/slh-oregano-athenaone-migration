"""Delta runs (Phase 2) in the controller: start-run --phase delta, the delta bootstrap (ping, list_patients, snapshot_pm,
changed_ehr) and the touched patients it plans batches for, over the in-memory fakes (tests/fakes.py). Synthetic data
only; no network.   py -m pytest oregon_sync/controller/tests/test_delta_runs.py -q"""
from __future__ import annotations

import contextlib
import dataclasses

import pytest
from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.controller import deltas, planner
from oregon_sync.controller.items import Load, Run
from oregon_sync.controller.operator import ControllerError
from oregon_sync.controller.tests.fakes import (
    CLIENT, PATIENTS, START, WATERMARK, patients_csv_gz, row_digest, run_of, snapshot_gz,
)

OLD_RUN = "R20261101000000"
OLD_MARK = "2026-11-01T00:00:00"
DELTA = "R20261123120000"


def migration_delivered(env, snapshot=None) -> None:
    """The migration run OLD_RUN approved as L001: its marks, its patient list and its PM snapshot (by default the fake
    agent's current one, so nothing changed)."""
    env.state.marks = {"pm": OLD_RUN, "ehr": OLD_MARK, "last_load": "L001", "migration_done": OLD_RUN}
    env.state.runs[OLD_RUN] = Run(OLD_RUN, "migration", "delivered", "L001", "2026-11-01T00:00:00Z", 9, etl_run=7)
    env.state.active = OLD_RUN
    env.objects.put(keys.part_key(CLIENT, OLD_RUN, "run", "control", "patients.csv.gz"), patients_csv_gz(PATIENTS))
    for table, rows in (snapshot or env.agent.snapshot_rows()).items():
        env.objects.put(keys.snapshot_key(CLIENT, OLD_RUN, table), snapshot_gz(rows))


def delta(env):
    ctl = env.controller()
    ctl.start_run(None, phase="delta")
    env.agent.answer()
    ctl.tick()
    return ctl


# ---- start-run --phase delta ------------------------------------------------------------------------------------------------

def test_a_delta_needs_an_approved_migration(env):
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None, phase="delta")
    assert err.value.code == "NO_MIGRATION" and env.queue.sent == []


@pytest.mark.parametrize("status", ["planning", "extracting", "agent_unavailable", "loading", "building", "awaiting_approval"])
def test_a_delta_is_refused_while_a_run_is_in_progress(env, status):
    migration_delivered(env)
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], status=status)
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None, phase="delta")
    assert err.value.code == "RUN_ACTIVE"


def test_a_delta_is_refused_while_the_last_approval_has_not_moved_last_load(env):
    migration_delivered(env)                                 # approve-load of L002 killed after the load write
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], status="awaiting_approval", load_id="L002")
    env.state.loads["L002"] = Load("L002", "approved", {"demographicsmatch.csv": 1}, "Ops Reviewer", "2026-11-23T12:00:00Z",
                                   1, OLD_RUN)
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None, phase="delta")
    assert err.value.code == "APPROVAL_IN_PROGRESS"
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], status="delivered")   # marks missing too
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None, phase="delta")
    assert err.value.code == "APPROVAL_IN_PROGRESS"


@pytest.mark.parametrize("status", ["delivered", "empty", "failed"])
def test_a_delta_may_follow_a_finished_run(env, status):
    migration_delivered(env)
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], status=status)
    assert env.controller().start_run(None, phase="delta").phase == "delta"


def test_a_delta_sends_its_four_bootstrap_commands_with_the_window_start(env):
    migration_delivered(env)
    run = env.controller().start_run(None, phase="delta")
    assert (run.run_id, run.phase, run.status) == (DELTA, "delta", "planning")
    assert [c.kind for c in env.queue.sent] == ["ping", "list_patients", "snapshot_pm", "changed_ehr"]
    changed = env.queue.sent[3]
    assert changed.params == {"since": deltas.since_for(OLD_MARK)} == {"since": "2026-10-31T23:00:00"}
    assert all(c.params == {} for c in env.queue.sent[:3])
    assert "delta_started" not in env.state.marks             # the scheduler reads the active delta run's start instead


def test_a_resent_changed_ehr_keeps_its_window_start(env):
    migration_delivered(env)
    ctl = env.controller()
    ctl.start_run(None, phase="delta")
    env.clock.t += planner.RESEND_AFTER_S + 1
    ctl.tick()
    resent = [c for c in env.queue.sent[4:] if c.kind == "changed_ehr"]
    assert len(resent) == 1 and resent[0].params == {"since": "2026-10-31T23:00:00"}


# ---- touched patients -------------------------------------------------------------------------------------------------------

def test_a_delta_without_changes_ends_empty_and_moves_its_marks(env):
    migration_delivered(env)
    delta(env)
    run = run_of(env)
    assert run.status == "empty" and env.state.batches(DELTA) == []
    assert run.touched == {"patients": 0, "from_pm": 0, "from_ehr": 0, "both": 0, "new": 0, "unknown_ehr_ids": 0,
                           "invalid_ehr_ids": 0, "excluded_ehr_ids": 0}
    assert env.state.marks == {"pm": DELTA, "ehr": WATERMARK, "last_load": "L001", "migration_done": OLD_RUN}


def changed_source(env, artifact: bool = False) -> None:
    """Patient 900001's PatientProfile row changed, 900002 changed in the EHR, 900005 is new; one EHR id is unknown."""
    migration_delivered(env)
    env.agent.patients = PATIENTS + ((900005, "PMX900005", 1),)
    rows = env.agent.snapshot_rows()["PatientProfile"]
    env.agent.snapshot = {"PatientProfile": [(p, o, row_digest("edited") if p == 900001 else h) for p, o, h in rows]}
    env.agent.changed_ehr = ["PMX900002", "PMX999999", "not an id!"]
    env.agent.changed_artifact = artifact
    env.agent.ehr_mark = "2026-11-23T11:00:00"


@pytest.mark.parametrize("artifact", [False, True], ids=["inline", "artifact"])
def test_a_delta_plans_batches_over_the_touched_patients(env, artifact, caplog):
    changed_source(env, artifact)
    with caplog.at_level("INFO", logger="oregon_sync.controller.delta_runs"):
        delta(env)
    run = run_of(env)
    assert run.status == "extracting"
    assert [b.patient_profile_ids for b in env.state.batches(DELTA)] == [(900001, 900002, 900005)]
    assert run.touched == {"patients": 3, "from_pm": 2, "from_ehr": 1, "both": 0, "new": 1, "unknown_ehr_ids": 1,
                           "invalid_ehr_ids": 1, "excluded_ehr_ids": 0}
    assert run.pending_marks == {"pm": DELTA, "ehr": "2026-11-23T11:00:00"}
    assert run.snapshot_tables == ("PatientProfile",)
    extracts = [c for c in env.queue.sent if c.kind.startswith("extract_")]
    assert {c.kind for c in extracts} == {"extract_pm", "extract_ehr"} and all(c.params["phase"] == "delta" for c in extracts)
    assert "delta_planned run=R20261123120000 patients=3" in caplog.text and "PMX" not in caplog.text


def test_the_ehr_watermark_never_moves_backwards(env):
    changed_source(env)
    env.agent.ehr_mark = "2026-10-01T00:00:00"               # an agent clock behind the stored mark
    delta(env)
    assert run_of(env).pending_marks["ehr"] == OLD_MARK


def test_a_table_new_since_the_previous_snapshot_counts_as_all_added(env, caplog):
    migration_delivered(env)
    env.agent.snapshot = {**env.agent.snapshot_rows(), "Appointments": [(1, 900004, row_digest("a"))]}
    with caplog.at_level("INFO", logger="oregon_sync.controller.delta_runs"):
        delta(env)
    assert [b.patient_profile_ids for b in env.state.batches(DELTA)] == [(900004,)]
    assert "snapshot_table_new run=R20261123120000 table=Appointments" in caplog.text


def test_a_damaged_snapshot_fails_the_run_with_the_code_and_table(env, caplog):
    migration_delivered(env)
    env.objects.put(keys.snapshot_key(CLIENT, OLD_RUN, "PatientProfile"), b"not gzip")
    with caplog.at_level("INFO", logger="oregon_sync.controller.delta_runs"):
        delta(env)
    assert (run_of(env).status, run_of(env).failed_in) == ("failed", "planning") and env.state.batches(DELTA) == []
    assert "delta_planning_failed run=R20261123120000 code=BAD_GZIP table=PatientProfile" in caplog.text
    assert env.state.marks["pm"] == OLD_RUN                  # no partial diff is ever used


def test_a_silent_agent_during_a_delta_resumes_into_the_delta_bootstrap(env):
    migration_delivered(env)
    ctl = env.controller()
    ctl.start_run(None, phase="delta")
    env.clock.t = START + 7200
    assert ctl.tick() == 3
    assert env.operator().resume(None).status == "planning"


# ---- fix round 1: unusable baseline / run objects, transient errors, the full-snapshot re-baseline ----------------------

def drop(env, key: str) -> None:
    del env.objects.data[key]


@pytest.mark.parametrize("missing,code", [
    (lambda env: [drop(env, k) for k in env.objects.keys(f"{CLIENT}/sync/{OLD_RUN}/snapshots/")], "PM_BASELINE_MISSING"),
    (lambda env: drop(env, keys.part_key(CLIENT, OLD_RUN, "run", "control", "patients.csv.gz")), "PATIENT_LIST_MISSING"),
], ids=["previous_snapshot", "previous_patient_list"])
def test_a_missing_baseline_object_fails_the_delta_in_planning(env, missing, code, caplog):
    migration_delivered(env)
    missing(env)
    with caplog.at_level("INFO", logger="oregon_sync.controller.delta_runs"):
        delta(env)
    assert (run_of(env).status, run_of(env).failed_in) == ("failed", "planning")
    assert f"delta_planning_failed run=R20261123120000 code={code}" in caplog.text


def test_missing_changed_ids_fail_the_delta_in_planning(env):
    migration_delivered(env)
    real = env.objects.open

    def without_ids(key):
        if key.endswith("changed_ehr_ids.csv.gz"):
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return real(key)

    env.objects.open = without_ids
    delta(env)
    assert (run_of(env).status, run_of(env).failed_in) == ("failed", "planning")


def test_a_transient_s3_error_while_planning_keeps_the_result_for_a_later_tick(env):
    migration_delivered(env)
    real, calls = env.objects.open, []

    def throttled(key):
        if "snapshots/" in key and not calls:
            calls.append(key)
            raise ClientError({"Error": {"Code": "SlowDown"}}, "GetObject")
        return real(key)

    env.objects.open = throttled
    ctl = delta(env)                                            # no exit: the completing result stays in flight
    assert run_of(env).status == "planning" and len(env.queue.in_flight) == 1
    env.queue.requeue()                                         # SQS makes it visible again after the visibility timeout
    ctl.tick()
    assert run_of(env).status == "empty" and env.queue.in_flight == []


def test_a_full_snapshot_delta_touches_every_listed_patient_and_ignores_the_old_snapshot(env):
    migration_delivered(env)
    env.objects.put(keys.snapshot_key(CLIENT, OLD_RUN, "PatientProfile"), b"corrupt")   # would fail a normal delta
    ctl = env.controller()
    run = ctl.start_run(None, phase="delta", full_snapshot=True)
    assert run.full_snapshot is True
    env.agent.answer()
    ctl.tick()
    stored = run_of(env)
    assert stored.status == "extracting" and stored.touched["patients"] == len(PATIENTS)
    assert [b.patient_profile_ids for b in env.state.batches(DELTA)] == [tuple(p for p, _, _ in PATIENTS)]
    assert "full_snapshot=true" in env.operator().status(None)



def test_an_ehr_change_of_an_excluded_patient_does_not_touch_them(env):
    migration_delivered(env)
    env.agent.changed_ehr = ["PMX900004"]                    # 900004 is listed but not included
    delta(env)
    run = run_of(env)
    assert run.status == "empty" and run.touched["excluded_ehr_ids"] == 1 and run.touched["unknown_ehr_ids"] == 0



class _Dropping:
    """A stream whose read fails like a dropped connection."""

    def read(self, *args):
        raise ConnectionResetError("reset")

    readinto = read


def test_a_connection_error_inside_the_snapshot_read_defers_instead_of_failing(env):
    migration_delivered(env)
    real, calls = env.objects.open, []

    @contextlib.contextmanager
    def dropping(key):
        if f"/{OLD_RUN}/snapshots/" in key and not calls:
            calls.append(key)
            yield _Dropping()
            return
        with real(key) as fh:
            yield fh

    env.objects.open = dropping
    ctl = delta(env)
    assert run_of(env).status == "planning" and len(env.queue.in_flight) == 1      # deferred, not failed
    env.queue.requeue()
    ctl.tick()
    assert run_of(env).status == "empty"


def test_a_delta_without_an_ehr_mark_is_refused_as_no_migration(env):
    migration_delivered(env)
    del env.state.marks["ehr"]
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None, phase="delta")
    assert err.value.code == "NO_MIGRATION"


def test_a_padded_pm_id_matches_its_ehr_id(env):
    migration_delivered(env)
    env.agent.patients = ((900001, "PMX900001 ", 1),) + PATIENTS[1:]
    env.objects.put(keys.part_key(CLIENT, OLD_RUN, "run", "control", "patients.csv.gz"), patients_csv_gz(env.agent.patients))
    env.agent.snapshot = {"PatientProfile": [(p, p, row_digest(f"{p}{pm}")) for p, pm, _ in PATIENTS]}
    for table, rows in env.agent.snapshot.items():
        env.objects.put(keys.snapshot_key(CLIENT, OLD_RUN, table), snapshot_gz(rows))
    env.agent.changed_ehr = ["PMX900001"]
    delta(env)
    run = run_of(env)
    assert run.touched["from_ehr"] == 1 and run.touched["unknown_ehr_ids"] == 0
    assert [b.patient_profile_ids for b in env.state.batches(DELTA)] == [(900001,)]
