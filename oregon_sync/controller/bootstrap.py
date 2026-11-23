"""Bootstrap of a run: the agent's patient list (parse_patients) and what each bootstrap result (ping, list_patients,
snapshot_pm, snapshot_ehr_mark) changes. No queue access here: the loop (service.py) persists the Outcome, THEN sends its
commands, THEN deletes the result message.

    boot = Bootstrap(state, objects, "acme", "bucket", time.time, new_id)
    outcome = boot.apply(run, batches, result)     # result.command_id is one of run.bootstrap
    rows = parse_patients(gz_bytes)                # PatientListError(code) on a malformed file
A result that is not ok, an unverified artifact, a malformed patient list or watermark is re-sent with a NEW command id
until planner.MAX_ATTEMPTS sends of that kind, then the run fails. Errors and logs carry ids, counts and codes only."""
from __future__ import annotations

import csv
import gzip
import io
import logging
import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from oregon_sync.common import keys
from oregon_sync.common.protocol import PROTOCOL_VERSION, Command, Result
from oregon_sync.controller import planner
from oregon_sync.controller.items import BOOTSTRAP_KINDS, Batch, PatientState, Run, utc_iso
from oregon_sync.controller.verify import verify_artifact

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)

RUN_BATCH = "run"  # batch component of run-level control files (the agent's handlers.RUN_BATCH)
PATIENT_HEADER = ["patient_profile_id", "patient_id", "included"]
_WATERMARK = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")  # the agent's EhrSource.server_time() format
_PROFILE_ID = re.compile(r"[0-9]{1,18}")


class PatientListError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class _Failed(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PatientRow:
    patient_profile_id: int
    patient_id: str  # PM PatientId; blank when the patient has none
    included: bool


@dataclass(frozen=True)
class Outcome:
    """What one result changes: the run to store, batches to store (version 0 = new) and commands to send after both."""
    run: Run
    batches: list[Batch]
    commands: list[Command]


def parse_patients(data: bytes) -> list[PatientRow]:
    """The agent's patients.csv.gz: strict header, one row per patient. Errors carry a code and a line number only."""
    try:
        text = gzip.decompress(data).decode("utf-8")
    except (OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
        raise PatientListError("BAD_GZIP") from exc
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        if next(reader, None) != PATIENT_HEADER:
            raise PatientListError("BAD_HEADER")
        rows: dict[int, PatientRow] = {}
        for row in reader:
            if len(row) != 3 or not _PROFILE_ID.fullmatch(row[0]) or row[2] not in ("0", "1"):
                raise PatientListError("BAD_ROW", f"line {reader.line_num}")
            if int(row[0]) in rows:
                raise PatientListError("DUPLICATE_ID", f"line {reader.line_num}")
            rows[int(row[0])] = PatientRow(int(row[0]), row[1], row[2] == "1")
    except csv.Error as exc:
        raise PatientListError("BAD_ROW", f"line {reader.line_num}") from exc
    return list(rows.values())


def is_watermark(value: object) -> bool:
    if not isinstance(value, str) or not _WATERMARK.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


def bootstrap_command(run_id: str, command_id: str, kind: str, now: float) -> Command:
    return Command(command_id, run_id, kind, {}, utc_iso(now), PROTOCOL_VERSION)


class Bootstrap:
    def __init__(self, state: StateStorePort, objects: ObjectStore, client: str, bucket: str, now: Callable[[], float],
                 new_id: Callable[[], str]):
        self._state, self._objects = state, objects
        self._client, self._bucket = client, bucket
        self._now, self._new_id = now, new_id
        self._pm_ids: tuple[str, dict[int, str | None]] | None = None  # (run_id, profile id -> PM PatientId), rebuilt on restart
        self._on_ok: dict[str, Callable[[Run, list[Batch], Result], tuple[Run, list[Batch]]]] = {
            "ping": lambda run, batches, result: (run, []), "list_patients": self._list_patients,
            "snapshot_pm": self._snapshot_pm, "snapshot_ehr_mark": self._snapshot_ehr_mark,
        }  # Strategy registry: what a verified bootstrap result adds to the run

    def apply(self, run: Run, batches: list[Batch], result: Result) -> Outcome:
        """The outcome of the bootstrap result `result` (its command id is outstanding in run.bootstrap)."""
        kind = run.bootstrap[result.command_id]
        run = replace(run, bootstrap={cid: k for cid, k in run.bootstrap.items() if cid != result.command_id})
        try:
            if result.kind != kind or result.status != "ok":
                raise _Failed(result.error_code or f"STATUS_{result.status.upper()}")
            self._verify(result)
            run, new_batches = self._on_ok[kind](run, batches, result)
        except (_Failed, PatientListError) as exc:
            return self._retry(run, kind, exc.code)
        done = run.bootstrap_done + (() if kind in run.bootstrap_done else (kind,))
        run = replace(run, bootstrap_done=done)
        if set(BOOTSTRAP_KINDS) <= set(done):
            run = replace(run, status="extracting")
            log.info("bootstrap_done run=%s batches=%d", run.run_id, len(batches) + len(new_batches))
        return Outcome(run, new_batches, [])

    def patient_ids(self, run: Run) -> dict[int, str | None]:
        """Profile id -> PM PatientId from the run's patient list, re-read from the object store after a restart."""
        if self._pm_ids is None or self._pm_ids[0] != run.run_id:
            rows = parse_patients(self._objects.read(self._patients_key(run.run_id)))
            self._pm_ids = (run.run_id, {r.patient_profile_id: r.patient_id or None for r in rows})
        return self._pm_ids[1]

    def _verify(self, result: Result) -> None:
        for artifact in result.artifacts:
            verdict = verify_artifact(self._objects, self._bucket, artifact)
            if verdict != "verified":
                raise _Failed(f"ARTIFACT_{verdict.upper()}")

    def _retry(self, run: Run, kind: str, code: str) -> Outcome:
        attempts = run.bootstrap_attempts.get(kind, 0)
        log.warning("bootstrap_failed run=%s kind=%s code=%s attempts=%d", run.run_id, kind, code, attempts)
        if attempts >= planner.MAX_ATTEMPTS:
            return Outcome(replace(run, status="failed"), [], [])
        command_id = self._new_id()
        now = self._now()
        run = replace(run, bootstrap={**run.bootstrap, command_id: kind},
                      bootstrap_attempts={**run.bootstrap_attempts, kind: attempts + 1}, bootstrap_sent_at=now)
        return Outcome(run, [], [bootstrap_command(run.run_id, command_id, kind, now)])

    def _patients_key(self, run_id: str) -> str:
        return keys.part_key(self._client, run_id, RUN_BATCH, "control", "patients.csv.gz")

    def _list_patients(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """Patient states for every listed patient and batches over ALL of them (excluded ones too, so the ETL can explain the
        exclusion). Re-applying it creates only the batches still missing, so a crash mid-way never duplicates one."""
        key = self._patients_key(run.run_id)
        if key not in {a.s3_key for a in result.artifacts}:
            raise _Failed("NO_PATIENT_LIST")
        rows = parse_patients(self._objects.read(key))
        self._state.set_patients(PatientState(r.patient_profile_id, r.patient_id, run.run_id, None,
                                              "pending" if r.included else "excluded") for r in rows)
        self._pm_ids = (run.run_id, {r.patient_profile_id: r.patient_id or None for r in rows})
        existing = {b.batch_id for b in batches}
        planned = planner.plan_batches(run.run_id, [r.patient_profile_id for r in rows],
                                       with_attachments=run.manifest_sha256 is not None)
        log.info("patients_listed run=%s patients=%d included=%d", run.run_id, len(rows), sum(r.included for r in rows))
        return run, [b for b in planned if b.batch_id not in existing]

    def _snapshot_pm(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        if not result.artifacts:
            raise _Failed("NO_ARTIFACTS")
        return replace(run, pending_marks={**run.pending_marks, "pm": run.run_id}), []

    def _snapshot_ehr_mark(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        watermark = result.data.get("ehr_watermark")
        if not is_watermark(watermark):
            raise _Failed("BAD_WATERMARK")
        return replace(run, pending_marks={**run.pending_marks, "ehr": watermark}), []
