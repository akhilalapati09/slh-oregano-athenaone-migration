"""Unit tests for oregon_sync/controller/items.py (pure functions, no AWS). Synthetic data only.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

import dataclasses

import pytest

from oregon_sync.controller.items import (
    Batch, Load, PatientState, Run, StateError, batch_key, batch_to_item, bump, item_to_batch, item_to_load, item_to_patient,
    item_to_run, load_key, load_to_item, mark_key, patient_key, patient_to_item, run_key, run_to_item,
)


def s(value):
    return {"S": value}


RUN = Run("r1", "migration", "planning", None, "2026-01-01T00:00:00Z", 3)
BATCH = Batch(
    "r1", "b001", (11, 12), {"pm": "sent", "ehr": "planned"}, {"pm": 2}, {"pm": "c-1"}, {"pm": 1700000000.5}, 0,
)
PATIENT = PatientState(11, "pm-9", "r1", None, "pending")
LOAD = Load("L001", "building", {"a.csv": 10}, None, None, 1)


# ---- pure serialisation -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("obj,to_item,from_item", [
    (RUN, run_to_item, item_to_run),
    (dataclasses.replace(RUN, load_id="L001"), run_to_item, item_to_run),
    (BATCH, batch_to_item, item_to_batch),
    (dataclasses.replace(BATCH, patient_profile_ids=(), steps={}, attempts={}, command_ids={}, sent_at={}),
     batch_to_item, item_to_batch),
    (PATIENT, patient_to_item, item_to_patient),
    (dataclasses.replace(PATIENT, last_load_id="L002", status="loaded"), patient_to_item, item_to_patient),
    (LOAD, load_to_item, item_to_load),
    (dataclasses.replace(LOAD, approved_by="reviewer-1", approved_at="2026-01-02T00:00:00Z"), load_to_item, item_to_load),
])
def test_round_trip(obj, to_item, from_item):
    assert from_item(to_item(obj)) == obj


def test_item_keys_follow_design():
    assert run_to_item(RUN)["pk"] == s("RUN#r1") and run_to_item(RUN)["sk"] == s("META")
    assert batch_to_item(BATCH)["sk"] == s("BATCH#b001")
    assert patient_to_item(PATIENT)["pk"] == s("PATIENT#11") and patient_to_item(PATIENT)["sk"] == s("STATE")
    assert load_to_item(LOAD)["pk"] == s("LOAD#L001") and load_to_item(LOAD)["sk"] == s("META")


def test_batch_item_serialised_shape():
    assert batch_to_item(BATCH) == {
        "pk": s("RUN#r1"), "sk": s("BATCH#b001"), "run_id": s("r1"), "batch_id": s("b001"),
        "patient_profile_ids": {"L": [{"N": "11"}, {"N": "12"}]},
        "steps": {"M": {"pm": s("sent"), "ehr": s("planned")}}, "attempts": {"M": {"pm": {"N": "2"}}},
        "command_ids": {"M": {"pm": s("c-1")}}, "sent_at": {"M": {"pm": {"N": "1700000000.5"}}}, "version": {"N": "0"},
    }


def test_bump_increments_version_only():
    assert bump(RUN) == dataclasses.replace(RUN, version=4)


def test_keys_reject_free_text():
    for bad in ("", "a b", "a#b", "x/../y", "name\nline", "r1;drop"):
        with pytest.raises(StateError) as err:
            run_key(bad)
        assert err.value.code == "BAD_KEY"
    with pytest.raises(StateError):
        batch_key("r1", "b 1")
    with pytest.raises(StateError):
        load_key("L#1")
    for bad in ("11", -1, True, 1.5):
        with pytest.raises(StateError):
            patient_key(bad)
    with pytest.raises(StateError) as err:
        mark_key("other")
    assert err.value.code == "BAD_MARK"
    assert run_key("r-1_a.b") == ("RUN#r-1_a.b", "META")
    assert mark_key("ehr") == ("MARK#ehr", "STATE")
