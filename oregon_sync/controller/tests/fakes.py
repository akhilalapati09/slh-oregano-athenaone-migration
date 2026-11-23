"""In-memory fakes of the controller's ports (queue, object store, state store, clock, id generator), a tiny fake agent and
helpers shared by the controller tests. Synthetic data only."""
from __future__ import annotations

import contextlib
import csv
import gzip
import hashlib
import io
from collections.abc import Callable
from datetime import UTC, datetime

from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.common.protocol import Artifact, Command, Result, encode
from oregon_sync.controller import service as svc
from oregon_sync.controller.box import LoadCount
from oregon_sync.controller.items import Load, Run, StateError, validate_batch, validate_load, validate_run
from oregon_sync.controller.state import StaleState

CLIENT = "acme"
BUCKET = "acme-bucket"
START = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC).timestamp()
WATERMARK = "2026-11-23T11:59:30"
# synthetic patients: (patient_profile_id, PM PatientId, included)
OLD_MARKS = {"ehr": "2026-11-01T00:00:00", "pm": "R20261101000000"}  # committed by an earlier run
PATIENTS = ((900001, "PMX900001", 1), (900002, "PMX900002", 1), (900003, "", 0), (900004, "PMX900004", 0))
EHR_PROBLEMS_HEADER = ("Record Number Category 1", "Client Record Number 1", "Last Name", "DOB", "Problem Code",
                       "Extraction Date", "src_problem_id")


class FakeQueue:
    """Commands land in `sent`; results are pushed into the inbox. A received message stays in flight (invisible) until
    deleted; requeue() makes the undeleted ones visible again, like an SQS visibility timeout."""

    def __init__(self):
        self.sent: list[Command] = []
        self.inbox: list[svc.Message] = []
        self.in_flight: list[svc.Message] = []
        self.deleted: list[str] = []
        self.fail_send = False
        self.receives = 0
        self._n = 0

    def push(self, body: str) -> str:
        self._n += 1
        receipt = f"rh-{self._n}"
        self.inbox.append(svc.Message(body, receipt))
        return receipt

    def send(self, command: Command) -> None:
        if self.fail_send:
            raise ConnectionError("queue down")
        self.sent.append(command)

    def receive(self, max_messages: int, wait_s: int) -> list[svc.Message]:
        assert (max_messages, wait_s) == (10, 20)
        self.receives += 1
        batch, self.inbox = self.inbox[:max_messages], self.inbox[max_messages:]
        self.in_flight += batch
        return batch

    def delete(self, receipt: str) -> None:
        self.deleted.append(receipt)
        self.in_flight = [m for m in self.in_flight if m.receipt != receipt]

    def requeue(self) -> None:
        self.inbox, self.in_flight = self.in_flight + self.inbox, []


class FakeObjects:
    """clock: the time a put records as the object's LastModified; without one an object counts as written just now
    (modified_at returns +inf, so no staleness check refuses it)."""

    def __init__(self, clock: Callable[[], float] | None = None):
        self.data: dict[str, bytes] = {}
        self.copies: list[tuple[str, str]] = []
        self.modified: dict[str, float] = {}
        self._clock = clock

    def put(self, key: str, data: bytes) -> Artifact:
        self.data[key] = data
        self.modified[key] = self._clock() if self._clock is not None else float("inf")
        return Artifact(key, hashlib.sha256(data).hexdigest(), len(data), 1)

    def _get(self, key: str, operation: str) -> bytes:
        if key not in self.data:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, operation)   # as S3 answers a missing key
        return self.data[key]

    def read(self, key: str) -> bytes:
        return self._get(key, "GetObject")

    def keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.data if k.startswith(prefix))

    def copy(self, source_key: str, dest_key: str) -> None:
        self.copies.append((source_key, dest_key))
        self.data[dest_key] = self.data[source_key]

    def download(self, key: str, path) -> None:
        path.write_bytes(self._get(key, "GetObject"))

    def upload(self, path, key: str) -> None:
        self.data[key] = path.read_bytes()

    @contextlib.contextmanager
    def open(self, key: str):
        yield io.BytesIO(self._get(key, "GetObject"))

    def modified_at(self, key: str) -> float:
        self._get(key, "HeadObject")
        return self.modified.get(key, float("inf"))

    def head_object(self, Bucket: str, Key: str, ChecksumMode: str) -> dict:  # the S3 call verify_artifact makes
        assert Bucket == BUCKET
        if Key not in self.data:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        body = self.data[Key]
        return {"ContentLength": len(body), "Metadata": {"sha256": hashlib.sha256(body).hexdigest()}}


class FakeState:
    """Enforces the StateStore rules: version == expected + 1 (0 for a first write), StaleState on a conflict.
    stale_on / crash_on make the next write of that operation raise StaleState / RuntimeError (a killed task)."""

    def __init__(self):
        self.runs: dict[str, Run] = {}
        self.batch_map: dict[tuple[str, str], object] = {}
        self.patients: dict[int, object] = {}
        self.marks: dict[str, str] = {}
        self.loads: dict[str, Load] = {}
        self.active: str | None = None
        self.stale_on: set[str] = set()
        self.crash_on: set[str] = set()
        self.batch_puts = 0
        self.load_counter = 0

    def _guard(self, op: str, key: tuple[str, str], stored: int | None, version: int, expected: int | None) -> None:
        if op in self.crash_on:
            self.crash_on.discard(op)
            raise RuntimeError("killed")
        if version != (0 if expected is None else expected + 1):
            raise StateError("BAD_VERSION")
        if op in self.stale_on:
            self.stale_on.discard(op)
            raise StaleState(key)
        if stored != expected:
            raise StaleState(key)

    def get_run(self, run_id):
        return self.runs.get(run_id)

    def put_run(self, run, expected_version):
        validate_run(run)
        old = self.runs.get(run.run_id)
        self._guard("put_run", ("RUN#" + run.run_id, "META"), old and old.version, run.version, expected_version)
        self.runs[run.run_id] = run

    def batches(self, run_id):
        return sorted((b for (r, _), b in self.batch_map.items() if r == run_id), key=lambda b: b.batch_id)

    def put_batch(self, batch, expected_version):
        validate_batch(batch)
        old = self.batch_map.get((batch.run_id, batch.batch_id))
        self._guard("put_batch", ("RUN#" + batch.run_id, "BATCH#" + batch.batch_id), old and old.version, batch.version,
                    expected_version)
        self.batch_map[(batch.run_id, batch.batch_id)] = batch
        self.batch_puts += 1

    def set_patients(self, items):
        for p in items:
            self.patients[p.patient_profile_id] = p

    def get_mark(self, name):
        return self.marks.get(name)

    def set_mark(self, name, value, expected):
        if self.marks.get(name) != expected:
            raise StaleState(("MARK#" + name, "STATE"))
        self.marks[name] = value

    def get_load(self, load_id):
        return self.loads.get(load_id)

    def put_load(self, load, expected_version):
        validate_load(load)
        old = self.loads.get(load.load_id)
        self._guard("put_load", ("LOAD#" + load.load_id, "META"), old and old.version, load.version, expected_version)
        self.loads[load.load_id] = load

    def next_load_id(self):
        self.load_counter += 1
        return f"L{self.load_counter:03d}"

    def get_active_run_id(self):
        return self.active

    def set_active_run_id(self, run_id, expected):
        if self.active != expected:
            raise StaleState(("ACTIVE#run", "STATE"))
        self.active = run_id


class FakeBox:
    """The staging box: records each load (batch id, patient ids, include_reference, expect_ehr); `fail` holds BoxErrors raised
    by the next loads, one per call. Counts: one PM row per patient, two EHR rows (one with a value nulled by conversion)."""

    def __init__(self):
        self.loads: list[tuple[str, tuple[int, ...], bool, bool]] = []
        self.ensured = 0
        self.fail: list[Exception] = []

    def ensure_running(self) -> None:
        self.ensured += 1

    def load_batch(self, client, run_id, batch_id, patient_profile_ids, include_reference, expect_ehr):
        assert client == CLIENT
        self.loads.append((batch_id, tuple(patient_profile_ids), include_reference, expect_ehr))
        if self.fail:
            raise self.fail.pop(0)
        n = len(patient_profile_ids)
        return {"PatientProfile": LoadCount(n, n, 0), "ehr_s01_problems": LoadCount(2, 2, 1)}


class Clock:
    def __init__(self, t: float = START):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Ids:
    def __init__(self):
        self.n = 0

    def __call__(self) -> str:
        self.n += 1
        return f"c{self.n:04d}"


def patients_csv_gz(rows=PATIENTS, header=("patient_profile_id", "patient_id", "included")) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return gzip.compress(text.getvalue().encode("utf-8"), mtime=0)


def cmd_time(cmd: Command) -> float:
    return datetime.strptime(cmd.issued_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def snapshot_gz(rows) -> bytes:
    """An agent snapshot file: (pk, patient_profile_id, row_hash) rows, sorted as the agent writes them."""
    return patients_csv_gz(sorted(rows), ("pk", "patient_profile_id", "row_hash"))


def row_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeAgent:
    """Answers every command it has not answered yet: writes its files into the fake store (true size and sha256) and pushes
    the encoded result. `fail` maps a kind to the error code to answer with instead; commands whose kind is in `drop` are
    swallowed without an answer (a poison command the agent never finishes). The PM snapshot is `snapshot` (table -> rows;
    default: one PatientProfile row per patient); changed_ehr answers `changed_ehr` (PM PatientIds, inline or, with
    changed_artifact, as changed_ehr_ids.csv.gz) and the watermark `ehr_mark`; extract_ehr writes `problems`
    (pm id -> [(src_problem_id, code)]) when set, else one problem per patient."""

    def __init__(self, queue: FakeQueue, objects: FakeObjects, patients=PATIENTS, fail=None):
        self.queue, self.objects, self.patients, self.fail = queue, objects, patients, dict(fail or {})
        self.answered: set[str] = set()
        self.drop: set[str] = set()
        self.snapshot: dict[str, list[tuple[int, int, str]]] | None = None
        self.changed_ehr: list[str] = []
        self.changed_artifact = False
        self.ehr_mark = WATERMARK
        self.problems: dict[str, list[tuple[str, str]]] | None = None

    def snapshot_rows(self) -> dict[str, list[tuple[int, int, str]]]:
        if self.snapshot is not None:
            return self.snapshot
        return {"PatientProfile": [(p, p, row_digest(f"{p}{pm}")) for p, pm, _ in self.patients]}

    def result(self, cmd: Command) -> Result:
        if cmd.kind in self.fail:
            return Result(cmd.command_id, cmd.run_id, cmd.kind, "failed", {}, error_code=self.fail[cmd.kind],
                          finished_at="2026-11-23T12:00:05Z")
        artifacts: list[Artifact] = []
        data: dict = {}
        if cmd.kind == "list_patients":
            key = keys.part_key(CLIENT, cmd.run_id, "run", "control", "patients.csv.gz")
            artifacts.append(self.objects.put(key, patients_csv_gz(self.patients)))
        elif cmd.kind == "snapshot_pm":
            for table, rows in sorted(self.snapshot_rows().items()):
                artifacts.append(self.objects.put(keys.snapshot_key(CLIENT, cmd.run_id, table), snapshot_gz(rows)))
        elif cmd.kind == "snapshot_ehr_mark":
            data = {"ehr_watermark": WATERMARK}
        elif cmd.kind == "changed_ehr":
            data = {"ehr_watermark": self.ehr_mark}
            if self.changed_artifact:
                key = keys.part_key(CLIENT, cmd.run_id, "run", "control", "changed_ehr_ids.csv.gz")
                artifacts.append(self.objects.put(key, patients_csv_gz([(i,) for i in self.changed_ehr], ("pm_patient_id",))))
                data["pm_patient_ids_artifact"] = True
            else:
                data["pm_patient_ids"] = list(self.changed_ehr)
        elif cmd.kind == "extract_ehr":   # one patient-level EHR output (a row per patient) and one lookup output
            batch_id = cmd.params["batch_id"]
            extracted = datetime.fromtimestamp(cmd_time(cmd), UTC).strftime("%m/%d/%Y")   # the query's SYSDATE
            problems = [("Legacy Patient ID", pm_id, "TESTPATIENT", "01/15/1970", code, extracted, src_id)
                        for pm_id in cmd.params["pm_patient_ids"]
                        for src_id, code in (self.problems.get(pm_id, []) if self.problems is not None
                                             else [(f"{batch_id}-{pm_id}", "")])]
            for name, header, rows in (
                    ("EHR_S01_problems", EHR_PROBLEMS_HEADER, problems),
                    ("EHR_S05_vitals_B", ("HDID", "NAME"), [("1", "WEIGHT")])):
                key = keys.part_key(CLIENT, cmd.run_id, batch_id, "ehr", f"{name}.csv.gz")
                artifacts.append(self.objects.put(key, patients_csv_gz(rows, header)))
        elif cmd.kind.startswith("extract_"):
            step = cmd.kind.removeprefix("extract_")
            key = keys.part_key(CLIENT, cmd.run_id, cmd.params["batch_id"], step, f"{step}.csv.gz")
            artifacts.append(self.objects.put(key, f"synthetic {cmd.command_id}".encode()))
        return Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {"rows": 1}, tuple(artifacts), data=data,
                      finished_at="2026-11-23T12:00:05Z")

    def answer(self) -> int:
        fresh = [c for c in self.queue.sent if c.command_id not in self.answered]
        for cmd in fresh:
            self.answered.add(cmd.command_id)
            if cmd.kind not in self.drop:
                self.queue.push(encode(self.result(cmd)))
        return len(fresh)


def run_of(env) -> Run:
    return env.state.runs[env.state.active]


def bootstrap(env, ctl=None) -> svc.Controller:
    """start-run and let the fake agent answer the four bootstrap commands."""
    ctl = ctl or env.controller()
    ctl.start_run(None)
    env.agent.answer()
    ctl.tick()
    return ctl


def silence(env, ctl) -> int:
    """Let the agent go quiet for AGENT_SILENT_S with commands outstanding; returns the tick's exit code."""
    env.clock.t += svc.AGENT_SILENT_S
    return ctl.tick()
