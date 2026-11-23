"""Unit tests for oregon_sync/controller/results.py, plus a pure end-to-end loop with the planner. Synthetic data, no AWS.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

from collections import Counter
from itertools import count

import pytest

from oregon_sync.common.protocol import Artifact, Item, Result
from oregon_sync.controller.items import Batch, Run, batch_to_item, item_to_batch, validate_batch
from oregon_sync.controller.planner import MAX_ATTEMPTS, WINDOW_RETRY_S, all_verified, next_commands, plan_batches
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
