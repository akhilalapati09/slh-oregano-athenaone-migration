"""Unit tests for oregon_sync/controller/service.py: start-run, the result loop, extract commands, the stage seam, liveness and
marks, driven through the in-memory fakes (tests/fakes.py) and a tiny fake agent. Synthetic data only; no network.
   py -m pytest oregon_sync/controller/tests/test_service.py -q"""
from __future__ import annotations

import dataclasses
import json
import logging

import pytest

from oregon_sync.common.protocol import Result, encode
from oregon_sync.controller import marks, planner, stages
from oregon_sync.controller import service as svc
from oregon_sync.controller.items import Run
from oregon_sync.controller.operator import ControllerError
from oregon_sync.controller.tests.fakes import (
    BUCKET, CLIENT, OLD_MARKS, START, WATERMARK, FakeBox, bootstrap, run_of, silence,
)
from oregon_sync.controller.tests.test_loads import put_export

# ---- start-run ----------------------------------------------------------------------------------------------------------------

def test_start_run_sends_bootstrap_commands(env):
    seen_in_state: list[bool] = []
    send = env.queue.send

    def checked_send(command):  # persist before send: the command id is already in the stored run
        seen_in_state.append(command.command_id in env.state.runs[command.run_id].bootstrap)
        send(command)

    env.queue.send = checked_send
    run = env.controller().start_run(None)
    assert run.run_id == "R20261123120000"
    assert env.state.active == run.run_id
    stored = env.state.runs[run.run_id]
    assert (stored.status, stored.phase, stored.version, stored.manifest_sha256) == ("planning", "migration", 0, None)
    assert stored.last_result_at == START and stored.bootstrap_sent_at == START
    assert [c.kind for c in env.queue.sent] == ["ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark"]
    assert {c.command_id: c.kind for c in env.queue.sent} == stored.bootstrap
    assert stored.bootstrap_attempts == {k: 1 for k in ("ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark")}
    assert all(c.params == {} and c.run_id == run.run_id for c in env.queue.sent)
    assert seen_in_state == [True] * 4


def test_start_run_records_manifest_and_rejects_bad_one(env):
    run = env.controller().start_run("ab" * 32)
    assert env.state.runs[run.run_id].manifest_sha256 == "ab" * 32
    env.state.active = None
    with pytest.raises(ControllerError) as err:
        env.controller().start_run("not-a-sha")
    assert err.value.code == "BAD_MANIFEST_SHA256"


def test_start_run_refuses_while_active_run_owns_agent(env):
    env.controller().start_run(None)
    env.clock.t += 5
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None)
    assert err.value.code == "RUN_ACTIVE"
    assert len(env.state.runs) == 1 and len(env.queue.sent) == 4


def test_new_migration_run_allowed_after_one_failed_before_building(env):
    first = env.controller().start_run(None)
    env.state.runs[first.run_id] = dataclasses.replace(env.state.runs[first.run_id], status="failed")
    env.clock.t += 60
    second = env.controller().start_run(None)
    assert env.state.active == second.run_id != first.run_id
    assert "migration_done" not in env.state.marks


@pytest.mark.parametrize("status,code", [("loading", "RUN_ACTIVE"), ("building", "RUN_ACTIVE"),
                                         ("awaiting_approval", "MIGRATION_AWAITING_APPROVAL")])
def test_start_run_refused_while_a_migration_run_is_in_progress_or_awaits_approval(env, status, code):
    first = env.controller().start_run(None)
    env.state.runs[first.run_id] = dataclasses.replace(env.state.runs[first.run_id], status=status)
    env.clock.t += 60
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None)
    assert err.value.code == code
    assert len(env.state.runs) == 1 and len(env.queue.sent) == 4


def test_a_delivered_migration_run_refuses_a_new_migration_before_its_marks_are_written(env):
    first = env.controller().start_run(None)        # approve-load was killed after the run write, before the marks
    env.state.runs[first.run_id] = dataclasses.replace(env.state.runs[first.run_id], status="delivered", load_id="L001")
    env.clock.t += 60
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None)
    assert err.value.code == "MIGRATION_DONE"


@pytest.mark.parametrize("failed_in", ["loading", "approval", "operator"])
def test_a_new_migration_is_allowed_after_a_migration_run_failed_without_an_approved_load(env, failed_in):
    first = env.controller().start_run(None)
    env.state.runs[first.run_id] = dataclasses.replace(env.state.runs[first.run_id], status="failed", load_id="L001",
                                                       etl_run=7, failed_in=failed_in)
    env.clock.t += 60
    second = env.controller().start_run(None)
    assert env.state.active == second.run_id != first.run_id and env.state.marks == {}


def test_start_run_refused_while_migration_done_mark_is_set(env):
    env.state.runs["R20261201000000"] = Run("R20261201000000", "delta", "failed", None, "2026-12-01T00:00:00Z", 2)
    env.state.active = "R20261201000000"            # a later (delta) run owns the pointer now
    env.state.marks["migration_done"] = "R20261101000000"
    with pytest.raises(ControllerError) as err:
        env.controller().start_run(None)
    assert err.value.code == "MIGRATION_DONE"
    assert env.state.active == "R20261201000000" and env.queue.sent == []


def test_start_run_send_failure_is_repaired_by_same_id_resend(env):
    env.queue.fail_send = True
    with pytest.raises(ConnectionError):
        env.controller().start_run(None)
    stored = run_of(env)
    assert len(stored.bootstrap) == 4 and env.queue.sent == []
    env.queue.fail_send = False
    ctl = env.controller()                       # restarted service
    ctl.tick()
    assert env.queue.sent == []                  # not yet due
    env.clock.t += planner.RESEND_AFTER_S + 1
    ctl.tick()
    assert {c.command_id: c.kind for c in env.queue.sent} == stored.bootstrap   # same ids: the agent journal dedupes
    assert run_of(env).bootstrap_sent_at == env.clock.t


def start_run_during_long_poll(env, other) -> None:
    """The fake queue's receive first lets a separate start-run task move the active pointer and the agent answer, the way the
    always-up service sees it while it sits in its 20 s long poll."""
    receive = env.queue.receive

    def receive_after_start(max_messages, wait_s):
        if env.queue.receives == 0:
            other.start_run(None)
            env.agent.answer()
        return receive(max_messages, wait_s)

    env.queue.receive = receive_after_start


@pytest.mark.parametrize("previous", [None, "failed"])
def test_results_of_a_run_started_during_the_long_poll_are_applied(env, previous):
    if previous is not None:
        env.state.runs["R20261101000000"] = Run("R20261101000000", "migration", previous, None, "2026-11-01T00:00:00Z", 3)
        env.state.active = "R20261101000000"
    service = env.controller()                   # the always-up `run` task
    start_run_during_long_poll(env, env.controller())
    service.tick()
    run = run_of(env)
    assert run.run_id == "R20261123120000" and run.status == "extracting"
    assert set(run.bootstrap_done) == {"ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark"}
    assert env.queue.in_flight == [] and len(env.queue.deleted) == 4


def test_result_of_an_unknown_run_is_still_deleted_untouched(env):
    service = bootstrap(env)
    before = run_of(env)
    receipt = env.queue.push(encode(Result("c9999", "R20200101000000", "ping", "ok", {}, finished_at="x")))
    service.tick()
    assert receipt in env.queue.deleted and run_of(env) == before


# ---- extract commands and batch results ---------------------------------------------------------------------------------------

def synthetic_patients(count: int) -> list[tuple[int, str, int]]:
    return [(800000 + i, f"PMX{800000 + i}", 1) for i in range(count)]


def test_extract_commands_sent_after_bootstrap(env):
    bootstrap(env)
    batch = env.state.batches(run_of(env).run_id)[0]
    extracts = [c for c in env.queue.sent if c.kind.startswith("extract_")]
    assert sorted(c.kind for c in extracts) == ["extract_ehr", "extract_pm"]
    assert batch.steps == {"pm": "sent", "ehr": "sent"}
    assert {c.command_id for c in extracts} == set(batch.command_ids.values())
    ehr = next(c for c in extracts if c.kind == "extract_ehr")
    assert ehr.params == {"batch_id": "B0001", "pm_patient_ids": ["PMX900001", "PMX900002", "PMX900004"]}


def test_extract_commands_persisted_before_send_and_resent_after_restart(env):
    ctl = env.controller()
    ctl.start_run(None)
    env.agent.answer()
    env.queue.fail_send = True                   # the bootstrap results are applied, the extract sends fail
    with pytest.raises(ConnectionError):
        ctl.tick()
    batch = env.state.batches(run_of(env).run_id)[0]
    assert batch.steps == {"pm": "sent", "ehr": "sent"} and not any(c.kind.startswith("extract_") for c in env.queue.sent)
    env.queue.fail_send = False
    env.clock.t += planner.RESEND_AFTER_S + 1
    env.controller().tick()                      # restarted: the patient list is re-read from the object store
    extracts = {c.command_id: c for c in env.queue.sent if c.kind.startswith("extract_")}
    assert set(extracts) == set(batch.command_ids.values())
    ehr = next(c for c in extracts.values() if c.kind == "extract_ehr")
    assert ehr.params["pm_patient_ids"] == ["PMX900001", "PMX900002", "PMX900004"]


def test_batch_results_verify_steps_and_run_reaches_loading(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    run = run_of(env)
    assert env.state.batches(run.run_id)[0].steps == {"pm": "verified", "ehr": "verified"}
    assert run.status == "loading" and run.last_result_at == env.clock.t


def test_failed_step_fails_run(env):
    env.agent.fail = {"extract_ehr": "BAD_PARAMS"}
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    assert run_of(env).status == "failed"


def test_stale_batch_when_sending_skips_its_commands_until_next_tick(env):
    ctl = env.controller()
    ctl.start_run(None)
    ping = next(c for c in env.queue.sent if c.kind == "ping")
    env.agent.answered.add(ping.command_id)
    env.agent.answer()
    ctl.tick()                                   # three bootstrap kinds done, batch B0001 planned
    env.agent.answered.discard(ping.command_id)
    env.agent.answer()
    env.state.stale_on.add("put_batch")          # the extract-step write of B0001 loses to another writer
    assert ctl.tick() is None
    assert run_of(env).status == "extracting"
    assert not any(c.kind.startswith("extract_") for c in env.queue.sent)
    ctl.tick()
    assert sum(c.kind.startswith("extract_") for c in env.queue.sent) == 2


def test_end_to_end_in_memory_run(env):
    env.agent.patients = synthetic_patients(1300)    # 3 batches of up to 500
    ctl = env.controller()
    ctl.start_run(None)
    for _ in range(10):
        env.agent.answer()
        ctl.tick()
        if run_of(env).status != "extracting":
            break
    run = run_of(env)
    batches = env.state.batches(run.run_id)
    assert run.status == "loading"
    assert len(batches) == 3 and all(s == "verified" for b in batches for s in b.steps.values())
    assert run.pending_marks == {"pm": run.run_id, "ehr": WATERMARK} and env.state.marks == {}
    assert env.queue.inbox == [] and env.queue.in_flight == []
    assert len([c for c in env.queue.sent if c.kind.startswith("extract_")]) == 6


# ---- stage seam ---------------------------------------------------------------------------------------------------------------

def test_stage_seam_calls_registered_stages_and_persists_their_run(env):
    calls: list[str] = []

    def loading(run: Run) -> Run:
        calls.append(run.status)
        return dataclasses.replace(run, status="building", load_id="L001")

    def building(run: Run) -> Run:
        calls.append(run.status)
        return dataclasses.replace(run, status="awaiting_approval")

    ctl = bootstrap(env, env.controller({"loading": loading, "building": building}))
    env.agent.answer()
    ctl.tick()
    assert calls == ["loading"] and run_of(env).status == "building" and run_of(env).load_id == "L001"
    ctl.tick()
    assert calls == ["loading", "building"] and run_of(env).status == "awaiting_approval"


def test_the_stage_seam_writes_no_migration_done_mark(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()                                      # all verified, no stage yet: the run waits in loading
    staged = env.controller({"loading": lambda run: dataclasses.replace(run, status="building"),
                             "building": to_awaiting})
    staged.tick()
    staged.tick()
    assert run_of(env).status == "awaiting_approval" and "migration_done" not in env.state.marks   # approve-load writes it


def to_awaiting(run: Run) -> Run:
    return dataclasses.replace(run, status="awaiting_approval", load_id="L001")


def test_pending_marks_are_not_committed_when_the_load_is_built(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="building")
    env.controller({"building": to_awaiting}).tick()
    assert run_of(env).status == "awaiting_approval" and env.state.marks == {}   # approve-load commits them


def test_marks_are_not_committed_while_the_load_is_not_built(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="building", etl_run=7, load_id="L001")
    put_export(env, pids=["PMX900001", "PMX900002"])

    def network_down(key, path):
        raise ConnectionError("s3 down")

    env.objects.download = network_down
    box = FakeBox()
    ctx = stages.StageContext(env.state, env.objects, box, env.clock, CLIENT, BUCKET, logging.getLogger("test.marks"))
    staged = env.controller(stages.registry(ctx))
    assert staged.tick() is None                            # a transient build error does not escape the stage
    assert env.state.marks == {} and run_of(env).status == "building" and env.state.loads == {}


def test_without_a_stage_the_run_waits_in_loading_and_logs_once(env, caplog):
    ctl = bootstrap(env)
    env.agent.answer()
    with caplog.at_level("INFO", logger="oregon_sync.controller.service"):
        ctl.tick()
        ctl.tick()
        ctl.tick()
    assert run_of(env).status == "loading"
    assert sum("no_stage_configured" in r.getMessage() for r in caplog.records) == 1


# ---- liveness ---------------------------------------------------------------------------------------------------------------

def test_agent_silent_marks_unavailable_and_keeps_watermark(env):
    env.state.marks = dict(OLD_MARKS)
    ctl = bootstrap(env)                         # extract commands outstanding, the agent goes quiet
    sent = len(env.queue.sent)
    assert silence(env, ctl) == 3
    run = run_of(env)
    assert run.status == "agent_unavailable"
    assert env.state.marks == OLD_MARKS           # both marks exactly as they were
    assert run.pending_marks == {"pm": run.run_id, "ehr": WATERMARK}
    assert len(env.queue.sent) == sent           # nothing sent once the agent is judged silent
    restarted = env.controller()                 # ECS restarts the task after exit 3
    for _ in range(5):
        env.clock.t += svc.AGENT_SILENT_S
        assert restarted.tick() is None
    assert run_of(env) == run and env.state.marks == OLD_MARKS and len(env.queue.sent) == sent


def test_agent_not_silent_before_threshold(env):
    ctl = bootstrap(env)
    env.clock.t += svc.AGENT_SILENT_S - 1
    assert ctl.tick() is None
    assert run_of(env).status == "extracting"


def test_agent_silent_during_bootstrap(env):
    ctl = env.controller()
    ctl.start_run(None)
    assert silence(env, ctl) == 3
    assert run_of(env).status == "agent_unavailable"


def test_silence_not_judged_without_outstanding_commands(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()                                   # loading: nothing outstanding
    env.clock.t += 10 * svc.AGENT_SILENT_S
    assert ctl.tick() is None
    assert run_of(env).status == "loading"


def test_poison_step_ends_in_stable_agent_unavailable_without_flapping(env):
    env.agent.patients = synthetic_patients(1300)    # 3 batches
    env.agent.drop = {"extract_ehr"}                 # one kind is never answered; everything else completes
    env.controller().start_run(None)
    ticks = {"n": 0}

    def stop() -> bool:                              # before every tick: the agent answers, 10 minutes pass
        ticks["n"] += 1
        if ticks["n"] > 120:                         # 120 x 600 s: ten AGENT_SILENT_S windows
            return True
        env.agent.answer()
        env.clock.t += 600
        return False

    codes, statuses = [], []
    while ticks["n"] <= 120:
        codes.append(env.controller().run_forever(stop))   # each call is one task life; exit 3 -> ECS restarts it
        statuses.append(run_of(env).status)
    assert codes == [3, 0]                           # exactly one exit 3, then the restarted task idles until stopped
    run = run_of(env)
    assert statuses == ["agent_unavailable", "agent_unavailable"]
    assert planner.outstanding(env.state.batches(run.run_id)) > 0


def test_poison_step_after_trip_changes_nothing_and_sends_nothing(env):
    env.agent.drop = {"extract_ehr"}
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    assert silence(env, ctl) == 3
    frozen, sent = run_of(env), len(env.queue.sent)
    restarted = env.controller()
    for _ in range(30):
        env.clock.t += planner.RESEND_AFTER_S
        env.agent.answer()
        assert restarted.tick() is None
    assert run_of(env) == frozen and len(env.queue.sent) == sent   # no status change, no re-sends


def test_matching_result_resumes_the_run_and_is_applied(env):
    env.agent.drop = {"extract_ehr"}
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    assert silence(env, ctl) == 3
    ehr = next(c for c in env.queue.sent if c.kind == "extract_ehr")
    env.queue.push(encode(env.agent.result(ehr)))    # the agent is back: the outstanding step's answer arrives
    env.controller().tick()
    run = run_of(env)
    assert run.status == "loading" and run.last_result_at == env.clock.t
    assert env.state.batches(run.run_id)[0].steps == {"pm": "verified", "ehr": "verified"}
    assert env.queue.in_flight == []


def test_matching_bootstrap_result_resumes_to_planning(env):
    ctl = env.controller()
    ctl.start_run(None)
    assert silence(env, ctl) == 3
    ping = next(c for c in env.queue.sent if c.kind == "ping")
    env.queue.push(encode(env.agent.result(ping)))
    ctl.tick()
    run = run_of(env)
    assert run.status == "planning" and run.bootstrap_done == ("ping",) and run.last_result_at == env.clock.t


def test_late_duplicate_does_not_resume(env):
    env.agent.drop = {"extract_ehr"}
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()                                       # the pm step is verified
    assert silence(env, ctl) == 3
    frozen = run_of(env)
    pm = next(c for c in env.queue.sent if c.kind == "extract_pm")
    receipt = env.queue.push(encode(env.agent.result(pm)))   # SQS redelivers the already-applied pm result
    ctl.tick()
    assert run_of(env) == frozen and receipt in env.queue.deleted


def test_redelivered_result_does_not_reset_the_silence_clock(env):
    ctl = bootstrap(env)
    ping = next(c for c in env.queue.sent if c.kind == "ping")
    before = run_of(env)
    env.clock.t += 3000
    receipt = env.queue.push(encode(env.agent.result(ping)))  # the bootstrap ping again: already applied
    ctl.tick()
    assert run_of(env) == before and receipt in env.queue.deleted


# ---- run_forever --------------------------------------------------------------------------------------------------------------

def test_run_forever_returns_3_when_agent_silent(env):
    ctl = bootstrap(env)
    env.clock.t += svc.AGENT_SILENT_S
    assert ctl.run_forever(lambda: False) == 3


def test_run_forever_stops_on_request(env):
    ctl = env.controller()
    stops = iter([False, False, True])
    assert ctl.run_forever(lambda: next(stops)) == 0
    assert env.queue.receives == 2


def test_run_forever_does_not_resume_and_idles_on_the_long_poll(env):
    ctl = bootstrap(env)
    assert silence(env, ctl) == 3
    frozen, receives = run_of(env), env.queue.receives
    stops = iter([False] * 5 + [True])
    assert env.controller().run_forever(lambda: next(stops)) == 0
    assert run_of(env) == frozen and env.queue.receives == receives + 5


def test_run_forever_logs_class_name_and_returns_1(env, caplog):
    def broken(max_messages, wait_s):
        raise ValueError("PMX900001 leaked text")

    env.queue.receive = broken
    with caplog.at_level("INFO", logger="oregon_sync.controller.service"):
        assert env.controller().run_forever(lambda: False) == 1
    text = caplog.text
    assert "ValueError" in text and "PMX" not in text


# ---- marks --------------------------------------------------------------------------------------------------------------------

def delta_view(env) -> Run:
    return dataclasses.replace(run_of(env), phase="delta")      # marks of a delta run: no migration_done


def test_commit_marks_writes_pending_marks(env):
    bootstrap(env)
    marks.commit_run_marks(env.state, delta_view(env), None)
    assert env.state.marks == {"pm": run_of(env).run_id, "ehr": WATERMARK}
    marks.commit_run_marks(env.state, delta_view(env), None)      # idempotent
    assert env.state.marks == {"pm": run_of(env).run_id, "ehr": WATERMARK}


def test_commit_marks_never_moves_ehr_watermark_backwards(env):
    later = "2026-12-01T00:00:00"
    env.state.marks = {"ehr": later, "pm": "R20261101000000"}
    bootstrap(env)
    marks.commit_run_marks(env.state, delta_view(env), None)
    assert env.state.marks == {"ehr": later, "pm": run_of(env).run_id}


def test_commit_marks_never_moves_pm_mark_backwards(env):
    later = "R20261201000000"                       # a later run's snapshot is already committed
    env.state.marks = {"pm": later}
    bootstrap(env)
    marks.commit_run_marks(env.state, delta_view(env), None)
    assert env.state.marks == {"pm": later, "ehr": WATERMARK}


def test_commit_marks_sets_last_load_numerically_and_migration_done_last(env):
    bootstrap(env)
    env.state.marks["last_load"] = "L999"
    marks.commit_run_marks(env.state, delta_view(env), "L1000")    # L1000 > L999 although "L1000" < "L999" as text
    assert env.state.marks["last_load"] == "L1000"
    marks.commit_run_marks(env.state, delta_view(env), "L998")
    assert env.state.marks["last_load"] == "L1000" and "migration_done" not in env.state.marks
    order = []
    real = env.state.set_mark
    env.state.set_mark = lambda name, value, expected: (order.append(name), real(name, value, expected))
    env.state.marks = {}
    marks.commit_run_marks(env.state, run_of(env), "L001")         # a migration run
    assert order == ["ehr", "pm", "last_load", "migration_done"]


# ---- concurrent start-run -----------------------------------------------------------------------------------------------------

def test_losing_a_concurrent_start_run_is_refused_as_run_active(env, caplog):
    env.state.active = "R20261123115959"            # the other start-run moved the pointer after this one read it
    env.state.get_active_run_id = lambda: None      # what this start-run read before that
    with caplog.at_level("INFO", logger="oregon_sync.controller.service"), pytest.raises(ControllerError) as err:
        env.controller().start_run(None)
    assert err.value.code == "RUN_ACTIVE"
    assert env.state.active == "R20261123115959" and env.queue.sent == []
    assert "run_orphaned run=R20261123120000" in caplog.text   # the orphan planning item is harmless and named


def test_same_second_start_run_is_refused_as_run_active(env):
    env.controller().start_run(None)
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="failed")
    with pytest.raises(ControllerError) as err:      # same clock second: the run id already exists
        env.controller().start_run(None)
    assert err.value.code == "RUN_ACTIVE"


# ---- Phase 1 end to end -------------------------------------------------------------------------------------------------------

def test_end_to_end_in_memory_phase1_to_an_approved_load(env):
    env.agent.patients = synthetic_patients(1300)    # 3 batches
    box = FakeBox()
    ctx = stages.StageContext(env.state, env.objects, box, env.clock, CLIENT, BUCKET, logging.getLogger("test.e2e"))
    ctl = env.controller(stages.registry(ctx))
    ctl.start_run(None)
    for _ in range(10):                              # agent extracts, controller verifies
        env.agent.answer()
        ctl.tick()
        if run_of(env).status != "extracting":
            break
    for _ in range(5):                               # one batch into staging per tick
        if run_of(env).status != "loading":
            break
        ctl.tick()
    run = run_of(env)
    assert run.status == "building" and [b[0] for b in box.loads] == ["B0001", "B0002", "B0003"]
    assert [b[2] for b in box.loads] == [True, False, False]
    ctl.tick()
    assert run_of(env).status == "building" and run_of(env).load_id is None   # waits for the operator's ETL
    put_export(env, pids=[pid for _, pid, _ in env.agent.patients])   # ETL run 7 on oregano_stage: the run's patients
    env.operator().etl_done(7, None)
    ctl.tick()                                       # load id stored
    ctl.tick()                                       # load built
    run = run_of(env)
    assert (run.status, run.load_id, run.etl_run) == ("awaiting_approval", "L001", 7)
    assert env.state.marks == {}                                    # every mark moves on approval
    prefix = f"{CLIENT}/athena-loads/L001/"
    recon = json.loads(env.objects.data[prefix + "reconciliation.json"])
    assert recon["balanced"] is True and recon["batches"] == 3 and recon["patients"] == 1300
    assert recon["clinical"]["EHR_S01_problems"] == {"rows_in": 1300, "rows_out": 1300, "batches": 3}
    assert recon["staging"]["PatientProfile"] == {"landed": 1300, "loaded": 1300, "nulled": 0}
    status = "\n".join(env.operator().status(None))
    assert "load_id=L001" in status and "PMX" not in status
    copied = env.operator().approve_load("L001", "Ops Reviewer")
    approved = sorted(k.removeprefix(prefix + "approved/") for k in env.objects.keys(prefix + "approved/"))
    assert copied == len(approved) and "clinical/EHR_S01_problems.csv" in approved and "demographicsmatch.csv" in approved
    assert not any(n.startswith("_hashes/") or n == "reconciliation.json" for n in approved)
    assert env.state.loads["L001"].status == "approved" and run_of(env).status == "delivered"
    assert env.state.marks == {"pm": run.run_id, "ehr": WATERMARK, "last_load": "L001", "migration_done": run.run_id}
    env.clock.t += 60
    with pytest.raises(ControllerError) as err:
        ctl.start_run(None)
    assert err.value.code == "MIGRATION_DONE"
