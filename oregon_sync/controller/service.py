"""The controller loop: starts a run, bootstraps it through the agent, turns the patient list into batches, drives the extract
commands and watches the agent's liveness. All I/O goes through small ports (queue, object store, state store, clock, id
generator); main.py provides the boto3 adapters, tests provide in-memory fakes.

    ctl = Controller(state, queue, objects, "acme", "bucket", time.time, lambda: uuid.uuid4().hex, stages={})
    ctl.start_run(manifest_sha256=None)      # persists the run and the active pointer, THEN sends the bootstrap commands
    exit_code = ctl.run_forever(stop)        # tick() until stop(): 3 = agent silent, 1 = unexpected error
Ordering (restart-safe at any line): persist -> send, persist -> delete. A StaleState on persist leaves the result message
for redelivery. Logs carry ids, counts, codes and exception class names only."""
from __future__ import annotations

import csv
import gzip
import io
import logging
import re
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from oregon_sync.common import keys
from oregon_sync.common.protocol import PROTOCOL_VERSION, Command, ProtocolError, Result, decode_result
from oregon_sync.controller import planner, results
from oregon_sync.controller.items import BOOTSTRAP_KINDS, STEP_STATUSES, STEPS, Batch, Load, PatientState, Run, bump
from oregon_sync.controller.state import StaleState
from oregon_sync.controller.verify import verify_artifact

log = logging.getLogger(__name__)

MAX_MESSAGES = 10
WAIT_S = 20
AGENT_SILENT_S = 7200
WORKING = ("planning", "extracting")
TERMINAL = ("delivered", "empty", "failed", "awaiting_approval")  # a run that produced its load no longer owns the agent
RUN_BATCH = "run"  # batch component of run-level control files (the agent's handlers.RUN_BATCH)
PATIENT_HEADER = ["patient_profile_id", "patient_id", "included"]
_SHA256 = re.compile(r"[0-9a-f]{64}")
_WATERMARK = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")  # the agent's EhrSource.server_time() format
_PROFILE_ID = re.compile(r"[0-9]{1,18}")
_LOAD_ID = re.compile(r"L[0-9]{3,}")
_APPROVER = re.compile(r"[A-Za-z0-9 ._@-]{1,64}")


class ControllerError(RuntimeError):
    """A refused operator request; carries a stable code only."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class PatientListError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class _BootstrapFailed(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---- ports --------------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Message:
    body: str
    receipt: str


class Queue(Protocol):
    def send(self, command: Command) -> None: ...

    def receive(self, max_messages: int, wait_s: int) -> list[Message]: ...

    def delete(self, receipt: str) -> None: ...


class ObjectStore(Protocol):
    def read(self, key: str) -> bytes: ...

    def keys(self, prefix: str) -> list[str]: ...

    def copy(self, source_key: str, dest_key: str) -> None: ...

    def head_object(self, **kwargs: Any) -> dict: ...  # the S3 call verify_artifact makes


class StateStorePort(Protocol):
    def get_run(self, run_id: str) -> Run | None: ...

    def put_run(self, run: Run, expected_version: int | None) -> None: ...

    def batches(self, run_id: str) -> list[Batch]: ...

    def put_batch(self, batch: Batch, expected_version: int | None) -> None: ...

    def set_patients(self, items: Iterable[PatientState]) -> None: ...

    def get_mark(self, name: str) -> str | None: ...

    def set_mark(self, name: str, value: str, expected: str | None) -> None: ...

    def get_load(self, load_id: str) -> Load | None: ...

    def put_load(self, load: Load, expected_version: int | None) -> None: ...

    def get_active_run_id(self) -> str | None: ...

    def set_active_run_id(self, run_id: str | None, expected: str | None) -> None: ...


# ---- pure helpers -------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class PatientRow:
    patient_profile_id: int
    patient_id: str  # PM PatientId; blank when the patient has none
    included: bool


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


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _merge(batches: list[Batch], changed: Iterable[Batch]) -> list[Batch]:
    by_id = {b.batch_id: b for b in batches} | {b.batch_id: b for b in changed}
    return sorted(by_id.values(), key=lambda b: b.batch_id)


# ---- controller ---------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Outcome:
    """What one result changes: the run to store, batches to store (version 0 = new) and commands to send after both."""
    run: Run
    batches: list[Batch]
    commands: list[Command]


class Controller:
    def __init__(self, state: StateStorePort, queue: Queue, objects: ObjectStore, client: str, bucket: str,
                 now: Callable[[], float], new_id: Callable[[], str], stages: Mapping[str, Callable[[Run], Run]]):
        self._state, self._queue, self._objects = state, queue, objects
        self._client, self._bucket = client, bucket
        self._now, self._new_id = now, new_id
        self._stages = stages
        self._unstaged: tuple[str, str] | None = None  # (run_id, status) already logged as having no stage
        self._pm_ids: tuple[str, dict[int, str | None]] | None = None  # (run_id, profile id -> PM PatientId), rebuilt on restart
        self._on_ok: dict[str, Callable[[Run, list[Batch], Result], tuple[Run, list[Batch]]]] = {
            "ping": lambda run, batches, result: (run, []), "list_patients": self._list_patients,
            "snapshot_pm": self._snapshot_pm, "snapshot_ehr_mark": self._snapshot_ehr_mark,
        }  # Strategy registry: what a verified bootstrap result adds to the run

    # ---- start-run --------------------------------------------------------------------------------------------------------

    def start_run(self, manifest_sha256: str | None) -> Run:
        """A new migration run owning the agent; refused (RUN_ACTIVE) while the active run is not terminal."""
        if manifest_sha256 is not None and not _SHA256.fullmatch(manifest_sha256):
            raise ControllerError("BAD_MANIFEST_SHA256")
        active_id = self._state.get_active_run_id()
        active = self._state.get_run(active_id) if active_id is not None else None
        if active is not None and active.status not in TERMINAL:
            raise ControllerError("RUN_ACTIVE")
        now = self._now()
        commands = {self._new_id(): kind for kind in BOOTSTRAP_KINDS}
        run_id = "R" + datetime.fromtimestamp(now, UTC).strftime("%Y%m%d%H%M%S")
        run = Run(run_id, "migration", "planning", None, _iso(now), 0, manifest_sha256, commands,
                  {kind: 1 for kind in BOOTSTRAP_KINDS}, (), now, {}, now)
        self._state.put_run(run, None)
        self._state.set_active_run_id(run_id, active_id)
        for command_id, kind in commands.items():
            self._queue.send(self._command(run_id, command_id, kind))
        log.info("run_started run=%s phase=%s attachments=%s", run_id, run.phase, manifest_sha256 is not None)
        return run

    def _command(self, run_id: str, command_id: str, kind: str) -> Command:
        return Command(command_id, run_id, kind, {}, _iso(self._now()), PROTOCOL_VERSION)

    # ---- the loop ---------------------------------------------------------------------------------------------------------

    def _active_run(self) -> Run | None:
        run_id = self._state.get_active_run_id()
        return self._state.get_run(run_id) if run_id is not None else None

    def _load(self) -> tuple[Run, list[Batch]] | None:
        run = self._active_run()
        return (run, self._state.batches(run.run_id)) if run is not None else None

    def run_forever(self, stop: Callable[[], bool]) -> int:
        """resume(), then tick() until stop(): 0 stopped, 3 agent silent, 1 unexpected error (logged by class name; ECS restarts
        the task and the stored state carries on)."""
        try:
            self.resume()
            while not stop():
                code = self.tick()
                if code is not None:
                    return code
        except Exception as exc:  # noqa: BLE001 - class name only (messages can quote data); the exit code reports it
            log.error("controller_stopped code=%s", type(exc).__name__)
            return 1
        return 0

    def resume(self) -> None:
        """A run left agent_unavailable goes back to what it was doing with a fresh silence clock; its outstanding command ids are
        kept, so the same-id re-sends and the agent's journal make the resume idempotent."""
        run = self._active_run()
        if run is None or run.status != "agent_unavailable":
            return
        status = "extracting" if set(BOOTSTRAP_KINDS) <= set(run.bootstrap_done) else "planning"
        self._state.put_run(bump(replace(run, status=status, last_result_at=self._now())), run.version)
        log.info("run_resumed run=%s status=%s", run.run_id, status)

    def commit_marks(self, run: Run) -> None:
        """Called by the stage that completes the run's load (M5/M6): writes each pending mark compare-and-set; the EHR watermark
        never moves backwards (same fixed ISO format, so the larger string is the later time)."""
        for name, value in sorted(run.pending_marks.items()):
            current = self._state.get_mark(name)
            if current == value or (name == "ehr" and current is not None and current > value):
                continue
            self._state.set_mark(name, value, current)
            log.info("mark_committed run=%s mark=%s", run.run_id, name)

    def tick(self) -> int | None:
        """One iteration: apply the waiting results, then move the active run on. Returns an exit code to stop with, else None."""
        ctx = self._load()
        for message in self._queue.receive(MAX_MESSAGES, WAIT_S):
            ctx = self._handle(message, ctx)
        return self._advance(*ctx) if ctx is not None else None

    def _handle(self, message: Message, ctx: tuple[Run, list[Batch]] | None) -> tuple[Run, list[Batch]] | None:
        try:
            result = decode_result(message.body)
        except ProtocolError as exc:
            log.warning("result_rejected code=%s", exc.code)
            self._queue.delete(message.receipt)
            return ctx
        if ctx is None or result.run_id != ctx[0].run_id or ctx[0].status not in WORKING:
            log.info("result_ignored run=%s kind=%s reason=not_working", result.run_id, result.kind)
            self._queue.delete(message.receipt)
            return ctx
        run, batches = ctx
        try:
            outcome = self._apply(run, batches, result)
            for batch in outcome.batches:  # batches before the run: a crash in between is repaired by the redelivery
                self._state.put_batch(batch, None if batch.version == 0 else batch.version - 1)
            stored = bump(outcome.run)
            self._state.put_run(stored, run.version)
        except StaleState as exc:
            log.warning("stale_state key=%s kind=%s action=keep_message", exc.key[0], result.kind)
            return self._load()
        for command in outcome.commands:
            self._queue.send(command)
        self._queue.delete(message.receipt)
        return stored, _merge(batches, outcome.batches)

    def _apply(self, run: Run, batches: list[Batch], result: Result) -> _Outcome:
        run = replace(run, last_result_at=self._now())
        if result.command_id in run.bootstrap:
            return self._bootstrap_result(run, batches, result)
        run, changed = results.apply_result(run, batches, result, lambda a: verify_artifact(self._objects, self._bucket, a))
        return _Outcome(run, changed, [])

    # ---- bootstrap ----------------------------------------------------------------------------------------------------------

    def _verify(self, result: Result) -> None:
        for artifact in result.artifacts:
            verdict = verify_artifact(self._objects, self._bucket, artifact)
            if verdict != "verified":
                raise _BootstrapFailed(f"ARTIFACT_{verdict.upper()}")

    def _bootstrap_result(self, run: Run, batches: list[Batch], result: Result) -> _Outcome:
        kind = run.bootstrap[result.command_id]
        run = replace(run, bootstrap={cid: k for cid, k in run.bootstrap.items() if cid != result.command_id})
        try:
            if result.kind != kind or result.status != "ok":
                raise _BootstrapFailed(result.error_code or f"STATUS_{result.status.upper()}")
            self._verify(result)
            run, new_batches = self._on_ok[kind](run, batches, result)
        except (_BootstrapFailed, PatientListError) as exc:
            return self._retry(run, kind, exc.code)
        done = run.bootstrap_done + (() if kind in run.bootstrap_done else (kind,))
        run = replace(run, bootstrap_done=done)
        if set(BOOTSTRAP_KINDS) <= set(done):
            run = replace(run, status="extracting")
            log.info("bootstrap_done run=%s batches=%d", run.run_id, len(_merge(batches, new_batches)))
        return _Outcome(run, new_batches, [])

    def _retry(self, run: Run, kind: str, code: str) -> _Outcome:
        attempts = run.bootstrap_attempts.get(kind, 0)
        log.warning("bootstrap_failed run=%s kind=%s code=%s attempts=%d", run.run_id, kind, code, attempts)
        if attempts >= planner.MAX_ATTEMPTS:
            return _Outcome(replace(run, status="failed"), [], [])
        command_id = self._new_id()
        run = replace(run, bootstrap={**run.bootstrap, command_id: kind},
                      bootstrap_attempts={**run.bootstrap_attempts, kind: attempts + 1}, bootstrap_sent_at=self._now())
        return _Outcome(run, [], [self._command(run.run_id, command_id, kind)])

    def _patients_key(self, run_id: str) -> str:
        return keys.part_key(self._client, run_id, RUN_BATCH, "control", "patients.csv.gz")

    def _list_patients(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """Patient states for every listed patient and batches over ALL of them (excluded ones too, so the ETL can explain the
        exclusion). Re-applying it creates only the batches still missing, so a crash mid-way never duplicates one."""
        key = self._patients_key(run.run_id)
        if key not in {a.s3_key for a in result.artifacts}:
            raise _BootstrapFailed("NO_PATIENT_LIST")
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
            raise _BootstrapFailed("NO_ARTIFACTS")
        return replace(run, pending_marks={**run.pending_marks, "pm": run.run_id}), []

    def _snapshot_ehr_mark(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        watermark = result.data.get("ehr_watermark")
        if not is_watermark(watermark):
            raise _BootstrapFailed("BAD_WATERMARK")
        return replace(run, pending_marks={**run.pending_marks, "ehr": watermark}), []

    # ---- moving the run on --------------------------------------------------------------------------------------------------

    def _advance(self, run: Run, batches: list[Batch]) -> int | None:
        now = self._now()
        try:
            outstanding = len(run.bootstrap) + planner.outstanding(batches)
            if run.status in WORKING and outstanding and now - run.last_result_at >= AGENT_SILENT_S:
                self._set_status(run, "agent_unavailable")  # marks untouched: they move only when a load completes
                log.error("agent_silent run=%s outstanding=%d silent_s=%d", run.run_id, outstanding, now - run.last_result_at)
                return 3
            if run.status == "planning" and run.bootstrap and now - run.bootstrap_sent_at > planner.RESEND_AFTER_S:
                self._resend_bootstrap(run, now)
            elif run.status == "extracting":
                self._extract(run, batches, now)
            elif run.status in ("loading", "building"):
                self._run_stage(run)
        except StaleState as exc:
            log.warning("stale_state key=%s action=reload_next_tick", exc.key[0])
        return None

    def _set_status(self, run: Run, status: str) -> Run:
        stored = bump(replace(run, status=status))
        self._state.put_run(stored, run.version)
        log.info("run_status run=%s status=%s", run.run_id, status)
        return stored

    def _extract(self, run: Run, batches: list[Batch], now: float) -> None:
        failed = planner.any_failed(batches)
        if failed:
            self._set_status(run, "failed")
            log.error("run_failed run=%s steps=%s", run.run_id, ",".join(f"{b}/{s}" for b, s in failed))
            return
        if planner.all_verified(batches):
            self._run_stage(self._set_status(run, "loading"))
            return
        commands, changed = planner.next_commands(run, batches, now, self._new_id, self._patient_ids(run), run.manifest_sha256)
        for batch in changed:  # each batch persisted BEFORE its commands are sent; a StaleState stops here
            self._state.put_batch(batch, batch.version - 1)
            for command in (c for c in commands if c.params["batch_id"] == batch.batch_id):
                self._queue.send(command)
        if commands:
            log.info("extracts_sent run=%s commands=%d outstanding=%d", run.run_id, len(commands),
                     planner.outstanding(_merge(batches, changed)))

    def _patient_ids(self, run: Run) -> dict[int, str | None]:
        """Profile id -> PM PatientId from the run's patient list, re-read from the object store after a restart."""
        if self._pm_ids is None or self._pm_ids[0] != run.run_id:
            rows = parse_patients(self._objects.read(self._patients_key(run.run_id)))
            self._pm_ids = (run.run_id, {r.patient_profile_id: r.patient_id or None for r in rows})
        return self._pm_ids[1]

    def _run_stage(self, run: Run) -> None:
        """Stage seam (M5/M6): the stage registered for the run's status gets the run; a changed run it returns is stored."""
        stage = self._stages.get(run.status)
        if stage is None:
            if self._unstaged != (run.run_id, run.status):
                log.info("no_stage_configured run=%s status=%s", run.run_id, run.status)
                self._unstaged = (run.run_id, run.status)
            return
        updated = stage(run)
        if updated != run:
            self._state.put_run(bump(replace(updated, version=run.version)), run.version)
            log.info("stage_done run=%s from=%s to=%s", run.run_id, run.status, updated.status)

    # ---- operator commands --------------------------------------------------------------------------------------------------

    def status(self, run_id: str | None) -> list[str]:
        """Counts only (no patient ids): run, batches by step status, outstanding commands, bootstrap progress and marks."""
        run = self._state.get_run(run_id) if run_id is not None else self._active_run()
        if run is None and run_id is not None:
            raise ControllerError("NO_RUN")
        marks = f"mark_pm={self._state.get_mark('pm')} mark_ehr={self._state.get_mark('ehr')}"
        if run is None:
            return ["run=none", marks]
        batches = self._state.batches(run.run_id)
        lines = [f"run={run.run_id} phase={run.phase} status={run.status} started_at={run.started_at}", f"batches={len(batches)}"]
        for step in STEPS:
            counts = Counter(b.steps[step] for b in batches if step in b.steps)
            if counts:
                lines.append(f"step={step} " + " ".join(f"{s}={counts[s]}" for s in STEP_STATUSES if counts[s]))
        outstanding = len(run.bootstrap) + planner.outstanding(batches)
        lines += [
            f"outstanding_commands={outstanding} bootstrap_outstanding={len(run.bootstrap)}",
            f"bootstrap_done={','.join(sorted(run.bootstrap_done))}",
            f"{marks} pending_marks={','.join(sorted(run.pending_marks))}",
            f"last_result_at={_iso(run.last_result_at)}",
        ]
        return lines

    def approve_load(self, load_id: str, by: str) -> int:
        """Server-side copies of <client>/athena-loads/<load>/ (minus approved/) into its approved/ folder, then the load is
        marked approved (conditional put). Copies are idempotent, so a retry after a partial failure is safe. Returns the file
        count."""
        if not _LOAD_ID.fullmatch(load_id):
            raise ControllerError("BAD_LOAD_ID")
        if not _APPROVER.fullmatch(by):
            raise ControllerError("BAD_APPROVER")
        load = self._state.get_load(load_id)
        if load is None:
            raise ControllerError("NO_LOAD")
        if load.status != "awaiting_approval":
            raise ControllerError("NOT_AWAITING_APPROVAL")
        prefix = f"{self._client}/athena-loads/{load_id}/"
        files = [k for k in self._objects.keys(prefix) if not k.startswith(prefix + "approved/")]
        if not files:
            raise ControllerError("EMPTY_LOAD")
        for key in files:
            self._objects.copy(key, prefix + "approved/" + key.removeprefix(prefix))
        approved = bump(replace(load, status="approved", approved_by=by, approved_at=_iso(self._now())))
        self._state.put_load(approved, load.version)
        log.info("load_approved load=%s files=%d", load_id, len(files))  # the approver's name is not logged
        return len(files)

    def _resend_bootstrap(self, run: Run, now: float) -> None:
        """Same ids again (the agent's journal answers a finished command from its journal): repairs a lost or unsent command."""
        self._state.put_run(bump(replace(run, bootstrap_sent_at=now)), run.version)
        for command_id, kind in sorted(run.bootstrap.items()):
            self._queue.send(self._command(run.run_id, command_id, kind))
        log.info("bootstrap_resent run=%s commands=%d", run.run_id, len(run.bootstrap))
