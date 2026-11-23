"""Unit tests for oregon_sync/controller/results.py, plus a pure end-to-end loop with the planner. Synthetic data, no AWS.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from itertools import count

import pytest

from oregon_sync.common.protocol import Artifact, Item, Result
from oregon_sync.controller.items import Batch, Run, batch_to_item, item_to_batch, validate_batch
from oregon_sync.controller.planner import (
    MAX_ATTEMPTS,
    MAX_IN_FLIGHT,
    RESEND_AFTER_S,
    WINDOW_RETRY_S,
    all_verified,
    any_failed,
    next_commands,
    plan_batches,
)
from oregon_sync.controller.results import apply_result

NOW = 1_800_000_000.0
FINISHED = "2027-01-15T08:10:00Z"  # NOW + 600 s
RUN = Run("r1", "migration", "extracting", None, "2026-11-23T00:00:00Z", 1)
GOOD = Artifact("acme/sync/r1/batches/B0001/pm/patient.csv.gz", "ab" * 32, 10, 1)
BAD = Artifact("acme/sync/r1/batches/B0001/pm/visit.csv.gz", "cd" * 32, 10, 1)


def sent_batch(step="pm", attempts=1, version=2):
    return Batch("r1", "B0001", (1, 2), {"pm": "sent", "ehr": "sent"}, {"pm": attempts, "ehr": 1},
                 {"pm": "c-pm", "ehr": "c-ehr"}, {"pm": NOW, "ehr": NOW}, version)


def result(command_id="c-pm", kind="extract_pm", status="ok", artifacts=(GOOD,), error_code=None, finished_at=FINISHED,
           items=()):
    return Result(command_id, "r1", kind, status, {"patient": 1}, tuple(artifacts), tuple(items), {}, error_code, finished_at)


def verify_ok(_artifact):
    return "verified"


def assert_writable(new, old):
    validate_batch(new)
    assert item_to_batch(batch_to_item(new)) == new
    assert new.version == old.version + 1


def test_ok_result_with_all_artifacts_verified_marks_step_verified():
    old = sent_batch()
    run, (new,) = apply_result(RUN, [old], result(artifacts=(GOOD, GOOD)), verify_ok)
    assert run is RUN
    assert new.steps == {"pm": "verified", "ehr": "sent"} and new.attempts == old.attempts
    assert new.command_ids == old.command_ids
    assert_writable(new, old)


def test_partial_attachments_result_is_verified():
    old = Batch("r1", "B0001", (1,), {"pm": "verified", "ehr": "verified", "attachments": "sent"},
                {"pm": 1, "ehr": 1, "attachments": 1}, {"attachments": "c-att"}, {"attachments": NOW}, 5)
    res = result("c-att", "extract_attachments", "partial", items=(Item("D1", "rejected", "FILE_MISSING"),))
    _, (new,) = apply_result(RUN, [old], res, verify_ok)
    assert new.steps["attachments"] == "verified"


def test_attachments_with_zero_artifacts_is_verified():
    old = Batch("r1", "B0001", (1,), {"pm": "verified", "attachments": "sent"}, {"pm": 1, "attachments": 1},
                {"attachments": "c-att"}, {"attachments": NOW}, 5)
    _, (new,) = apply_result(RUN, [old], result("c-att", "extract_attachments", artifacts=()), verify_ok)
    assert new.steps["attachments"] == "verified"


@pytest.mark.parametrize("command_id,kind", [("c-pm", "extract_pm"), ("c-ehr", "extract_ehr")])
def test_pm_or_ehr_with_zero_artifacts_is_retried(command_id, kind):
    old = sent_batch()
    _, (new,) = apply_result(RUN, [old], result(command_id, kind, artifacts=()), verify_ok)
    step = kind.removeprefix("extract_")
    assert new.steps[step] == "planned" and step not in new.command_ids and step not in new.sent_at


def test_one_bad_artifact_keeps_step_unverified():
    old = sent_batch()
    for outcome in ("missing", "mismatch"):
        _, (new,) = apply_result(RUN, [old], result(artifacts=(GOOD, BAD)),
                                 lambda a, o=outcome: "verified" if a == GOOD else o)
        assert new.steps["pm"] == "planned"
        assert "pm" not in new.command_ids and "pm" not in new.sent_at
        assert new.attempts == old.attempts  # counted at send time
        assert new.command_ids == {"ehr": "c-ehr"} and new.steps["ehr"] == "sent"
        assert_writable(new, old)


def test_failed_result_clears_command_id_and_next_send_uses_new_id():
    old = sent_batch()
    _, (reverted,) = apply_result(RUN, [old], result(status="failed", artifacts=(), error_code="QUERY_FAILED"), verify_ok)
    assert reverted.steps["pm"] == "planned" and "pm" not in reverted.command_ids and reverted.attempts["pm"] == 1
    commands, (resent,) = next_commands(RUN, [reverted], NOW + 1, lambda: "c-new", {1: "000001", 2: "000002"})
    assert [(c.kind, c.command_id) for c in commands] == [("extract_pm", "c-new")]
    assert resent.command_ids["pm"] == "c-new" and resent.attempts["pm"] == 2


def test_handler_exception_class_code_is_retried():
    _, (new,) = apply_result(RUN, [sent_batch()], result(status="failed", artifacts=(), error_code="KeyError"), verify_ok)
    assert new.steps["pm"] == "planned"


@pytest.mark.parametrize("code", ["BAD_PARAMS", "MANIFEST_CHANGED"])
def test_permanent_error_fails_step_at_once(code):
    old = sent_batch()
    _, (new,) = apply_result(RUN, [old], result(status="failed", artifacts=(), error_code=code), verify_ok)
    assert new.steps["pm"] == "failed"
    assert_writable(new, old)


def test_outside_window_does_not_burn_attempt():
    old = sent_batch(attempts=2)
    _, (new,) = apply_result(RUN, [old], result(status="failed", artifacts=(), error_code="OUTSIDE_WINDOW"), verify_ok)
    assert new.steps["pm"] == "planned" and new.attempts["pm"] == 1
    assert "pm" not in new.command_ids
    assert new.sent_at["pm"] == NOW + 600
    assert_writable(new, old)
    pm_ids = {1: "000001", 2: "000002"}
    assert next_commands(RUN, [new], NOW + 600 + WINDOW_RETRY_S - 1, lambda: "c-new", pm_ids)[0] == []
    commands, _ = next_commands(RUN, [new], NOW + 600 + WINDOW_RETRY_S, lambda: "c-new", pm_ids)
    assert [c.command_id for c in commands] == ["c-new"]


def test_outside_window_with_unparsable_finished_at_keeps_previous_sent_at():
    old = sent_batch()
    res = result(status="failed", artifacts=(), error_code="OUTSIDE_WINDOW", finished_at="not-a-time")
    _, (new,) = apply_result(RUN, [old], res, verify_ok)
    assert new.sent_at["pm"] == NOW and new.attempts["pm"] == 0


@pytest.mark.parametrize("finished_at,expected", [
    ("2027-01-15T13:00:00Z", NOW + RESEND_AFTER_S),  # agent clock 5 h fast: back-off capped
    ("2027-01-15T07:00:00Z", NOW),                   # agent clock 1 h slow: never before the send
])
def test_outside_window_clamps_agent_clock_skew(finished_at, expected):
    res = result(status="failed", artifacts=(), error_code="OUTSIDE_WINDOW", finished_at=finished_at)
    _, (new,) = apply_result(RUN, [sent_batch()], res, verify_ok)
    assert new.sent_at["pm"] == expected


def test_outside_window_never_repeats_forever_at_max_attempts():
    old = sent_batch(attempts=MAX_ATTEMPTS)
    _, (new,) = apply_result(RUN, [old], result(status="failed", artifacts=(), error_code="OUTSIDE_WINDOW"), verify_ok)
    assert new.attempts["pm"] == MAX_ATTEMPTS - 1


def test_late_or_duplicate_result_changes_nothing():
    old = sent_batch()
    _, (done,) = apply_result(RUN, [old], result(), verify_ok)
    assert apply_result(RUN, [done], result(), verify_ok) == (RUN, [])
    assert apply_result(RUN, [done], result(status="failed", artifacts=(), error_code="QUERY_FAILED"), verify_ok) == (RUN, [])


@pytest.mark.parametrize("res", [
    result(kind="unknown", status="failed", artifacts=(), error_code="BAD_VERSION"),
    result(command_id="c-boot", kind="ping"),
    result(command_id="c-stale"),
    result(kind="extract_ehr"),  # id of the pm step but another kind
])
def test_unmatched_result_changes_nothing(res):
    assert apply_result(RUN, [sent_batch()], res, verify_ok) == (RUN, [])


def test_verify_error_propagates():
    def boom(_artifact):
        raise RuntimeError("s3 down")

    with pytest.raises(RuntimeError):
        apply_result(RUN, [sent_batch()], result(), boom)


def test_end_to_end_each_step_sent_exactly_once():
    patient_ids = list(range(1, 8))
    pm_ids = {p: f"{p:06d}" for p in patient_ids}
    state = {b.batch_id: b for b in plan_batches("r1", patient_ids, size=3)}
    assert len(state) == 3
    counter = count(1)
    sends = Counter()
    now = NOW
    for _ in range(10):
        if all_verified(list(state.values())):
            break
        commands, changed = next_commands(RUN, sorted(state.values(), key=lambda b: b.batch_id), now,
                                          lambda: f"c{next(counter)}", pm_ids)
        state |= {b.batch_id: b for b in changed}
        for c in commands:
            sends[c.params["batch_id"], c.kind] += 1
            _, changed = apply_result(RUN, list(state.values()), result(c.command_id, c.kind), verify_ok)
            state |= {b.batch_id: b for b in changed}
        now += 60
    assert all_verified(list(state.values()))
    assert len(sends) == 6 and set(sends.values()) == {1}
    assert all(b.attempts == {"pm": 1, "ehr": 1} for b in state.values())


# ---- serial-agent timelines (the agent processes one command at a time, FIFO, and replays journaled command ids) -------------

SHA = "ab" * 32
HOUR = 3600.0


def _iso(at):
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SerialAgent:
    """Model of oregon_sync/agent/loop.py: FIFO queue, one command at a time taking `extract_s`, a journal answering a
    duplicate command id instantly with the stored result, nothing processed before `online_at`, and every extract refused
    with OUTSIDE_WINDOW (journaled too) while it starts before `window_opens_at`."""

    def __init__(self, extract_s, online_at=0.0, window_opens_at=0.0):
        self.extract_s, self.online_at, self.window_opens_at = extract_s, online_at, window_opens_at
        self.queue, self.journal, self.running, self.free_at = [], {}, None, online_at

    def send(self, commands, at):
        self.queue += [(c, at) for c in commands]

    def _finish(self, command, at, out):
        res = (result(command.command_id, command.kind, artifacts=(GOOD,), finished_at=_iso(at)) if at >= self.window_opens_at
               else result(command.command_id, command.kind, "failed", (), "OUTSIDE_WINDOW", _iso(at)))
        self.journal[command.command_id] = res
        out.append(res)
        self.free_at = at

    def advance(self, now):
        out = []
        while now >= self.online_at:
            if self.running:
                command, finish = self.running
                if finish > now:
                    break
                self.running = None
                self._finish(command, finish, out)
            if not self.queue:
                break
            command, queued_at = self.queue.pop(0)
            start = max(self.free_at, queued_at)
            if command.command_id in self.journal:
                out.append(self.journal[command.command_id])
                self.free_at = start
            elif start < self.window_opens_at:
                self._finish(command, start, out)
            else:
                self.running = (command, start + self.extract_s)
        return out


def simulate(agent, n_batches, tick_s, horizon_s, start=NOW):
    """Controller ticks: apply the agent's results, then plan and send. Returns the final state and what was observed."""
    patient_ids = list(range(1, n_batches + 1))
    pm_ids = {p: f"{p:06d}" for p in patient_ids}
    state = {b.batch_id: b for b in plan_batches("r1", patient_ids, size=1, with_attachments=True)}
    counter = count(1)
    seen = {"max_attempts": 0, "ignored_healthy": 0, "batches_sent": []}
    now = start
    while now <= start + horizon_s and not all_verified(state.values()):
        for res in agent.advance(now):
            _, changed = apply_result(RUN, list(state.values()), res, verify_ok)
            if res.status == "ok" and not changed:  # only a replay for an already verified step may be ignored
                owner = [b for b in state.values() for s, c in b.command_ids.items()
                         if c == res.command_id and b.steps[s] == "verified"]
                seen["ignored_healthy"] += not owner
            state |= {b.batch_id: b for b in changed}
        commands, changed = next_commands(RUN, list(state.values()), now, lambda: f"c{next(counter)}", pm_ids, SHA)
        state |= {b.batch_id: b for b in changed}
        agent.send(commands, now)
        seen["batches_sent"] += [(now, c.params["batch_id"]) for c in commands]
        seen["max_attempts"] = max([seen["max_attempts"], *(n for b in state.values() for n in b.attempts.values())])
        now += tick_s
    return list(state.values()), seen


@pytest.mark.parametrize("n_batches", [3, 6])
def test_serial_agent_slow_extracts_all_verified(n_batches):
    batches, seen = simulate(SerialAgent(extract_s=0.5 * HOUR), n_batches, tick_s=300, horizon_s=24 * HOUR)
    assert all_verified(batches) and any_failed(batches) == []
    assert seen["ignored_healthy"] == 0 and seen["max_attempts"] == 1


def test_agent_offline_four_hours_then_back_all_verified():
    batches, seen = simulate(SerialAgent(extract_s=0.5 * HOUR, online_at=NOW + 4 * HOUR), 3, tick_s=300,
                             horizon_s=24 * HOUR)
    assert all_verified(batches) and any_failed(batches) == []
    assert seen["ignored_healthy"] == 0 and seen["max_attempts"] <= 1


def test_closed_window_never_exceeds_cap_or_burns_attempts_then_run_completes():
    opens = NOW + 6 * HOUR
    batches, seen = simulate(SerialAgent(extract_s=0, window_opens_at=opens), 10, tick_s=60, horizon_s=12 * HOUR)
    sent_while_closed = {b for at, b in seen["batches_sent"] if at < opens}
    assert len(sent_while_closed) == MAX_IN_FLIGHT
    assert seen["max_attempts"] == 1
    assert all_verified(batches) and any_failed(batches) == []
