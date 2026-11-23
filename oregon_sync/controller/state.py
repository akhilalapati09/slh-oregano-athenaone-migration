"""DynamoDB state store for the controller: runs, batches, patients, marks and loads in one single-table design (pk/sk strings).
The low-level boto3 DynamoDB client is injected (built elsewhere with timeouts and retries); this module never builds one.

    store = StateStore(boto3.client("dynamodb", config=cfg), "slh-migration-x-sync-state")
    store.put_run(run, expected_version=None)                # first write: item must not exist yet
    store.put_run(bump(run), expected_version=run.version)   # later writes: caller bumps, store checks the stored version
StaleState means another writer got there first: reload and decide, never overwrite. Errors carry ids, counts and codes only."""
from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterable
from typing import Any

from botocore.exceptions import ClientError

from oregon_sync.controller.items import (
    MARK_ATTRIBUTES, Batch, Load, PatientState, Run, StateError, batch_key, batch_to_item, item_to_batch, item_to_load,
    item_to_patient, item_to_run, load_key, load_to_item, mark_key, patient_key, patient_to_item, run_key, run_to_item,
    validate_batch, validate_patient, validate_run,
)

BATCH_WRITE_LIMIT = 25
MAX_WRITE_ROUNDS = 5
BACKOFF_BASE_SECONDS = 0.05
_COUNTER_KEY = ("COUNTER#load", "STATE")
_ACTIVE_KEY = ("ACTIVE#run", "STATE")


class StaleState(RuntimeError):
    """The stored item changed (or already exists) since the caller read it; carries the (pk, sk) key only."""

    def __init__(self, key: tuple[str, str]):
        super().__init__(f"stale state for {key[0]}/{key[1]}")
        self.key = key


def backoff_delay(attempt: int, jitter: float) -> float:
    """Exponential backoff for retry number `attempt` (0-based) plus the caller-supplied jitter."""
    return BACKOFF_BASE_SECONDS * 2 ** attempt + jitter


# ---- store --------------------------------------------------------------------------------------------------------------------

class StateStore:
    """Every write is conditional (StaleState on conflict) except patients and the load counter; every read is consistent.
    put_* require version == expected_version + 1 (callers pass bump(obj) with expected_version=obj.version) or version == 0 for a
    first write (expected_version=None); anything else is StateError(BAD_VERSION) before any call."""

    def __init__(
        self, client: Any, table_name: str, sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = lambda: random.uniform(0, BACKOFF_BASE_SECONDS),
    ):
        self._ddb = client
        self._table = table_name
        self._sleep = sleep
        self._jitter = jitter

    def _get(self, key: tuple[str, str]) -> dict[str, Any] | None:
        resp = self._ddb.get_item(
            TableName=self._table, Key={"pk": {"S": key[0]}, "sk": {"S": key[1]}}, ConsistentRead=True,
        )
        return resp.get("Item")

    def _put_conditional(
        self, item: dict[str, Any], key: tuple[str, str], version: int, expected_version: int | None,
    ) -> None:
        """Version invariant: a first write (expected None) stores version 0, a later one stores expected + 1, so two writers
        holding the same stale read can never both pass the condition."""
        required = 0 if expected_version is None else expected_version + 1
        if version != required:
            raise StateError("BAD_VERSION", f"version must be {required} for expected_version={expected_version}, got {version}")
        if expected_version is None:
            condition: dict[str, Any] = {"ConditionExpression": "attribute_not_exists(pk)"}
        else:
            condition = {
                "ConditionExpression": "#v = :expected", "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": {":expected": {"N": str(expected_version)}},
            }
        self._put_guarded(item, key, condition)

    def _put_guarded(self, item: dict[str, Any], key: tuple[str, str], condition: dict[str, Any]) -> None:
        try:
            self._ddb.put_item(TableName=self._table, Item=item, **condition)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise StaleState(key) from exc
            raise

    def get_run(self, run_id: str) -> Run | None:
        item = self._get(run_key(run_id))
        return item_to_run(item) if item else None

    def put_run(self, run: Run, expected_version: int | None) -> None:
        validate_run(run)
        self._put_conditional(run_to_item(run), run_key(run.run_id), run.version, expected_version)

    def batches(self, run_id: str) -> list[Batch]:
        params: dict[str, Any] = {
            "TableName": self._table, "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
            "ExpressionAttributeValues": {":pk": {"S": run_key(run_id)[0]}, ":prefix": {"S": "BATCH#"}}, "ConsistentRead": True,
        }
        found: list[Batch] = []
        while True:
            resp = self._ddb.query(**params)
            found.extend(item_to_batch(item) for item in resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return sorted(found, key=lambda b: b.batch_id)
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def put_batch(self, batch: Batch, expected_version: int | None) -> None:
        validate_batch(batch)
        self._put_conditional(batch_to_item(batch), batch_key(batch.run_id, batch.batch_id), batch.version, expected_version)

    def get_load(self, load_id: str) -> Load | None:
        item = self._get(load_key(load_id))
        return item_to_load(item) if item else None

    def put_load(self, load: Load, expected_version: int | None) -> None:
        self._put_conditional(load_to_item(load), load_key(load.load_id), load.version, expected_version)

    def get_patient(self, patient_profile_id: int) -> PatientState | None:
        item = self._get(patient_key(patient_profile_id))
        return item_to_patient(item) if item else None

    def set_patients(self, items: Iterable[PatientState]) -> None:
        """Unconditional upsert in chunks of 25. Unprocessed items are retried with backoff for at most MAX_WRITE_ROUNDS calls
        per chunk, then StateError(UNPROCESSED_ITEMS) reports how many remain."""
        patients = list({p.patient_profile_id: p for p in items}.values())  # DynamoDB rejects duplicate keys in one batch
        for patient in patients:
            validate_patient(patient)
        for start in range(0, len(patients), BATCH_WRITE_LIMIT):
            pending = [{"PutRequest": {"Item": patient_to_item(p)}} for p in patients[start:start + BATCH_WRITE_LIMIT]]
            for attempt in range(MAX_WRITE_ROUNDS):
                resp = self._ddb.batch_write_item(RequestItems={self._table: pending})
                pending = resp.get("UnprocessedItems", {}).get(self._table, [])
                if not pending:
                    break
                if attempt + 1 < MAX_WRITE_ROUNDS:
                    self._sleep(backoff_delay(attempt, self._jitter()))
            if pending:
                raise StateError("UNPROCESSED_ITEMS", f"{len(pending)} items unprocessed after {MAX_WRITE_ROUNDS} rounds")

    def get_mark(self, name: str) -> str | None:
        item = self._get(mark_key(name))
        return item.get(MARK_ATTRIBUTES[name], {}).get("S") if item else None

    def set_mark(self, name: str, value: str, expected: str | None) -> None:
        """Compare-and-set: succeeds only if the stored value equals `expected` (or the mark is absent when expected is None)."""
        key = mark_key(name)
        attribute = MARK_ATTRIBUTES[name]
        item = {"pk": {"S": key[0]}, "sk": {"S": key[1]}, attribute: {"S": value}}
        if expected is None:
            condition: dict[str, Any] = {"ConditionExpression": "attribute_not_exists(pk)"}
        else:
            condition = {
                "ConditionExpression": "#a = :expected", "ExpressionAttributeNames": {"#a": attribute},
                "ExpressionAttributeValues": {":expected": {"S": expected}},
            }
        self._put_guarded(item, key, condition)

    def get_active_run_id(self) -> str | None:
        item = self._get(_ACTIVE_KEY)
        return item.get("run_id", {}).get("S") if item else None

    def set_active_run_id(self, run_id: str | None, expected: str | None) -> None:
        """Compare-and-set of the run that owns the agent: succeeds only if the stored id equals `expected` (or none is stored
        when expected is None); run_id None clears the pointer."""
        item: dict[str, Any] = {"pk": {"S": _ACTIVE_KEY[0]}, "sk": {"S": _ACTIVE_KEY[1]}}
        if run_id is not None:
            run_key(run_id)  # validates the id: StateError(BAD_KEY) before any call
            item["run_id"] = {"S": run_id}
        condition: dict[str, Any] = {"ExpressionAttributeNames": {"#a": "run_id"}}
        if expected is None:
            condition["ConditionExpression"] = "attribute_not_exists(#a)"
        else:
            condition["ConditionExpression"] = "#a = :expected"
            condition["ExpressionAttributeValues"] = {":expected": {"S": expected}}
        self._put_guarded(item, _ACTIVE_KEY, condition)

    def next_load_id(self) -> str:
        """Atomic counter: L001, L002, ... (L1000 and beyond are not truncated)."""
        resp = self._ddb.update_item(
            TableName=self._table, Key={"pk": {"S": _COUNTER_KEY[0]}, "sk": {"S": _COUNTER_KEY[1]}},
            UpdateExpression="ADD #n :one", ExpressionAttributeNames={"#n": "n"},
            ExpressionAttributeValues={":one": {"N": "1"}}, ReturnValues="UPDATED_NEW",
        )
        return f"L{int(resp['Attributes']['n']['N']):03d}"
