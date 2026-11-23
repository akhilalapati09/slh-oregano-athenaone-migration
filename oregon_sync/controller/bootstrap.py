"""Bootstrap of a run: the agent's patient list (parse_patients) and what each bootstrap result changes, as per-phase data
(PHASE_BOOTSTRAP: which kinds a phase sends; the phase's registry: what each verified result adds; the phase's completion
step). No queue access here: the loop (service.py) persists the Outcome, THEN sends its commands, THEN deletes the result.

    boot = Bootstrap(state, objects, "acme", "bucket", time.time, new_id)
    command = boot.command(run, command_id, "changed_ehr", now)   # params from the stored marks (since = ehr mark - 1 h)
    outcome = boot.apply(run, batches, result)     # result.command_id is one of run.bootstrap
    rows = parse_patients(gz_bytes)                # PatientListError(code) on a malformed file
migration: list_patients plans batches over every listed patient; complete -> extracting.
delta: snapshot_pm records the snapshot's tables, changed_ehr the changed EHR ids (stored as changed_ehr_ids.csv.gz) and the
next watermark; complete -> the touched patients (deltas: the PM snapshot diffed against the one of the `pm` mark's run,
the EHR ids, the patients new since that run's patient list) get batches and the run goes extracting, or `empty` when
nothing was touched; a DeltaError or a malformed patient list fails the run (no partial diff is ever used).
A result that is not ok, an unverified artifact, a malformed patient list or watermark is re-sent with a NEW command id
until planner.MAX_ATTEMPTS sends of that kind, then the run fails. Errors and logs carry ids, counts and codes only."""
from __future__ import annotations

import contextlib
import csv
import gzip
import io
import logging
import re
import tempfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from oregon_sync.common import keys
from oregon_sync.common.protocol import PROTOCOL_VERSION, Command, Result
from oregon_sync.controller import deltas, planner
from oregon_sync.controller.items import PHASE_BOOTSTRAP, Batch, PatientState, Run, utc_iso
from oregon_sync.controller.verify import verify_artifact

if TYPE_CHECKING:
    from oregon_sync.controller.service import ObjectStore, StateStorePort

log = logging.getLogger(__name__)

RUN_BATCH = "run"  # batch component of run-level control files (the agent's handlers.RUN_BATCH)
CHANGED_IDS = "changed_ehr_ids.csv.gz"  # the changed EHR PM PatientIds of a delta run (the agent's, or written from inline)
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


Handler = Callable[[Run, list[Batch], Result], tuple[Run, list[Batch]]]


class Bootstrap:
    def __init__(self, state: StateStorePort, objects: ObjectStore, client: str, bucket: str, now: Callable[[], float],
                 new_id: Callable[[], str]):
        self._state, self._objects = state, objects
        self._client, self._bucket = client, bucket
        self._now, self._new_id = now, new_id
        self._pm_ids: tuple[str, dict[int, str | None]] | None = None  # (run_id, profile id -> PM PatientId), rebuilt on restart

        def nothing(run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
            return run, []

        # Strategy registries per phase: what a verified bootstrap result adds to the run, and the completion step
        self._on_ok: dict[str, dict[str, Handler]] = {
            "migration": {"ping": nothing, "list_patients": self._list_patients, "snapshot_pm": self._snapshot_pm,
                          "snapshot_ehr_mark": self._snapshot_ehr_mark},
            "delta": {"ping": nothing, "list_patients": self._patient_list_present, "snapshot_pm": self._snapshot_tables,
                      "changed_ehr": self._changed_ehr},
        }
        self._on_complete: dict[str, Callable[[Run, list[Batch]], tuple[Run, list[Batch]]]] = {
            "migration": lambda run, batches: (replace(run, status="extracting"), []), "delta": self._plan_delta,
        }

    def command(self, run: Run, command_id: str, kind: str, now: float) -> Command:
        """A bootstrap command; changed_ehr asks from the stored EHR watermark minus the overlap (stable across re-sends)."""
        params = {"since": deltas.since_for(self._state.get_mark("ehr"))} if kind == "changed_ehr" else {}
        return Command(command_id, run.run_id, kind, params, utc_iso(now), PROTOCOL_VERSION)

    def apply(self, run: Run, batches: list[Batch], result: Result) -> Outcome:
        """The outcome of the bootstrap result `result` (its command id is outstanding in run.bootstrap)."""
        kind = run.bootstrap[result.command_id]
        run = replace(run, bootstrap={cid: k for cid, k in run.bootstrap.items() if cid != result.command_id})
        try:
            if result.kind != kind or result.status != "ok":
                raise _Failed(result.error_code or f"STATUS_{result.status.upper()}")
            self._verify(result)
            run, new_batches = self._on_ok[run.phase][kind](run, batches, result)
        except (_Failed, PatientListError) as exc:
            return self._retry(run, kind, exc.code)
        done = run.bootstrap_done + (() if kind in run.bootstrap_done else (kind,))
        run = replace(run, bootstrap_done=done)
        if set(PHASE_BOOTSTRAP[run.phase]) <= set(done):
            run, more = self._on_complete[run.phase](run, batches + new_batches)
            new_batches = new_batches + more
            log.info("bootstrap_done run=%s phase=%s status=%s batches=%d", run.run_id, run.phase, run.status,
                     len(batches) + len(new_batches))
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
        return Outcome(run, [], [self.command(run, command_id, kind, now)])

    def _patients_key(self, run_id: str) -> str:
        return keys.part_key(self._client, run_id, RUN_BATCH, "control", "patients.csv.gz")

    def _changed_key(self, run_id: str) -> str:
        return keys.part_key(self._client, run_id, RUN_BATCH, "control", CHANGED_IDS)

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

    # ---- delta ------------------------------------------------------------------------------------------------------------

    def _patient_list_present(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """The delta run's patient list is read when the bootstrap completes (pm index, new patients)."""
        if self._patients_key(run.run_id) not in {a.s3_key for a in result.artifacts}:
            raise _Failed("NO_PATIENT_LIST")
        return run, []

    def _snapshot_tables(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        prefix, suffix = keys.snapshot_key(self._client, run.run_id, "x")[:-len("x.csv.gz")], ".csv.gz"
        tables = sorted(a.s3_key[len(prefix):-len(suffix)] for a in result.artifacts)
        if not tables or not all(a.s3_key.startswith(prefix) and a.s3_key.endswith(suffix) for a in result.artifacts) \
                or not all(keys.is_id(t) for t in tables):
            raise _Failed("NO_SNAPSHOT_TABLES")
        return replace(run, snapshot_tables=tuple(tables), pending_marks={**run.pending_marks, "pm": run.run_id}), []

    def _changed_ehr(self, run: Run, batches: list[Batch], result: Result) -> tuple[Run, list[Batch]]:
        """The next EHR watermark (never backwards) and the changed ids: the agent's artifact, or the inline list written to
        the same key (one format for the completion step to read)."""
        try:
            watermark = deltas.next_watermark(self._state.get_mark("ehr"), result.data.get("ehr_watermark"))
        except deltas.DeltaError as exc:
            raise _Failed(exc.code) from None
        key = self._changed_key(run.run_id)
        if result.data.get("pm_patient_ids_artifact") is True:
            if key not in {a.s3_key for a in result.artifacts}:
                raise _Failed("NO_IDS_ARTIFACT")
        else:
            ids = result.data.get("pm_patient_ids")
            if not isinstance(ids, list):
                raise _Failed("BAD_IDS")
            self._write_ids(key, ids)
        return replace(run, pending_marks={**run.pending_marks, "ehr": watermark}), []

    def _write_ids(self, key: str, ids: list) -> None:
        with tempfile.TemporaryDirectory(prefix="oregon-ids-") as folder:
            path = Path(folder) / CHANGED_IDS
            with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, lineterminator="\n")
                writer.writerow(deltas.CHANGED_IDS_HEADER)
                writer.writerows([str(i)] for i in ids)     # screened by deltas.read_changed_ids when read back
            self._objects.upload(path, key)

    def _snapshot_pairs(self, run: Run, previous: str, table_seen: list[str]) -> Iterator[tuple[str, Iterator, Iterator]]:
        """(table, old rows, new rows) per table of this run's snapshot, both files streamed; a table missing on the old side
        diffs against nothing (every row added). table_seen[0] names the table being diffed (for the error log)."""
        old_keys = set(self._objects.keys(keys.snapshot_key(self._client, previous, "x")[:-len("x.csv.gz")]))
        for table in run.snapshot_tables:
            table_seen[0] = table
            old_key = keys.snapshot_key(self._client, previous, table)
            with contextlib.ExitStack() as stack:
                new = stack.enter_context(self._objects.open(keys.snapshot_key(self._client, run.run_id, table)))
                if old_key in old_keys:
                    old_rows = deltas.read_snapshot(stack.enter_context(self._objects.open(old_key)))
                else:
                    log.warning("snapshot_table_new run=%s table=%s", run.run_id, table)
                    old_rows = iter(())
                yield table, old_rows, deltas.read_snapshot(new)

    def _plan_delta(self, run: Run, batches: list[Batch]) -> tuple[Run, list[Batch]]:
        previous = self._state.get_mark("pm")
        table_seen = [""]
        pairs = self._snapshot_pairs(run, previous, table_seen)
        try:
            pm_diff = deltas.diff_snapshot(pairs)
            table_seen[0] = ""
            with self._objects.open(self._changed_key(run.run_id)) as fh:
                ids = deltas.read_changed_ids(fh)
            current = parse_patients(self._objects.read(self._patients_key(run.run_id)))
            before = parse_patients(self._objects.read(self._patients_key(previous)))
        except (deltas.DeltaError, PatientListError) as exc:
            log.error("delta_diff_failed run=%s code=%s table=%s", run.run_id, exc.code, getattr(exc, "table", "") or
                      table_seen[0])
            return replace(run, status="failed"), []
        finally:
            pairs.close()
        index = {r.patient_id: r.patient_profile_id for r in current if r.patient_id}
        touched = deltas.touched_patients(pm_diff, ids.ids, index)
        new = deltas.new_patients([r.patient_profile_id for r in before], [r.patient_profile_id for r in current])
        patients = touched.patients | new
        counts = {"patients": len(patients), "from_pm": touched.from_pm, "from_ehr": touched.from_ehr, "both": touched.both,
                  "new": len(new), "unknown_ehr_ids": touched.unknown_ehr_ids, "invalid_ehr_ids": ids.invalid}
        log.info("delta_planned run=%s %s", run.run_id, " ".join(f"{k}={v}" for k, v in counts.items()))
        if not patients:
            return replace(run, status="empty", touched=counts), []
        existing = {b.batch_id for b in batches}
        planned = planner.plan_batches(run.run_id, patients, with_attachments=run.manifest_sha256 is not None)
        return replace(run, status="extracting", touched=counts), [b for b in planned if b.batch_id not in existing]
