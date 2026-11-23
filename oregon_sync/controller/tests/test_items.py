"""Unit tests for oregon_sync/controller/items.py (pure functions, no AWS). Synthetic data only.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

import dataclasses

import pytest

from oregon_sync.controller.items import (
    Batch, Load, Run, StateError, batch_key, batch_to_item, bump, item_to_batch, item_to_load, item_to_run, load_key,
    load_to_item, mark_key, run_key, run_to_item, validate_batch, validate_load, validate_run,
)


def s(value):
    return {"S": value}


RUN = Run("r1", "migration", "planning", None, "2026-01-01T00:00:00Z", 3)
BATCH = Batch(
    "r1", "b001", (11, 12), {"pm": "sent", "ehr": "planned"}, {"pm": 2}, {"pm": "c-1"}, {"pm": 1700000000.5}, 0,
)
LOAD = Load("L001", "awaiting_approval", {"a.csv": 10}, None, None, 1)


# ---- pure serialisation -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("obj,to_item,from_item", [
    (RUN, run_to_item, item_to_run),
    (dataclasses.replace(RUN, load_id="L001"), run_to_item, item_to_run),
    (BATCH, batch_to_item, item_to_batch),
    (dataclasses.replace(BATCH, patient_profile_ids=(), steps={}, attempts={}, command_ids={}, sent_at={}),
     batch_to_item, item_to_batch),
    (LOAD, load_to_item, item_to_load),
    (dataclasses.replace(LOAD, approved_by="reviewer-1", approved_at="2026-01-02T00:00:00Z"), load_to_item, item_to_load),
])
def test_round_trip(obj, to_item, from_item):
    assert from_item(to_item(obj)) == obj


FULL_RUN = dataclasses.replace(
    RUN, manifest_sha256="a" * 64, bootstrap={"c-2": "ping", "c-3": "snapshot_pm"},
    bootstrap_attempts={"ping": 2, "snapshot_pm": 1}, bootstrap_done=("list_patients", "snapshot_ehr_mark"),
    bootstrap_sent_at=1700000000.25, pending_marks={"ehr": "2026-01-01T00:00:00", "pm": "r1"}, last_result_at=1700000100.5,
)


def test_run_round_trip_with_controller_fields():
    assert item_to_run(run_to_item(FULL_RUN)) == FULL_RUN


def test_run_item_written_before_controller_fields_loads_with_defaults():
    old = {k: v for k, v in run_to_item(RUN).items() if k in {"pk", "sk", "run_id", "phase", "status", "started_at", "version"}}
    run = item_to_run(old)
    assert run == RUN
    assert (run.bootstrap, run.bootstrap_attempts, run.bootstrap_done, run.pending_marks) == ({}, {}, (), {})
    assert (run.manifest_sha256, run.bootstrap_sent_at, run.last_result_at) == (None, 0.0, 0.0)


def test_run_whole_second_times_come_back_as_float():
    run = item_to_run(run_to_item(dataclasses.replace(RUN, bootstrap_sent_at=1700000000.0, last_result_at=1700000001.0)))
    assert isinstance(run.bootstrap_sent_at, float) and isinstance(run.last_result_at, float)
    assert isinstance(run.bootstrap_done, tuple)


@pytest.mark.parametrize("change,code", [
    ({"bootstrap": {"c-1": "extract_pm"}}, "BAD_KIND"),
    ({"bootstrap": {"c 1": "ping"}}, "BAD_KEY"),
    ({"bootstrap_attempts": {"mail": 1}}, "BAD_KIND"),
    ({"bootstrap_done": ("ping", "changed_patients")}, "BAD_KIND"),
    ({"pending_marks": {"box": "x"}}, "BAD_MARK"),
    ({"pending_marks": {"migration_done": "r1"}}, "BAD_MARK"),
])
def test_validate_run_rejects_bad_controller_fields(change, code):
    with pytest.raises(StateError) as err:
        validate_run(dataclasses.replace(RUN, **change))
    assert err.value.code == code


def test_validate_run_accepts_full_run():
    validate_run(FULL_RUN)


def test_item_keys_follow_design():
    assert run_to_item(RUN)["pk"] == s("RUN#r1") and run_to_item(RUN)["sk"] == s("META")
    assert batch_to_item(BATCH)["sk"] == s("BATCH#b001")
    assert load_to_item(LOAD)["pk"] == s("LOAD#L001") and load_to_item(LOAD)["sk"] == s("META")


def test_batch_item_serialised_shape():
    assert batch_to_item(BATCH) == {
        "pk": s("RUN#r1"), "sk": s("BATCH#b001"), "run_id": s("r1"), "batch_id": s("b001"),
        "patient_profile_ids": {"L": [{"N": "11"}, {"N": "12"}]},
        "steps": {"M": {"pm": s("sent"), "ehr": s("planned")}}, "attempts": {"M": {"pm": {"N": "2"}}},
        "command_ids": {"M": {"pm": s("c-1")}}, "sent_at": {"M": {"pm": {"N": "1700000000.5"}}}, "version": {"N": "0"},
        "load_attempts": {"N": "0"}, "load_counts": {"M": {}},   # loaded_at None: not written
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
    with pytest.raises(StateError) as err:
        mark_key("other")
    assert err.value.code == "BAD_MARK"
    assert run_key("r-1_a.b") == ("RUN#r-1_a.b", "META")
    assert mark_key("ehr") == ("MARK#ehr", "STATE")
    assert mark_key("migration_done") == ("MARK#migration_done", "STATE")


# ---- M5 fields: staging load progress on the batch, the operator's ETL run on the run --------------------------------------

LOADED_BATCH = dataclasses.replace(BATCH, loaded_at=1700000200.5, load_attempts=2,
                                   load_counts={"PatientProfile": {"landed": 2, "loaded": 2, "nulled": 0}})


def test_batch_round_trip_with_load_fields():
    assert item_to_batch(batch_to_item(LOADED_BATCH)) == LOADED_BATCH


def test_batch_item_written_before_load_fields_loads_with_defaults():
    old = {k: v for k, v in batch_to_item(BATCH).items() if k not in ("loaded_at", "load_attempts", "load_counts")}
    batch = item_to_batch(old)
    assert batch == BATCH and (batch.loaded_at, batch.load_attempts, batch.load_counts) == (None, 0, {})


def test_batch_whole_second_loaded_at_comes_back_as_float():
    batch = item_to_batch(batch_to_item(dataclasses.replace(BATCH, loaded_at=1700000200.0)))
    assert isinstance(batch.loaded_at, float)


def test_run_round_trip_with_etl_run_and_default():
    run = dataclasses.replace(FULL_RUN, status="building", etl_run=7, load_id="L001")
    assert item_to_run(run_to_item(run)) == run
    assert RUN.etl_run is None and item_to_run(run_to_item(RUN)).etl_run is None


@pytest.mark.parametrize("etl_run", [0, -1, True, "7"])
def test_validate_run_rejects_a_bad_etl_run(etl_run):
    with pytest.raises(StateError) as err:
        validate_run(dataclasses.replace(RUN, etl_run=etl_run))
    assert err.value.code == "BAD_ETL_RUN"


@pytest.mark.parametrize("change", [{"load_attempts": -1}, {"load_counts": {"T": {"landed": 1}}},
                                    {"load_counts": {"T": {"landed": 1, "loaded": 1, "nulled": "0"}}}])
def test_validate_batch_rejects_bad_load_fields(change):
    with pytest.raises(StateError) as err:
        validate_batch(dataclasses.replace(BATCH, **change))
    assert err.value.code == "BAD_LOAD_FIELDS"


# ---- fix round 1: load backoff, why a run failed, the load's keys / balance / decision -------------------------------------

def test_batch_load_failed_at_round_trip_and_default():
    batch = dataclasses.replace(BATCH, load_attempts=1, load_failed_at=1700000300.0)
    assert item_to_batch(batch_to_item(batch)) == batch and BATCH.load_failed_at is None
    old = {k: v for k, v in batch_to_item(BATCH).items() if k != "load_failed_at"}
    assert item_to_batch(old).load_failed_at is None


@pytest.mark.parametrize("failed_in", ["planning", "extracting", "loading", "approval", "operator"])
def test_run_failed_in_round_trip(failed_in):
    run = dataclasses.replace(RUN, status="failed", failed_in=failed_in)
    assert item_to_run(run_to_item(run)) == run and RUN.failed_in is None


def test_validate_run_rejects_an_unknown_failed_in():
    with pytest.raises(StateError) as err:
        validate_run(dataclasses.replace(RUN, status="failed", failed_in="somewhere"))
    assert err.value.code == "BAD_FAILED_IN"


def test_load_round_trip_with_keys_duplicates_balance_and_decision():
    load = dataclasses.replace(
        LOAD, status="rejected", run_id="r1", balanced=False,
        keys={"a.csv": ("Client Record Number 1",), "b.csv": ("X", "Y")}, duplicate_keys={"a.csv": 0, "b.csv": 2},
        rejected_by="reviewer-1", rejected_at="2026-01-02T00:00:00Z", rejected_reason="WRONG_ETL_RUN")
    assert item_to_load(load_to_item(load)) == load
    old = {k: v for k, v in load_to_item(LOAD).items() if k in {"pk", "sk", "load_id", "status", "files", "version"}}
    loaded = item_to_load(old)
    assert loaded == LOAD and (loaded.keys, loaded.duplicate_keys, loaded.balanced, loaded.run_id) == ({}, {}, None, None)


def test_validate_load_rejects_an_unknown_status():
    validate_load(dataclasses.replace(LOAD, status="rejected"))
    with pytest.raises(StateError) as err:
        validate_load(dataclasses.replace(LOAD, status="sent"))
    assert err.value.code == "BAD_STATUS"


def test_delta_run_fields_round_trip_and_validate():
    run = dataclasses.replace(RUN, phase="delta", snapshot_tables=("Appointments", "PatientProfile"),
                              touched={"patients": 3, "from_pm": 2, "new": 1}, bootstrap_done=("changed_ehr",))
    assert item_to_run(run_to_item(run)) == run and (RUN.snapshot_tables, RUN.touched) == ((), {})
    with pytest.raises(StateError) as err:
        validate_run(dataclasses.replace(run, touched={"patient_ids": 1}))
    assert err.value.code == "BAD_TOUCHED"


def test_load_appointments_pending_round_trip():
    load = dataclasses.replace(LOAD, appointments_pending="duplicate_keys")
    assert item_to_load(load_to_item(load)) == load and LOAD.appointments_pending is None


# ---- final review minor 7h: statuses nothing sets are not valid ---------------------------------------------------------------

def test_dead_statuses_are_refused():
    from oregon_sync.controller import items
    assert items.STEP_STATUSES == ("planned", "sent", "verified", "failed")
    assert "building" not in items.LOAD_STATUSES and not hasattr(items, "PATIENT_STATUSES")
    with pytest.raises(StateError):
        validate_batch(dataclasses.replace(BATCH, steps={"pm": "uploaded"}))
