"""Unit tests for oregon_sync/controller/state.py. Synthetic data only; DynamoDB calls are stubbed, nothing touches the network.
   py -m pytest oregon_sync/controller -q"""
from __future__ import annotations

import dataclasses

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from oregon_sync.controller.state import (
    Batch, Load, PatientState, Run, StaleState, StateError, StateStore, batch_key, batch_to_item, bump, item_to_batch,
    item_to_load, item_to_patient, item_to_run, load_key, load_to_item, mark_key, patient_key, patient_to_item, run_key,
    run_to_item,
)

TABLE = "t-state"


@pytest.fixture
def ddb():
    return boto3.client("dynamodb", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")


@pytest.fixture
def stub(ddb):
    with Stubber(ddb) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def make_store(ddb, sleeps=None):
    sleeps = sleeps if sleeps is not None else []
    return StateStore(ddb, TABLE, sleep=sleeps.append, jitter=lambda: 0.01)


def s(value):
    return {"S": value}


def n(value):
    return {"N": str(value)}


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


# ---- conditional writes -------------------------------------------------------------------------------------------------------

def test_conditional_put_rejects_stale_version(ddb, stub):
    run = bump(RUN)
    stub.add_client_error(
        "put_item", "ConditionalCheckFailedException",
        expected_params={
            "TableName": TABLE, "Item": run_to_item(run), "ConditionExpression": "#v = :expected",
            "ExpressionAttributeNames": {"#v": "version"}, "ExpressionAttributeValues": {":expected": n(3)},
        },
    )
    with pytest.raises(StaleState) as err:
        make_store(ddb).put_run(run, expected_version=3)
    assert err.value.key == ("RUN#r1", "META")
    assert "planning" not in str(err.value)


def test_put_run_succeeds_with_matching_version(ddb, stub):
    run = bump(RUN)
    stub.add_response("put_item", {}, {
        "TableName": TABLE, "Item": run_to_item(run), "ConditionExpression": "#v = :expected",
        "ExpressionAttributeNames": {"#v": "version"}, "ExpressionAttributeValues": {":expected": n(3)},
    })
    make_store(ddb).put_run(run, expected_version=3)


def test_first_put_requires_item_absent(ddb, stub):
    run = dataclasses.replace(RUN, version=0)
    stub.add_response("put_item", {}, {
        "TableName": TABLE, "Item": run_to_item(run), "ConditionExpression": "attribute_not_exists(pk)",
    })
    make_store(ddb).put_run(run, expected_version=None)


def test_put_batch_and_load_are_conditional(ddb, stub):
    stub.add_response("put_item", {}, {
        "TableName": TABLE, "Item": batch_to_item(BATCH), "ConditionExpression": "attribute_not_exists(pk)",
    })
    stub.add_client_error("put_item", "ConditionalCheckFailedException")
    store = make_store(ddb)
    store.put_batch(BATCH, None)
    with pytest.raises(StaleState) as err:
        store.put_load(LOAD, 0)
    assert err.value.key == ("LOAD#L001", "META")


def test_other_client_errors_propagate(ddb, stub):
    stub.add_client_error("put_item", "ProvisionedThroughputExceededException")
    with pytest.raises(ClientError):
        make_store(ddb).put_run(RUN, None)


def test_bad_status_rejected_before_any_call(ddb, stub):
    store = make_store(ddb)
    cases = [
        lambda: store.put_run(dataclasses.replace(RUN, phase="weekly"), None),
        lambda: store.put_run(dataclasses.replace(RUN, status="done"), None),
        lambda: store.put_batch(dataclasses.replace(BATCH, steps={"pm": "finished"}), None),
        lambda: store.put_batch(dataclasses.replace(BATCH, steps={"mail": "sent"}), None),
        lambda: store.put_batch(dataclasses.replace(BATCH, attempts={"mail": 1}), None),
        lambda: store.set_patients([dataclasses.replace(PATIENT, status="gone")]),
    ]
    for case in cases:
        with pytest.raises(StateError) as err:
            case()
        assert err.value.code in {"BAD_STATUS", "BAD_STEP"}


# ---- reads --------------------------------------------------------------------------------------------------------------------

def test_get_run_found_and_missing(ddb, stub):
    key = {"pk": s("RUN#r1"), "sk": s("META")}
    stub.add_response("get_item", {"Item": run_to_item(RUN)}, {"TableName": TABLE, "Key": key, "ConsistentRead": True})
    stub.add_response("get_item", {}, {"TableName": TABLE, "Key": key, "ConsistentRead": True})
    store = make_store(ddb)
    assert store.get_run("r1") == RUN
    assert store.get_run("r1") is None


def test_get_load_and_patient(ddb, stub):
    stub.add_response("get_item", {"Item": load_to_item(LOAD)}, {
        "TableName": TABLE, "Key": {"pk": s("LOAD#L001"), "sk": s("META")}, "ConsistentRead": True})
    stub.add_response("get_item", {}, {
        "TableName": TABLE, "Key": {"pk": s("PATIENT#11"), "sk": s("STATE")}, "ConsistentRead": True})
    store = make_store(ddb)
    assert store.get_load("L001") == LOAD
    assert store.get_patient(11) is None


def test_batches_follow_pagination_and_sort(ddb, stub):
    b1, b2, b3 = (dataclasses.replace(BATCH, batch_id=f"b00{i}") for i in (1, 2, 3))
    last = {"pk": s("RUN#r1"), "sk": s("BATCH#b003")}
    base = {
        "TableName": TABLE, "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
        "ExpressionAttributeValues": {":pk": s("RUN#r1"), ":prefix": s("BATCH#")}, "ConsistentRead": True,
    }
    stub.add_response("query", {"Items": [batch_to_item(b3), batch_to_item(b1)], "LastEvaluatedKey": last}, base)
    stub.add_response("query", {"Items": [batch_to_item(b2)]}, {**base, "ExclusiveStartKey": last})
    assert make_store(ddb).batches("r1") == [b1, b2, b3]


def test_get_mark(ddb, stub):
    key = {"pk": s("MARK#ehr"), "sk": s("STATE")}
    stub.add_response("get_item", {"Item": {**key, "watermark": s("2026-01-01")}},
                      {"TableName": TABLE, "Key": key, "ConsistentRead": True})
    stub.add_response("get_item", {}, {"TableName": TABLE, "Key": {"pk": s("MARK#pm"), "sk": s("STATE")}, "ConsistentRead": True})
    store = make_store(ddb)
    assert store.get_mark("ehr") == "2026-01-01"
    assert store.get_mark("pm") is None
    with pytest.raises(StateError):
        store.get_mark("x")


# ---- marks --------------------------------------------------------------------------------------------------------------------

def test_set_mark_first_write_and_compare_and_set(ddb, stub):
    item = {"pk": s("MARK#pm"), "sk": s("STATE"), "snapshot_run_id": s("r2")}
    stub.add_response("put_item", {}, {"TableName": TABLE, "Item": item, "ConditionExpression": "attribute_not_exists(pk)"})
    stub.add_response("put_item", {}, {
        "TableName": TABLE, "Item": item, "ConditionExpression": "#a = :expected",
        "ExpressionAttributeNames": {"#a": "snapshot_run_id"}, "ExpressionAttributeValues": {":expected": s("r1")}})
    store = make_store(ddb)
    store.set_mark("pm", "r2", None)
    store.set_mark("pm", "r2", "r1")


def test_set_mark_conflict_raises_stale(ddb, stub):
    stub.add_client_error("put_item", "ConditionalCheckFailedException")
    with pytest.raises(StaleState) as err:
        make_store(ddb).set_mark("ehr", "w2", "w1")
    assert err.value.key == ("MARK#ehr", "STATE")


def test_set_mark_rejects_unknown_name(ddb, stub):
    with pytest.raises(StateError) as err:
        make_store(ddb).set_mark("box", "v", None)
    assert err.value.code == "BAD_MARK"


# ---- batch write --------------------------------------------------------------------------------------------------------------

def patients(count):
    return [dataclasses.replace(PATIENT, patient_profile_id=i) for i in range(count)]


def requests(items):
    return [{"PutRequest": {"Item": patient_to_item(p)}} for p in items]


def test_batch_write_chunks_of_25(ddb, stub):
    items = patients(30)
    stub.add_response("batch_write_item", {"UnprocessedItems": {}}, {"RequestItems": {TABLE: requests(items[:25])}})
    stub.add_response("batch_write_item", {"UnprocessedItems": {}}, {"RequestItems": {TABLE: requests(items[25:])}})
    make_store(ddb).set_patients(items)


def test_batch_write_retries_unprocessed_items(ddb, stub):
    items = patients(3)
    sleeps: list[float] = []
    stub.add_response("batch_write_item", {"UnprocessedItems": {TABLE: requests(items[1:])}},
                      {"RequestItems": {TABLE: requests(items)}})
    stub.add_response("batch_write_item", {"UnprocessedItems": {TABLE: requests(items[2:])}},
                      {"RequestItems": {TABLE: requests(items[1:])}})
    stub.add_response("batch_write_item", {"UnprocessedItems": {}}, {"RequestItems": {TABLE: requests(items[2:])}})
    make_store(ddb, sleeps).set_patients(items)
    assert sleeps == [0.05 + 0.01, 0.1 + 0.01]


def test_unprocessed_after_max_rounds_raises(ddb, stub):
    items = patients(2)
    for _ in range(5):
        stub.add_response("batch_write_item", {"UnprocessedItems": {TABLE: requests(items[1:])}})
    sleeps: list[float] = []
    with pytest.raises(StateError) as err:
        make_store(ddb, sleeps).set_patients(items)
    assert err.value.code == "UNPROCESSED_ITEMS"
    assert "1" in str(err.value) and "pm-9" not in str(err.value)
    assert len(sleeps) == 4


def test_set_patients_empty_makes_no_call(ddb, stub):
    make_store(ddb).set_patients([])


# ---- counter ------------------------------------------------------------------------------------------------------------------

def test_next_load_id_monotonic(ddb, stub):
    params = {
        "TableName": TABLE, "Key": {"pk": s("COUNTER#load"), "sk": s("STATE")}, "UpdateExpression": "ADD #n :one",
        "ExpressionAttributeNames": {"#n": "n"}, "ExpressionAttributeValues": {":one": n(1)}, "ReturnValues": "UPDATED_NEW",
    }
    for value in (1, 2, 999, 1000):
        stub.add_response("update_item", {"Attributes": {"n": n(value)}}, params)
    store = make_store(ddb)
    assert [store.next_load_id() for _ in range(4)] == ["L001", "L002", "L999", "L1000"]
