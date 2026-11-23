"""Item model of the controller state table: dataclasses, allowed values, key builders, validation and the pure conversion
between dataclasses and DynamoDB attribute values. No AWS calls here.

    run_to_item(run)            # {"pk": {"S": "RUN#r1"}, "sk": {"S": "META"}, ...}
    item_to_run(item) == run    # round trip for Run, Batch, PatientState and Load
Errors carry ids, counts and codes only."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, TypeVar

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

PHASES = ("migration", "delta")
RUN_STATUSES = (
    "planning", "extracting", "loading", "building", "awaiting_approval", "delivered", "empty", "agent_unavailable", "failed",
)
STEPS = ("pm", "ehr", "attachments")
STEP_STATUSES = ("planned", "sent", "uploaded", "verified", "failed")
PATIENT_STATUSES = ("pending", "extracted", "loaded", "excluded")
LOAD_COUNT_FIELDS = ("landed", "loaded", "nulled")
LOAD_STATUSES = ("building", "awaiting_approval", "approved", "rejected", "empty")
FAILED_IN = ("planning", "extracting", "loading", "approval", "operator")   # where a run failed: delta planning, a step
                                                                            # failed, a stage, a rejected load, or fail-run
MARK_ATTRIBUTES = {"ehr": "watermark", "pm": "snapshot_run_id", "migration_done": "run_id", "last_load": "load_id",
                   "sync_request": "state", "schedule": "state"}
RUN_MARKS = ("ehr", "pm")  # the marks a run carries as pending_marks; migration_done is set by the controller itself
PHASE_BOOTSTRAP = {  # the bootstrap commands a run of each phase sends (changed_ehr returns the delta's watermark)
    "migration": ("ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark"),
    "delta": ("ping", "list_patients", "snapshot_pm", "changed_ehr"),
}
BOOTSTRAP_KINDS = ("ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark", "changed_ehr")
TOUCHED_COUNTS = ("patients", "from_pm", "from_ehr", "both", "new", "unknown_ehr_ids", "invalid_ehr_ids", "excluded_ehr_ids")

_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_SER = TypeSerializer()
_DESER = TypeDeserializer()
_T = TypeVar("_T", "Run", "Batch", "Load")


class StateError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class Run:
    """bootstrap: command id -> kind of each bootstrap command still outstanding; bootstrap_attempts: new-id sends per kind;
    bootstrap_sent_at / last_result_at: epoch seconds; pending_marks: mark name -> value committed when the run's load is done;
    etl_run: the operator's ETL run (etl/run_etl.py) whose export the load is built from, set by `etl-done`;
    failed_in: where a failed run failed (FAILED_IN; None for a bootstrap failure); build_refused: the code
    of the last refused load build (cleared by etl-done and by a built load)."""
    run_id: str
    phase: str
    status: str
    load_id: str | None
    started_at: str
    version: int
    manifest_sha256: str | None = None
    bootstrap: dict[str, str] = field(default_factory=dict)
    bootstrap_attempts: dict[str, int] = field(default_factory=dict)
    bootstrap_done: tuple[str, ...] = ()
    bootstrap_sent_at: float = 0.0
    pending_marks: dict[str, str] = field(default_factory=dict)
    last_result_at: float = 0.0
    etl_run: int | None = None
    failed_in: str | None = None
    build_refused: str | None = None
    snapshot_tables: tuple[str, ...] = ()                   # delta: the tables of this run's PM snapshot
    touched: dict[str, int] = field(default_factory=dict)   # delta: TOUCHED_COUNTS (counts only)
    full_snapshot: bool = False                             # delta: every listed patient touched (re-baseline)
    request: str | None = None                              # the sync-now request this run served (cleared once only)
    invalid_pm_ids: int = 0                                 # listed PM PatientIds the agent cannot take (not extracted)


@dataclass(frozen=True)
class Batch:
    """steps/attempts/command_ids/sent_at are keyed by step name (pm | ehr | attachments); sent_at is epoch seconds.
    Staging load (stage `loading`): loaded_at epoch seconds once loaded, load_attempts consecutive failed loads and
    load_failed_at the time of the last one (backoff), load_counts table -> {landed, loaded, nulled} of the batch's load
    (counts only; the run's totals are their sum)."""
    run_id: str
    batch_id: str
    patient_profile_ids: tuple[int, ...]
    steps: dict[str, str]
    attempts: dict[str, int]
    command_ids: dict[str, str]
    sent_at: dict[str, float]
    version: int
    loaded_at: float | None = None
    load_attempts: int = 0
    load_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    load_failed_at: float | None = None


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
    run_id: str | None = None                                        # the run the load was built from
    keys: dict[str, tuple[str, ...]] = field(default_factory=dict)  # file -> key columns of its hash manifest
    duplicate_keys: dict[str, int] = field(default_factory=dict)    # file -> rows sharing a key with another row
    balanced: bool | None = None                                     # reconciliation.json "balanced"
    rejected_by: str | None = None
    rejected_at: str | None = None
    rejected_reason: str | None = None
    appointments_pending: str | None = None   # a delta that carried its appointment baseline: why ("composite" key or
                                              # "duplicate_keys" under the id key) - its appointment changes still wait


def bump(obj: _T) -> _T:
    """The object with version + 1: the new value to write after reading `obj` at its current version."""
    return replace(obj, version=obj.version + 1)


def resumed(run: Run, now: float) -> Run:
    """An agent_unavailable run back at what it was doing (planning until every bootstrap kind is done, else extracting) with
    a fresh silence clock; its outstanding command ids are kept, so same-id re-sends and the agent's journal stay idempotent."""
    status = "extracting" if set(PHASE_BOOTSTRAP[run.phase]) <= set(run.bootstrap_done) else "planning"
    return replace(run, status=status, last_result_at=now)


def utc_iso(epoch: float) -> str:
    """The stored time format (started_at, approved_at, command issued_at): UTC to the second, 'Z' suffix."""
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def validate_run(run: Run) -> None:
    _check_in(run.phase, PHASES, "phase")
    _check_in(run.status, RUN_STATUSES, "run status")
    for command_id in run.bootstrap:
        _check_id(command_id)
    if not {*run.bootstrap.values(), *run.bootstrap_attempts, *run.bootstrap_done} <= set(BOOTSTRAP_KINDS):
        raise StateError("BAD_KIND", f"bootstrap kinds must be in {list(BOOTSTRAP_KINDS)}")
    if not set(run.pending_marks) <= set(RUN_MARKS):
        raise StateError("BAD_MARK", f"pending marks must be in {list(RUN_MARKS)}")
    if run.etl_run is not None and (type(run.etl_run) is not int or run.etl_run <= 0):
        raise StateError("BAD_ETL_RUN", "etl_run must be a positive int")
    if run.failed_in is not None and run.failed_in not in FAILED_IN:
        raise StateError("BAD_FAILED_IN", f"failed_in must be one of {list(FAILED_IN)}")
    if not set(run.touched) <= set(TOUCHED_COUNTS) or not all(map(_is_count, run.touched.values())):
        raise StateError("BAD_TOUCHED", f"touched counts must be in {list(TOUCHED_COUNTS)}")


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def validate_batch(batch: Batch) -> None:
    for name, mapping in (("steps", batch.steps), ("attempts", batch.attempts), ("command_ids", batch.command_ids),
                          ("sent_at", batch.sent_at)):
        unknown = set(mapping) - set(STEPS)
        if unknown:
            raise StateError("BAD_STEP", f"{name} has unknown steps; allowed {list(STEPS)}")
    for status in batch.steps.values():
        _check_in(status, STEP_STATUSES, "step status")
    if not _is_count(batch.load_attempts) or any(
            set(c) != set(LOAD_COUNT_FIELDS) or not all(map(_is_count, c.values())) for c in batch.load_counts.values()):
        raise StateError("BAD_LOAD_FIELDS", f"load_attempts >= 0, load_counts table -> {list(LOAD_COUNT_FIELDS)} counts")


def validate_load(load: Load) -> None:
    _check_in(load.status, LOAD_STATUSES, "load status")


def validate_patient(patient: PatientState) -> None:
    _check_in(patient.status, PATIENT_STATUSES, "patient status")


# ---- (de)serialisation --------------------------------------------------------------------------------------------------------

def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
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
        "started_at": run.started_at, "version": run.version, "manifest_sha256": run.manifest_sha256,
        "bootstrap": run.bootstrap, "bootstrap_attempts": run.bootstrap_attempts, "bootstrap_done": list(run.bootstrap_done),
        "bootstrap_sent_at": run.bootstrap_sent_at, "pending_marks": run.pending_marks, "last_result_at": run.last_result_at,
        "etl_run": run.etl_run, "failed_in": run.failed_in, "build_refused": run.build_refused,
        "snapshot_tables": list(run.snapshot_tables), "touched": run.touched, "full_snapshot": run.full_snapshot,
        "request": run.request, "invalid_pm_ids": run.invalid_pm_ids,
    })


def item_to_run(item: dict[str, Any]) -> Run:
    """Items written before the controller fields existed load with their defaults."""
    a = _from_item(item)
    return Run(
        a["run_id"], a["phase"], a["status"], a.get("load_id"), a["started_at"], a["version"], a.get("manifest_sha256"),
        a.get("bootstrap", {}), a.get("bootstrap_attempts", {}), tuple(a.get("bootstrap_done", ())),
        float(a.get("bootstrap_sent_at", 0.0)), a.get("pending_marks", {}), float(a.get("last_result_at", 0.0)),
        a.get("etl_run"), a.get("failed_in"), a.get("build_refused"), tuple(a.get("snapshot_tables", ())),
        a.get("touched", {}), a.get("full_snapshot", False), a.get("request"), int(a.get("invalid_pm_ids", 0)),
    )


def batch_to_item(batch: Batch) -> dict[str, Any]:
    return _to_item(batch_key(batch.run_id, batch.batch_id), {
        "run_id": batch.run_id, "batch_id": batch.batch_id, "patient_profile_ids": list(batch.patient_profile_ids),
        "steps": batch.steps, "attempts": batch.attempts, "command_ids": batch.command_ids, "sent_at": batch.sent_at,
        "version": batch.version, "loaded_at": batch.loaded_at, "load_attempts": batch.load_attempts,
        "load_counts": batch.load_counts, "load_failed_at": batch.load_failed_at,
    })


def item_to_batch(item: dict[str, Any]) -> Batch:
    """Items written before the staging-load fields existed load with their defaults."""
    a = _from_item(item)
    loaded_at, failed_at = a.get("loaded_at"), a.get("load_failed_at")
    return Batch(
        a["run_id"], a["batch_id"], tuple(a["patient_profile_ids"]), a["steps"], a["attempts"], a["command_ids"],
        {step: float(at) for step, at in a["sent_at"].items()}, a["version"], None if loaded_at is None else float(loaded_at),
        a.get("load_attempts", 0), a.get("load_counts", {}), None if failed_at is None else float(failed_at),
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
        "approved_at": load.approved_at, "version": load.version, "run_id": load.run_id,
        "keys": {name: list(columns) for name, columns in load.keys.items()}, "duplicate_keys": load.duplicate_keys,
        "balanced": load.balanced, "rejected_by": load.rejected_by, "rejected_at": load.rejected_at,
        "rejected_reason": load.rejected_reason, "appointments_pending": load.appointments_pending,
    })


def item_to_load(item: dict[str, Any]) -> Load:
    """Items written before the fix-round fields existed load with their defaults."""
    a = _from_item(item)
    return Load(a["load_id"], a["status"], a["files"], a.get("approved_by"), a.get("approved_at"), a["version"],
                a.get("run_id"), {name: tuple(cols) for name, cols in a.get("keys", {}).items()}, a.get("duplicate_keys", {}),
                a.get("balanced"), a.get("rejected_by"), a.get("rejected_at"), a.get("rejected_reason"),
                a.get("appointments_pending"))
