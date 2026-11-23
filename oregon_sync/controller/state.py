"""DynamoDB state store for the controller: runs, batches, patients, marks and loads in one single-table design (pk/sk strings).
The low-level boto3 DynamoDB client is injected (built elsewhere with timeouts and retries); this module never builds one.

    store = StateStore(boto3.client("dynamodb", config=cfg), "slh-migration-x-sync-state")
    store.put_run(run, expected_version=None)                # first write: item must not exist yet
    store.put_run(bump(run), expected_version=run.version)   # later writes: caller bumps, store checks the stored version
StaleState means another writer got there first: reload and decide, never overwrite. Errors carry ids, counts and codes only."""
from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, TypeVar

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

PHASES = ("migration", "delta")
RUN_STATUSES = (
    "planning", "extracting", "loading", "building", "awaiting_approval", "delivered", "empty", "agent_unavailable", "failed",
)
STEPS = ("pm", "ehr", "attachments")
STEP_STATUSES = ("planned", "sent", "uploaded", "verified", "failed")
PATIENT_STATUSES = ("pending", "extracted", "loaded", "excluded")
MARK_ATTRIBUTES = {"ehr": "watermark", "pm": "snapshot_run_id"}

BATCH_WRITE_LIMIT = 25
MAX_WRITE_ROUNDS = 5
BACKOFF_BASE_SECONDS = 0.05
_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_COUNTER_KEY = ("COUNTER#load", "STATE")
_SER = TypeSerializer()
_DESER = TypeDeserializer()
_T = TypeVar("_T", "Run", "Batch", "Load")


class StateError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class StaleState(RuntimeError):
    """The stored item changed (or already exists) since the caller read it; carries the (pk, sk) key only."""

    def __init__(self, key: tuple[str, str]):
        super().__init__(f"stale state for {key[0]}/{key[1]}")
        self.key = key


@dataclass(frozen=True)
class Run:
    run_id: str
    phase: str
    status: str
    load_id: str | None
    started_at: str
    version: int


@dataclass(frozen=True)
class Batch:
    """steps/attempts/command_ids/sent_at are keyed by step name (pm | ehr | attachments); sent_at is epoch seconds."""
    run_id: str
    batch_id: str
    patient_profile_ids: tuple[int, ...]
    steps: dict[str, str]
    attempts: dict[str, int]
    command_ids: dict[str, str]
    sent_at: dict[str, float]
    version: int


@dataclass(frozen=True)
class PatientState:
    patient_profile_id: int
    pm_patient_id: str
    last_run_id: str
    last_load_id: str | None
    status: str


@dataclass(frozen=True)
class Load:
    load_id: str
    status: str
    files: dict[str, int]
    approved_by: str | None
    approved_at: str | None
    version: int


def bump(obj: _T) -> _T:
    """The object with version + 1: the new value to write after reading `obj` at its current version."""
    return replace(obj, version=obj.version + 1)


# ---- keys ---------------------------------------------------------------------------------------------------------------------

def _check_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise StateError("BAD_KEY", "key component must match [A-Za-z0-9_.-]+")
    return value


def run_key(run_id: str) -> tuple[str, str]:
    return f"RUN#{_check_id(run_id)}", "META"


def batch_key(run_id: str, batch_id: str) -> tuple[str, str]:
    return f"RUN#{_check_id(run_id)}", f"BATCH#{_check_id(batch_id)}"


def patient_key(patient_profile_id: int) -> tuple[str, str]:
    if not isinstance(patient_profile_id, int) or isinstance(patient_profile_id, bool) or patient_profile_id < 0:
        raise StateError("BAD_KEY", "patient profile id must be a non-negative int")
    return f"PATIENT#{patient_profile_id}", "STATE"


def mark_key(name: str) -> tuple[str, str]:
    if name not in MARK_ATTRIBUTES:
        raise StateError("BAD_MARK", f"mark must be one of {sorted(MARK_ATTRIBUTES)}")
    return f"MARK#{name}", "STATE"


def load_key(load_id: str) -> tuple[str, str]:
    return f"LOAD#{_check_id(load_id)}", "META"


# ---- validation ---------------------------------------------------------------------------------------------------------------

def _check_in(value: str, allowed: tuple[str, ...], what: str) -> None:
    if value not in allowed:
        raise StateError("BAD_STATUS", f"{what} must be one of {list(allowed)}")


def _validate_run(run: Run) -> None:
    _check_in(run.phase, PHASES, "phase")
    _check_in(run.status, RUN_STATUSES, "run status")


def _validate_batch(batch: Batch) -> None:
    for name, mapping in (("steps", batch.steps), ("attempts", batch.attempts), ("command_ids", batch.command_ids),
                          ("sent_at", batch.sent_at)):
        unknown = set(mapping) - set(STEPS)
        if unknown:
            raise StateError("BAD_STEP", f"{name} has unknown steps; allowed {list(STEPS)}")
    for status in batch.steps.values():
        _check_in(status, STEP_STATUSES, "step status")


def _validate_patient(patient: PatientState) -> None:
    _check_in(patient.status, PATIENT_STATUSES, "patient status")


# ---- (de)serialisation --------------------------------------------------------------------------------------------------------

def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    return value


def _dump(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, dict):
        return {k: _dump(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_dump(v) for v in value]
    return value


def _to_item(key: tuple[str, str], fields: dict[str, Any]) -> dict[str, Any]:
    attrs = {"pk": key[0], "sk": key[1], **{k: v for k, v in fields.items() if v is not None}}
    return {k: _SER.serialize(_dump(v)) for k, v in attrs.items()}


def _from_item(item: dict[str, Any]) -> dict[str, Any]:
    attrs = {k: _plain(_DESER.deserialize(v)) for k, v in item.items()}
    attrs.pop("pk")
    attrs.pop("sk")
    return attrs


def run_to_item(run: Run) -> dict[str, Any]:
    return _to_item(run_key(run.run_id), {
        "run_id": run.run_id, "phase": run.phase, "status": run.status, "load_id": run.load_id,
        "started_at": run.started_at, "version": run.version,
    })


def item_to_run(item: dict[str, Any]) -> Run:
    a = _from_item(item)
    return Run(a["run_id"], a["phase"], a["status"], a.get("load_id"), a["started_at"], a["version"])


def batch_to_item(batch: Batch) -> dict[str, Any]:
    return _to_item(batch_key(batch.run_id, batch.batch_id), {
        "run_id": batch.run_id, "batch_id": batch.batch_id, "patient_profile_ids": list(batch.patient_profile_ids),
        "steps": batch.steps, "attempts": batch.attempts, "command_ids": batch.command_ids, "sent_at": batch.sent_at,
        "version": batch.version,
    })


def item_to_batch(item: dict[str, Any]) -> Batch:
    a = _from_item(item)
    return Batch(
        a["run_id"], a["batch_id"], tuple(a["patient_profile_ids"]), a["steps"], a["attempts"], a["command_ids"],
        {step: float(at) for step, at in a["sent_at"].items()}, a["version"],
    )


def patient_to_item(patient: PatientState) -> dict[str, Any]:
    return _to_item(patient_key(patient.patient_profile_id), {
        "patient_profile_id": patient.patient_profile_id, "pm_patient_id": patient.pm_patient_id,
        "last_run_id": patient.last_run_id, "last_load_id": patient.last_load_id, "status": patient.status,
    })


def item_to_patient(item: dict[str, Any]) -> PatientState:
    a = _from_item(item)
    return PatientState(a["patient_profile_id"], a["pm_patient_id"], a["last_run_id"], a.get("last_load_id"), a["status"])


def load_to_item(load: Load) -> dict[str, Any]:
    return _to_item(load_key(load.load_id), {
        "load_id": load.load_id, "status": load.status, "files": load.files, "approved_by": load.approved_by,
        "approved_at": load.approved_at, "version": load.version,
    })


def item_to_load(item: dict[str, Any]) -> Load:
    a = _from_item(item)
    return Load(a["load_id"], a["status"], a["files"], a.get("approved_by"), a.get("approved_at"), a["version"])


def backoff_delay(attempt: int, jitter: float) -> float:
    """Exponential backoff for retry number `attempt` (0-based) plus the caller-supplied jitter."""
    return BACKOFF_BASE_SECONDS * 2 ** attempt + jitter


# ---- store --------------------------------------------------------------------------------------------------------------------

class StateStore:
    """Every write is conditional (StaleState on conflict) except patients and the load counter; every read is consistent.
    put_* store `version` as given: callers pass bump(obj) with expected_version=obj.version, or None for a first write."""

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

    def _put_conditional(self, item: dict[str, Any], key: tuple[str, str], expected_version: int | None) -> None:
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
        _validate_run(run)
        self._put_conditional(run_to_item(run), run_key(run.run_id), expected_version)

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
        _validate_batch(batch)
        self._put_conditional(batch_to_item(batch), batch_key(batch.run_id, batch.batch_id), expected_version)

    def get_load(self, load_id: str) -> Load | None:
        item = self._get(load_key(load_id))
        return item_to_load(item) if item else None

    def put_load(self, load: Load, expected_version: int | None) -> None:
        self._put_conditional(load_to_item(load), load_key(load.load_id), expected_version)

    def get_patient(self, patient_profile_id: int) -> PatientState | None:
        item = self._get(patient_key(patient_profile_id))
        return item_to_patient(item) if item else None

    def set_patients(self, items: Iterable[PatientState]) -> None:
        """Unconditional upsert in chunks of 25. Unprocessed items are retried with backoff for at most MAX_WRITE_ROUNDS calls
        per chunk, then StateError(UNPROCESSED_ITEMS) reports how many remain."""
        patients = list(items)
        for patient in patients:
            _validate_patient(patient)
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
        return item[MARK_ATTRIBUTES[name]]["S"] if item else None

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

    def next_load_id(self) -> str:
        """Atomic counter: L001, L002, ... (L1000 and beyond are not truncated)."""
        resp = self._ddb.update_item(
            TableName=self._table, Key={"pk": {"S": _COUNTER_KEY[0]}, "sk": {"S": _COUNTER_KEY[1]}},
            UpdateExpression="ADD #n :one", ExpressionAttributeNames={"#n": "n"},
            ExpressionAttributeValues={":one": {"N": "1"}}, ReturnValues="UPDATED_NEW",
        )
        return f"L{int(resp['Attributes']['n']['N']):03d}"
