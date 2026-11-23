"""Unit tests for oregon_sync/controller/planner.py. Pure: synthetic ids, injected time and command ids, no AWS.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

import dataclasses
from itertools import count

import pytest

from oregon_sync.agent.handlers import MAX_BATCH_IDS
from oregon_sync.common.protocol import PROTOCOL_VERSION, Result, decode_command, encode
from oregon_sync.controller import planner
from oregon_sync.controller.items import Batch, Run, batch_to_item, item_to_batch, validate_batch
from oregon_sync.controller.planner import (
    MAX_ATTEMPTS,
    MAX_IN_FLIGHT,
    RESEND_AFTER_S,
    WINDOW_RETRY_S,
    all_verified,
    any_failed,
    next_commands,
    outstanding,
    plan_batches,
)
from oregon_sync.controller.results import apply_result

NOW = 1_800_000_000.0
RUN = Run("r1", "migration", "extracting", None, "2026-11-23T00:00:00Z", 1)
DELTA = dataclasses.replace(RUN, phase="delta")
SHA = "ab" * 32


def ids_from(prefix="c"):
    counter = count(1)
    return lambda: f"{prefix}{next(counter)}"


def pm_map(patient_ids):
    return {p: f"{p:06d}" for p in patient_ids}


def batch(batch_id="B0001", ids=(1, 2), steps=None, attempts=None, command_ids=None, sent_at=None, version=0):
    steps = steps or {"pm": "planned", "ehr": "planned"}
    return Batch("r1", batch_id, tuple(ids), dict(steps), dict(attempts or {s: 0 for s in steps}), dict(command_ids or {}),
                 dict(sent_at or {}), version)


def assert_writable(new, old):
    """What StateStore.put_batch requires: allowed steps/statuses, a round trip through the item form, version = old + 1."""
    validate_batch(new)
    assert item_to_batch(batch_to_item(new)) == new
    assert new.version == old.version + 1


def assert_agent_accepts(command):
    """The command survives the wire and its params have the shape oregon_sync/agent/handlers.py validates."""
    assert decode_command(encode(command)) == command
    assert command.version == PROTOCOL_VERSION
    params = command.params
    assert isinstance(params["batch_id"], str)
    if command.kind == "extract_pm":
        assert set(params) <= {"batch_id", "patient_profile_ids", "include_reference", "phase"}
        ids = params["patient_profile_ids"]
        assert 0 < len(ids) <= MAX_BATCH_IDS and all(type(i) is int for i in ids)
        assert isinstance(params["include_reference"], bool)
    elif command.kind == "extract_ehr":
        assert set(params) <= {"batch_id", "pm_patient_ids", "phase"}
        ids = params["pm_patient_ids"]
        assert 0 < len(ids) <= MAX_BATCH_IDS and all(type(i) is str and i for i in ids)
    else:
        assert command.kind == "extract_attachments"
        assert set(params) <= {"batch_id", "pm_patient_ids", "manifest_sha256", "phase"}
        assert all(type(i) is str and i for i in params["pm_patient_ids"])
        assert isinstance(params["manifest_sha256"], str)


# ---- plan_batches -------------------------------------------------------------------------------------------------------------

def test_plan_batches_covers_each_patient_once():
    patient_ids = list(range(1200, 0, -1)) + [5, 5, 700]
    batches = plan_batches("r1", patient_ids)
    assert [b.batch_id for b in batches] == ["B0001", "B0002", "B0003"]
    assert [len(b.patient_profile_ids) for b in batches] == [500, 500, 200]
    flat = [p for b in batches for p in b.patient_profile_ids]
    assert flat == list(range(1, 1201))
    for b in batches:
        assert b.run_id == "r1" and b.version == 0
        assert b.steps == {"pm": "planned", "ehr": "planned"} and b.attempts == {"pm": 0, "ehr": 0}
        assert b.command_ids == {} and b.sent_at == {}
        validate_batch(b)


def test_plan_batches_with_attachments_and_empty():
    (only,) = plan_batches("r1", [3, 1], with_attachments=True)
    assert only.steps == {"pm": "planned", "ehr": "planned", "attachments": "planned"}
    assert only.attempts == {"pm": 0, "ehr": 0, "attachments": 0}
    assert plan_batches("r1", []) == []


def test_plan_batch_ids_widen_beyond_9999():
    batches = plan_batches("r1", range(10_001), size=1)
    assert batches[9998].batch_id == "B9999" and batches[9999].batch_id == "B10000"


@pytest.mark.parametrize("size", [0, MAX_BATCH_IDS + 1])
def test_plan_batches_rejects_size_the_agent_cannot_take(size):
    with pytest.raises(ValueError):
        plan_batches("r1", [1], size=size)


# ---- next_commands: sending, cap, re-send -------------------------------------------------------------------------------------

def test_next_commands_caps_in_flight_and_resends_same_id():
    batches = plan_batches("r1", range(1, 11), size=2)  # 5 batches
    commands, changed = next_commands(RUN, batches, NOW, ids_from(), pm_map(range(1, 11)))
    assert sorted({c.params["batch_id"] for c in commands}) == ["B0001", "B0002", "B0003"]
    assert len(commands) == 2 * MAX_IN_FLIGHT and outstanding(changed) == 2 * MAX_IN_FLIGHT
    assert [b.batch_id for b in changed] == ["B0001", "B0002", "B0003"]
    for new, old in zip(changed, batches):
        assert_writable(new, old)
        assert new.steps == {"pm": "sent", "ehr": "sent"} and new.attempts == {"pm": 1, "ehr": 1}
        assert new.sent_at == {"pm": NOW, "ehr": NOW}
    first = {(c.params["batch_id"], c.kind): c.command_id for c in commands}

    state = {b.batch_id: b for b in batches} | {b.batch_id: b for b in changed}
    later = NOW + RESEND_AFTER_S + 1
    resent, changed2 = next_commands(RUN, list(state.values()), later, ids_from("x"), pm_map(range(1, 11)))
    assert {(c.params["batch_id"], c.kind): c.command_id for c in resent} == first  # same ids, no new batch started
    for new in changed2:
        assert new.attempts == {"pm": 1, "ehr": 1} and new.sent_at == {"pm": later, "ehr": later}  # same id: free
        assert_writable(new, state[new.batch_id])


def test_next_commands_does_not_resend_before_timeout():
    sent = batch(steps={"pm": "sent", "ehr": "sent"}, attempts={"pm": 1, "ehr": 1}, command_ids={"pm": "c1", "ehr": "c2"},
                 sent_at={"pm": NOW, "ehr": NOW})
    assert next_commands(RUN, [sent], NOW + RESEND_AFTER_S, ids_from(), pm_map([1, 2])) == ([], [])


def test_partially_done_batch_is_not_capped():
    in_flight = [batch(f"B000{i}", steps={"pm": "sent", "ehr": "sent"}, attempts={"pm": 1, "ehr": 1},
                       command_ids={"pm": f"p{i}", "ehr": f"e{i}"}, sent_at={"pm": NOW, "ehr": NOW}) for i in (1, 2, 3)]
    half = batch("B0004", steps={"pm": "verified", "ehr": "planned"}, attempts={"pm": 1, "ehr": 0}, version=2)
    fresh = batch("B0005")
    commands, changed = next_commands(RUN, in_flight + [half, fresh], NOW, ids_from(), pm_map([1, 2]))
    assert [(c.params["batch_id"], c.kind) for c in commands] == [("B0004", "extract_ehr")]
    assert [b.batch_id for b in changed] == ["B0004"]


def test_step_failed_after_max_attempts():
    """Every new-id send counts; after MAX_ATTEMPTS failed results the next send fails the step instead."""
    state = batch(steps={"pm": "planned", "ehr": "verified"}, attempts={"pm": 0, "ehr": 1}, version=4)
    new_id, now, sent_ids = ids_from(), NOW, []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        (command,), (state,) = next_commands(RUN, [state], now, new_id, pm_map([1, 2]))
        sent_ids.append(command.command_id)
        assert state.attempts["pm"] == attempt
        failed = Result(command.command_id, "r1", "extract_pm", "failed", {}, error_code="QUERY_FAILED", finished_at="")
        _, (state,) = apply_result(RUN, [state], failed, lambda _a: "verified")
        now += 1
    assert len(set(sent_ids)) == MAX_ATTEMPTS
    before = state
    commands, (new,) = next_commands(RUN, [state], now, new_id, pm_map([1, 2]))
    assert commands == []
    assert new.steps == {"pm": "failed", "ehr": "verified"} and new.attempts["pm"] == MAX_ATTEMPTS
    assert_writable(new, before)
    assert any_failed([new]) == [("B0001", "pm")]
    assert next_commands(RUN, [new], now + 10 * RESEND_AFTER_S, ids_from(), pm_map([1, 2])) == ([], [])


def test_timed_out_step_is_resent_with_same_id_forever_without_burning_attempts():
    state = batch(steps={"pm": "sent", "ehr": "verified"}, attempts={"pm": MAX_ATTEMPTS, "ehr": 1},
                  command_ids={"pm": "c1", "ehr": "c2"}, sent_at={"pm": NOW, "ehr": NOW}, version=4)
    now = NOW
    for _ in range(10):
        now += RESEND_AFTER_S + 1
        before = state
        (command,), (state,) = next_commands(RUN, [state], now, ids_from("x"), pm_map([1, 2]))
        assert command.command_id == "c1" and command.kind == "extract_pm"
        assert state.steps["pm"] == "sent" and state.attempts["pm"] == MAX_ATTEMPTS and state.sent_at["pm"] == now
        assert_writable(state, before)


def test_planned_step_with_exhausted_attempts_fails_without_command():
    retried = batch(steps={"pm": "planned", "ehr": "verified"}, attempts={"pm": MAX_ATTEMPTS, "ehr": 1})
    commands, (new,) = next_commands(RUN, [retried], NOW, ids_from(), pm_map([1, 2]))
    assert commands == [] and new.steps["pm"] == "failed"


# ---- next_commands: params ----------------------------------------------------------------------------------------------------

def test_command_kinds_and_params_match_agent_contract():
    batches = plan_batches("r1", [1, 2, 3, 4], size=2, with_attachments=True)
    commands, changed = next_commands(RUN, batches, NOW, ids_from(), pm_map([1, 2, 3, 4]), manifest_sha256=SHA)
    by = {(c.params["batch_id"], c.kind): c for c in commands}
    assert by["B0001", "extract_pm"].params == {"batch_id": "B0001", "patient_profile_ids": [1, 2], "include_reference": True}
    assert by["B0001", "extract_ehr"].params == {"batch_id": "B0001", "pm_patient_ids": ["000001", "000002"]}
    assert by["B0001", "extract_attachments"].params == {
        "batch_id": "B0001", "pm_patient_ids": ["000001", "000002"], "manifest_sha256": SHA}
    for c in commands:
        assert c.run_id == "r1" and c.issued_at == "2027-01-15T08:00:00Z"
        assert_agent_accepts(c)
    for new, old in zip(changed, batches):
        assert_writable(new, old)
        assert new.steps == {"pm": "sent", "ehr": "sent", "attachments": "sent"}
    assert len({c.command_id for c in commands}) == len(commands)


def test_reference_tables_only_on_lowest_batch():
    batches = plan_batches("r1", range(1, 7), size=2)
    later = [b for b in batches if b.batch_id != "B0001"]
    done = dataclasses.replace(batches[0], steps={"pm": "verified", "ehr": "verified"})
    commands, _ = next_commands(RUN, [done] + later, NOW, ids_from(), pm_map(range(1, 7)))
    assert {c.params["batch_id"] for c in commands} == {"B0002", "B0003"}
    assert all(c.params["include_reference"] is False for c in commands if c.kind == "extract_pm")

    commands, _ = next_commands(RUN, list(reversed(batches)), NOW, ids_from(), pm_map(range(1, 7)))
    flags = {c.params["batch_id"]: c.params["include_reference"] for c in commands if c.kind == "extract_pm"}
    assert flags == {"B0001": True, "B0002": False, "B0003": False}


def test_delta_run_adds_phase_to_every_extract():
    batches = plan_batches("r1", [1, 2], with_attachments=True)
    commands, _ = next_commands(DELTA, batches, NOW, ids_from(), pm_map([1, 2]), manifest_sha256=SHA)
    assert len(commands) == 3 and all(c.params["phase"] == "delta" for c in commands)
    for c in commands:
        assert_agent_accepts(c)


def test_patients_without_pm_id_left_out_and_all_missing_batch_auto_verified():
    batches = plan_batches("r1", [1, 2, 3, 4], size=2, with_attachments=True)
    pm_ids = {1: "000001", 2: None, 3: None}  # 4 not mapped at all
    commands, changed = next_commands(RUN, batches, NOW, ids_from(), pm_ids, manifest_sha256=SHA)
    by = {(c.params["batch_id"], c.kind): c for c in commands}
    assert by["B0001", "extract_ehr"].params["pm_patient_ids"] == ["000001"]
    assert by["B0001", "extract_attachments"].params["pm_patient_ids"] == ["000001"]
    assert set(by) == {("B0001", "extract_pm"), ("B0001", "extract_ehr"), ("B0001", "extract_attachments"),
                       ("B0002", "extract_pm")}
    second = {b.batch_id: b for b in changed}["B0002"]
    assert second.steps == {"pm": "sent", "ehr": "verified", "attachments": "verified"}
    assert second.attempts == {"pm": 1, "ehr": 0, "attachments": 0}
    assert set(second.command_ids) == {"pm"}
    assert_writable(second, batches[1])


def test_attachments_without_manifest_fails_loud():
    batches = plan_batches("r1", [1], with_attachments=True)
    with pytest.raises(ValueError):
        next_commands(RUN, batches, NOW, ids_from(), pm_map([1]))


def test_next_commands_is_idempotent_for_fixed_now():
    batches = plan_batches("r1", range(1, 11), size=2, with_attachments=True)
    batches[4] = dataclasses.replace(batches[4], steps={"pm": "verified", "ehr": "planned", "attachments": "planned"},
                                     sent_at={"ehr": NOW - 1})  # ehr in window back-off
    new_id = ids_from()
    commands, changed = next_commands(RUN, batches, NOW, new_id, pm_map(range(1, 11)), manifest_sha256=SHA)
    assert commands
    state = {b.batch_id: b for b in batches} | {b.batch_id: b for b in changed}
    assert next_commands(RUN, list(state.values()), NOW, new_id, pm_map(range(1, 11)), manifest_sha256=SHA) == ([], [])


def test_inputs_are_not_mutated():
    batches = plan_batches("r1", [1, 2])
    before = [dataclasses.replace(b, steps=dict(b.steps), attempts=dict(b.attempts), command_ids=dict(b.command_ids),
                                  sent_at=dict(b.sent_at)) for b in batches]
    next_commands(RUN, batches, NOW, ids_from(), pm_map([1, 2]))
    assert batches == before


# ---- next_commands: OUTSIDE_WINDOW back-off -----------------------------------------------------------------------------------

def test_window_back_off_waits_then_sends_once():
    waiting = batch(steps={"pm": "planned", "ehr": "verified"}, attempts={"pm": 0, "ehr": 1}, sent_at={"pm": NOW}, version=3)
    assert next_commands(RUN, [waiting], NOW + WINDOW_RETRY_S - 1, ids_from(), pm_map([1, 2])) == ([], [])
    commands, (new,) = next_commands(RUN, [waiting], NOW + WINDOW_RETRY_S, ids_from(), pm_map([1, 2]))
    assert [c.kind for c in commands] == ["extract_pm"]
    assert new.steps["pm"] == "sent" and new.attempts["pm"] == 1 and new.sent_at["pm"] == NOW + WINDOW_RETRY_S
    assert new.command_ids["pm"] == commands[0].command_id
    assert_writable(new, waiting)


def test_batch_in_window_back_off_holds_its_slot():
    in_flight = [batch(f"B000{i}", steps={"pm": "sent", "ehr": "sent"}, attempts={"pm": 1, "ehr": 1},
                       command_ids={"pm": f"p{i}", "ehr": f"e{i}"}, sent_at={"pm": NOW, "ehr": NOW}) for i in (2, 3)]
    backing_off = batch("B0001", sent_at={"pm": NOW - 10, "ehr": NOW - 10})
    fresh = batch("B0004")
    assert next_commands(RUN, [backing_off, *in_flight, fresh], NOW, ids_from(), pm_map([1, 2])) == ([], [])
    # back-off over: the batch re-uses its own slot (no deadlock), the fresh batch still waits
    commands, changed = next_commands(RUN, [backing_off, *in_flight, fresh], NOW - 10 + WINDOW_RETRY_S, ids_from(),
                                      pm_map([1, 2]))
    assert {c.params["batch_id"] for c in commands} == {"B0001"} and [b.batch_id for b in changed] == ["B0001"]


# ---- predicates ---------------------------------------------------------------------------------------------------------------

def test_predicates():
    done = batch(steps={"pm": "verified", "ehr": "verified"})
    mixed = batch("B0002", steps={"pm": "sent", "ehr": "failed", "attachments": "sent"})
    assert all_verified([done]) is True
    assert all_verified([done, mixed]) is False
    assert any_failed([done, mixed]) == [("B0002", "ehr")]
    assert outstanding([done, mixed]) == 2
    assert planner.BATCH_SIZE == 500 and MAX_IN_FLIGHT == 3 and RESEND_AFTER_S == 3600 and MAX_ATTEMPTS == 3
    assert WINDOW_RETRY_S == 900


def test_batch_order_is_public_and_puts_shorter_ids_first():
    assert sorted(["B10000", "B9999", "B0002"], key=planner.batch_order) == ["B0002", "B9999", "B10000"]
    assert not hasattr(planner, "_order")


def test_pm_patient_ids_are_stripped_and_screened_before_they_are_sent():
    pm_ids = {1: "A1 ", 2: "B/2", 3: "C3"}                                      # a trailing blank, a slash
    commands, _ = next_commands(RUN, [batch(ids=(1, 2, 3))], NOW, ids_from(), pm_ids)
    ehr = next(c for c in commands if c.kind == "extract_ehr")
    assert ehr.params["pm_patient_ids"] == ["A1", "C3"]
    assert_agent_accepts(ehr)


def test_a_batch_without_a_usable_pm_id_verifies_its_ehr_step_as_nothing_to_extract():
    commands, (changed,) = next_commands(RUN, [batch(ids=(1,))], NOW, ids_from(), {1: "B/2"})
    assert [c.kind for c in commands] == ["extract_pm"] and changed.steps["ehr"] == "verified"
