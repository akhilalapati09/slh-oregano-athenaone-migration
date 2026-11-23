"""The delta scheduler: the pure decision (scheduler.due) and its wiring in the service loop and the sync-now command, over
the in-memory fakes with a fake clock. Synthetic data only.   py -m pytest oregon_sync/controller/tests/test_scheduler.py -q"""
from __future__ import annotations

import dataclasses

import pytest

from oregon_sync.controller import scheduler
from oregon_sync.controller.items import utc_iso
from oregon_sync.controller import service as svc
from oregon_sync.controller.operator import ControllerError
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, START, run_of
from oregon_sync.controller.tests.test_delta_runs import OLD_RUN, migration_delivered

H = 3600


@pytest.mark.parametrize("migration_done,active,started,sync_request,expected", [
    (False, None, None, None, None),                                   # never before an approved migration
    (True, None, None, None, "interval"),                              # no delta yet: due at once
    (True, None, START - 23 * H, None, None),
    (True, None, START - 24 * H, None, "interval"),
    (True, None, START - 1 * H, "pending:2026-11-23T11:59:00Z", "requested"),
    (True, None, START - 1 * H, "done:2026-11-23T11:59:00Z", None),
    (True, "failed", START - 24 * H, None, "interval"),               # a failed / finished run does not block
    (True, "empty", START - 24 * H, None, "interval"),
    (True, "delivered", START - 24 * H, "pending:x", "requested"),
    (True, "agent_unavailable", START - 48 * H, "pending:x", None),   # in progress: owns the agent
    (True, "awaiting_approval", START - 48 * H, "pending:x", None),   # the next baseline would be ambiguous
    (True, "loading", START - 48 * H, None, None),
])
def test_due(migration_done, active, started, sync_request, expected):
    started_iso = None if started is None else utc_iso(started)
    assert scheduler.due(START, migration_done, active, started_iso, 24, sync_request) == expected


@pytest.mark.parametrize("value,hours", [(None, 24), ("1", 1), ("168", 168), (" 12 ", 12)])
def test_interval_from_the_environment(value, hours):
    assert scheduler.interval_hours(value) == hours


@pytest.mark.parametrize("value", ["0", "169", "x", "1.5", ""])
def test_a_bad_interval_is_refused(value):
    with pytest.raises(ValueError):
        scheduler.interval_hours(value)


def scheduled(env):
    return svc.Controller(env.state, env.queue, env.objects, CLIENT, BUCKET, env.clock, env.ids, {}, schedule_hours=24)


def finish(env, ctl) -> None:
    env.agent.answer()
    ctl.tick()                                                         # nothing changed: the delta ends empty


def test_scheduler_runs_at_interval_and_on_demand(env):
    migration_delivered(env)
    ctl = scheduled(env)
    ctl.tick()
    first = run_of(env)
    assert (first.phase, first.status) == ("delta", "planning")       # no delta yet: due at once
    finish(env, ctl)
    assert run_of(env).status == "empty"
    env.clock.t += 23 * H
    ctl.tick()
    assert env.state.active == first.run_id                           # not yet
    env.operator().sync_now()                                          # the operator asks for one now
    ctl.tick()
    second = run_of(env)
    assert second.run_id != first.run_id and second.phase == "delta"
    assert env.state.marks["sync_request"].startswith("done:")        # consumed once
    finish(env, ctl)
    env.clock.t += 1 * H
    ctl.tick()
    assert env.state.active == second.run_id                          # the request is not reused; the interval restarts
    env.clock.t += 24 * H
    ctl.tick()
    assert env.state.active != second.run_id and run_of(env).phase == "delta"


def test_no_delta_before_the_migration_is_approved(env):
    ctl = scheduled(env)
    env.clock.t += 100 * H
    ctl.tick()
    assert env.state.active is None and env.queue.sent == []
    with pytest.raises(ControllerError) as err:
        env.operator().sync_now()
    assert err.value.code == "NO_MIGRATION"


@pytest.mark.parametrize("status", ["awaiting_approval", "agent_unavailable"])
def test_a_run_in_progress_blocks_the_next_cycle(env, status):
    migration_delivered(env)
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], status=status)
    env.operator().sync_now()
    ctl = scheduled(env)
    env.clock.t += 100 * H
    ctl.tick()
    assert env.state.active == OLD_RUN and env.state.marks["sync_request"].startswith("pending:")


def test_without_a_schedule_the_loop_starts_nothing(env):
    migration_delivered(env)
    env.controller().tick()
    assert env.state.active == OLD_RUN


def test_status_of_a_delta_shows_its_touched_counts_and_outcome(env):
    migration_delivered(env)
    env.controller().start_run(None, phase="delta")
    env.agent.answer()
    env.controller().tick()
    lines = env.operator().status(None)
    assert "touched patients=0 from_pm=0 from_ehr=0 both=0 new=0 unknown_ehr_ids=0 invalid_ehr_ids=0 excluded_ehr_ids=0" \
        in lines
    assert "outcome=empty" in lines and not any("PMX" in line for line in lines)



def test_sync_now_full_snapshot_starts_a_full_snapshot_delta_once(env):
    migration_delivered(env)
    env.operator().sync_now(full_snapshot=True)
    ctl = scheduled(env)
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], started_at="2026-11-23T11:00:00Z",
                                                  phase="delta")   # a delta started an hour ago: only the request
    ctl.tick()
    run = run_of(env)
    assert run.run_id != OLD_RUN and run.full_snapshot is True
    assert env.state.marks["sync_request"].startswith("done:")


def test_a_request_is_cleared_only_after_its_run_started(env):
    migration_delivered(env)
    env.operator().sync_now()
    ctl = scheduled(env)

    def refused(manifest_sha256, phase, **options):
        raise ControllerError("RUN_ACTIVE")

    ctl.start_run = refused
    ctl.tick()
    assert env.state.marks["sync_request"].startswith("pending:")   # kept for the next tick


def test_the_interval_runs_from_the_active_delta_runs_start(env):
    migration_delivered(env)
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], phase="delta", status="empty",
                                                  started_at="2026-11-23T00:00:00Z")   # started 12 h ago
    ctl = scheduled(env)
    ctl.tick()
    assert env.state.active == OLD_RUN
    env.clock.t += 12 * H
    ctl.tick()
    assert env.state.active != OLD_RUN


# ---- follow-up F2: pausing the schedule -------------------------------------------------------------------------------------

@pytest.mark.parametrize("sync_request,expected", [(None, None), ("pending:x", "requested"), ("pending-full:x", "requested")])
def test_a_paused_schedule_starts_no_interval_delta_but_honours_sync_now(sync_request, expected):
    assert scheduler.due(START, True, None, None, 24, sync_request, paused=True) == expected


def test_pause_and_resume_schedule_with_a_fake_clock(env):
    migration_delivered(env)
    env.state.runs[OLD_RUN] = dataclasses.replace(env.state.runs[OLD_RUN], phase="delta", status="empty",
                                                  started_at="2026-11-22T12:00:00Z")   # a delta 24 h ago: due
    assert env.operator().pause_schedule("Ops Reviewer") == "paused"
    assert "schedule=paused" in env.operator().status(None)
    ctl = scheduled(env)
    env.clock.t += 48 * H
    ctl.tick()
    assert env.state.active == OLD_RUN                                  # paused: the interval starts nothing
    env.operator().sync_now()                                           # the final delta of a cutover freeze
    ctl.tick()
    requested = run_of(env)
    assert requested.run_id != OLD_RUN
    env.state.runs[requested.run_id] = dataclasses.replace(requested, status="empty")
    env.clock.t += 48 * H
    ctl.tick()
    assert env.state.active == requested.run_id                         # still paused
    assert env.operator().resume_schedule("Ops Reviewer") == "active"
    assert "schedule=active" in env.operator().status(None)
    ctl.tick()
    assert env.state.active != requested.run_id                         # the interval runs again


def test_pause_schedule_validates_the_operator_and_writes_conditionally(env):
    with pytest.raises(ControllerError) as err:
        env.operator().pause_schedule("name; rm -rf")
    assert err.value.code == "BAD_APPROVER"
    env.operator().pause_schedule("Ops Reviewer")
    assert env.state.marks["schedule"].startswith("paused|") and "Ops Reviewer" in env.state.marks["schedule"]



def test_a_plain_sync_now_does_not_drop_a_pending_full_snapshot_request(env):
    migration_delivered(env)
    env.operator().sync_now(full_snapshot=True)
    env.clock.t += 60
    assert env.operator().sync_now().startswith("pending-full:")           # full wins


def test_a_request_already_served_by_the_active_run_is_cleared_not_run_again(env):
    migration_delivered(env)
    request = env.operator().sync_now(full_snapshot=True)
    ctl = scheduled(env)
    real = env.state.set_mark

    def killed_on_clear(name, value, expected):
        if name == "sync_request" and value.startswith("done:"):
            raise RuntimeError("killed")
        real(name, value, expected)

    env.state.set_mark = killed_on_clear
    with pytest.raises(RuntimeError):
        ctl.tick()                                                         # started, then killed before the clear
    served = run_of(env)
    assert served.request == request and env.state.marks["sync_request"] == request
    env.state.set_mark = real
    env.state.runs[served.run_id] = dataclasses.replace(served, status="empty")
    ctl.tick()
    assert env.state.active == served.run_id and env.state.marks["sync_request"].startswith("done:")


def test_a_refused_scheduled_start_is_logged_once_per_state_change(env, caplog):
    migration_delivered(env)
    ehr = env.state.marks.pop("ehr")                                   # start_run refuses NO_MIGRATION on every tick
    ctl = scheduled(env)
    with caplog.at_level("WARNING", logger="oregon_sync.controller.service"):
        for _ in range(3):
            ctl.tick()
            env.clock.t += 20
    assert caplog.text.count("delta_not_started") == 1 and env.state.active == OLD_RUN
    env.state.marks["ehr"] = ehr
    ctl.tick()
    assert run_of(env).phase == "delta"                                # started: a later refusal is logged again
    caplog.clear()
    env.state.marks.pop("ehr")
    env.state.runs[env.state.active] = dataclasses.replace(run_of(env), status="empty")
    env.clock.t += 25 * H
    with caplog.at_level("WARNING", logger="oregon_sync.controller.service"):
        ctl.tick()
        ctl.tick()
    assert caplog.text.count("delta_not_started") == 1
