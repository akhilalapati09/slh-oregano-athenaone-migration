"""Unit tests for oregon_sync/controller/bootstrap.py: the agent's patient list and the bootstrap results, applied through the
controller loop over the in-memory fakes (tests/fakes.py). Synthetic data only; no network.
   py -m pytest oregon_sync/controller/tests/test_bootstrap.py -q"""
from __future__ import annotations

import gzip

import pytest

from oregon_sync.common import keys
from oregon_sync.common.protocol import Artifact, Result, encode
from oregon_sync.controller import bootstrap as boot
from oregon_sync.controller import planner
from oregon_sync.controller.tests.fakes import CLIENT, WATERMARK, bootstrap, patients_csv_gz, run_of

# ---- bootstrap results --------------------------------------------------------------------------------------------------------

def test_bootstrap_results_move_run_to_extracting_with_pending_marks(env):
    bootstrap(env)
    run = run_of(env)
    assert run.status == "extracting"
    assert run.bootstrap == {} and set(run.bootstrap_done) == {"ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark"}
    assert run.pending_marks == {"pm": run.run_id, "ehr": WATERMARK}
    assert env.state.marks == {}                 # marks move only when the run's load completes
    assert env.queue.in_flight == [] and len(env.queue.deleted) == 4


def test_list_patients_plans_all_listed_patients_and_keeps_no_patient_items(env):
    from oregon_sync.controller import items, state
    bootstrap(env)
    assert not hasattr(env.state, "patients")                       # no PATIENT# item: PM PatientIds are not kept in state
    assert not any(hasattr(state.StateStore, m) for m in ("set_patients", "get_patient")) and not hasattr(items, "PatientState")
    batches = env.state.batches(run_of(env).run_id)
    assert [b.patient_profile_ids for b in batches] == [(900001, 900002, 900003, 900004)]
    assert set(batches[0].steps) == {"pm", "ehr"}


def test_batches_get_attachments_step_when_manifest_given(env):
    ctl = env.controller()
    ctl.start_run("cd" * 32)
    env.agent.answer()
    ctl.tick()
    assert set(env.state.batches(run_of(env).run_id)[0].steps) == {"pm", "ehr", "attachments"}


def test_list_patients_plans_batches_exactly_once_across_crash(env):
    ctl = env.controller()
    ctl.start_run(None)
    cmd = next(c for c in env.queue.sent if c.kind == "list_patients")
    env.agent.answered.add(cmd.command_id)
    env.queue.push(encode(env.agent.result(cmd)))
    env.state.crash_on.add("put_run")            # killed after the batches were written, before the run was
    with pytest.raises(RuntimeError):
        ctl.tick()
    run_id = env.state.active
    assert env.state.batch_puts == 1 and len(env.queue.in_flight) == 1
    env.queue.requeue()
    ctl = env.controller()                       # restarted service sees the same result again
    ctl.tick()
    assert env.state.batch_puts == 1 and len(env.state.batches(run_id)) == 1
    assert run_of(env).bootstrap_done == ("list_patients",) and env.queue.in_flight == []
    env.agent.answer()
    ctl.tick()
    assert run_of(env).status == "extracting"


def test_bootstrap_failure_retried_with_new_id_then_fails_run(env):
    env.agent.fail = {"ping": "QUERY_FAILED"}
    ctl = env.controller()
    ctl.start_run(None)
    for _ in range(planner.MAX_ATTEMPTS):
        env.agent.answer()
        ctl.tick()
    pings = [c.command_id for c in env.queue.sent if c.kind == "ping"]
    assert len(pings) == planner.MAX_ATTEMPTS and len(set(pings)) == planner.MAX_ATTEMPTS
    assert run_of(env).status == "failed"
    assert env.queue.in_flight == [] and env.queue.inbox == []


def test_bootstrap_retry_persisted_before_send(env):
    env.agent.fail = {"snapshot_pm": "QUERY_FAILED"}
    ctl = env.controller()
    ctl.start_run(None)
    env.agent.answer()
    env.queue.fail_send = True
    with pytest.raises(ConnectionError):
        ctl.tick()
    retried = [cid for cid, kind in run_of(env).bootstrap.items() if kind == "snapshot_pm"]
    assert len(retried) == 1 and run_of(env).bootstrap_attempts["snapshot_pm"] == 2
    assert retried[0] not in {c.command_id for c in env.queue.sent}


def test_bad_ehr_watermark_is_a_bootstrap_failure(env):
    ctl = env.controller()
    ctl.start_run(None)
    cmd = next(c for c in env.queue.sent if c.kind == "snapshot_ehr_mark")
    env.queue.push(encode(Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {}, data={"ehr_watermark": "yesterday"},
                                 finished_at="2026-11-23T12:00:05Z")))
    ctl.tick()
    run = run_of(env)
    assert "ehr" not in run.pending_marks and run.bootstrap_attempts["snapshot_ehr_mark"] == 2
    assert [c.kind for c in env.queue.sent].count("snapshot_ehr_mark") == 2


def test_unverified_bootstrap_artifact_is_retried(env):
    ctl = env.controller()
    ctl.start_run(None)
    cmd = next(c for c in env.queue.sent if c.kind == "snapshot_pm")
    missing = Artifact(keys.snapshot_key(CLIENT, cmd.run_id, "patient"), "0" * 64, 10, 1)
    env.queue.push(encode(Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {}, (missing,), finished_at="x")))
    ctl.tick()
    assert "pm" not in run_of(env).pending_marks and run_of(env).bootstrap_attempts["snapshot_pm"] == 2


def test_bad_or_foreign_result_message_deleted_without_state_change(env):
    ctl = env.controller()
    ctl.start_run(None)
    before = run_of(env)
    bad = env.queue.push("{not json")
    foreign = env.queue.push(encode(Result("c0001", "R20200101000000", "ping", "ok", {}, finished_at="x")))
    ctl.tick()
    assert run_of(env) == before
    assert env.queue.deleted == [bad, foreign]


def test_stale_state_on_persist_keeps_message_for_redelivery(env):
    ctl = env.controller()
    ctl.start_run(None)
    env.agent.answer()
    before = run_of(env)
    env.state.stale_on.add("put_run")            # another writer got in on the first result
    ctl.tick()
    assert len(env.queue.in_flight) == 1         # that message was not deleted
    assert len(env.queue.deleted) == 3
    env.queue.requeue()
    ctl.tick()
    assert run_of(env).status == "extracting" and run_of(env).version > before.version
    assert env.queue.in_flight == []


# ---- parse_patients -----------------------------------------------------------------------------------------------------------

def test_parse_patients():
    rows = boot.parse_patients(patients_csv_gz())
    assert rows[0] == boot.PatientRow(900001, "PMX900001", True)
    assert rows[2] == boot.PatientRow(900003, "", False)
    assert boot.parse_patients(patients_csv_gz(rows=())) == []


@pytest.mark.parametrize("data,code", [
    (b"plain text", "BAD_GZIP"),
    (patients_csv_gz(header=("patient_profile_id", "patient_id")), "BAD_HEADER"),
    (gzip.compress(b""), "BAD_HEADER"),
    (patients_csv_gz(rows=[("x1", "PMX1", 1)]), "BAD_ROW"),
    (patients_csv_gz(rows=[("-1", "PMX1", 1)]), "BAD_ROW"),
    (patients_csv_gz(rows=[("1", "PMX1", "yes")]), "BAD_ROW"),
    (patients_csv_gz(rows=[("1", "PMX1")]), "BAD_ROW"),
    (patients_csv_gz(rows=[("1", "PMX1", 1), ("1", "PMX2", 1)]), "DUPLICATE_ID"),
    (gzip.compress(b"\xff\xfe"), "BAD_GZIP"),
])
def test_parse_patients_rejects(data, code):
    with pytest.raises(boot.PatientListError) as err:
        boot.parse_patients(data)
    assert err.value.code == code
    assert "PMX" not in str(err.value)


def test_unusable_pm_ids_are_counted_on_the_run_and_shown_by_status(env):
    env.agent.patients = ((900001, "PMX900001 ", 1), (900002, "PMX/900002", 1), (900003, "", 0))
    bootstrap(env)
    run = run_of(env)
    assert run.invalid_pm_ids == 1 and run.status == "extracting"
    assert "invalid_pm_ids=1" in env.operator().status(None)
    ehr = next(c for c in env.queue.sent if c.kind == "extract_ehr")
    assert ehr.params["pm_patient_ids"] == ["PMX900001"]
