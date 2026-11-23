"""Unit tests for oregon_sync/controller/service.py: the controller loop driven through in-memory fakes of its ports (queue,
object store, state store, clock, id generator) and a tiny fake agent. Synthetic data only; nothing touches the network.
   py -m pytest oregon_sync/controller/tests/test_service.py -q"""
from __future__ import annotations

import csv
import dataclasses
import gzip
import hashlib
import io
from datetime import UTC, datetime

import pytest
from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.common.protocol import Artifact, Command, Result, encode
from oregon_sync.controller import planner
from oregon_sync.controller import service as svc
from oregon_sync.controller.items import Load, Run, StateError, validate_batch, validate_run
from oregon_sync.controller.state import StaleState

CLIENT = "acme"
BUCKET = "acme-bucket"
START = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC).timestamp()
WATERMARK = "2026-11-23T11:59:30"
# synthetic patients: (patient_profile_id, PM PatientId, included)
PATIENTS = ((900001, "PMX900001", 1), (900002, "PMX900002", 1), (900003, "", 0), (900004, "PMX900004", 0))


# ---- fakes --------------------------------------------------------------------------------------------------------------------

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
    def __init__(self):
        self.data: dict[str, bytes] = {}
        self.copies: list[tuple[str, str]] = []

    def put(self, key: str, data: bytes) -> Artifact:
        self.data[key] = data
        return Artifact(key, hashlib.sha256(data).hexdigest(), len(data), 1)

    def read(self, key: str) -> bytes:
        return self.data[key]

    def keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.data if k.startswith(prefix))

    def copy(self, source_key: str, dest_key: str) -> None:
        self.copies.append((source_key, dest_key))
        self.data[dest_key] = self.data[source_key]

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
        old = self.loads.get(load.load_id)
        self._guard("put_load", ("LOAD#" + load.load_id, "META"), old and old.version, load.version, expected_version)
        self.loads[load.load_id] = load

    def get_active_run_id(self):
        return self.active

    def set_active_run_id(self, run_id, expected):
        if self.active != expected:
            raise StaleState(("ACTIVE#run", "STATE"))
        self.active = run_id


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


class FakeAgent:
    """Answers every command it has not answered yet: writes its files into the fake store (true size and sha256) and pushes
    the encoded result. `fail` maps a kind to the error code to answer with instead."""

    def __init__(self, queue: FakeQueue, objects: FakeObjects, patients=PATIENTS, fail=None):
        self.queue, self.objects, self.patients, self.fail = queue, objects, patients, dict(fail or {})
        self.answered: set[str] = set()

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
            artifacts.append(self.objects.put(keys.snapshot_key(CLIENT, cmd.run_id, "patient"), b"synthetic snapshot"))
        elif cmd.kind == "snapshot_ehr_mark":
            data = {"ehr_watermark": WATERMARK}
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
            self.queue.push(encode(self.result(cmd)))
        return len(fresh)


@pytest.fixture
def env():
    state, queue, objects, clock, ids = FakeState(), FakeQueue(), FakeObjects(), Clock(), Ids()

    def controller(stages=None) -> svc.Controller:
        return svc.Controller(state, queue, objects, CLIENT, BUCKET, clock, ids, stages or {})

    agent = FakeAgent(queue, objects)
    return dataclasses.make_dataclass("Env", ["state", "queue", "objects", "clock", "ids", "controller", "agent"])(
        state, queue, objects, clock, ids, controller, agent)


def run_of(env) -> Run:
    return env.state.runs[env.state.active]


def bootstrap(env, ctl=None) -> svc.Controller:
    """start-run and let the fake agent answer the four bootstrap commands."""
    ctl = ctl or env.controller()
    ctl.start_run(None)
    env.agent.answer()
    ctl.tick()
    return ctl


# ---- start-run ----------------------------------------------------------------------------------------------------------------

def test_start_run_sends_bootstrap_commands(env):
    seen_in_state: list[bool] = []
    send = env.queue.send

    def checked_send(command):  # persist before send: the command id is already in the stored run
        seen_in_state.append(command.command_id in env.state.runs[command.run_id].bootstrap)
        send(command)

    env.queue.send = checked_send
    run = env.controller().start_run(None)
    assert run.run_id == "R20261123120000"
    assert env.state.active == run.run_id
    stored = env.state.runs[run.run_id]
    assert (stored.status, stored.phase, stored.version, stored.manifest_sha256) == ("planning", "migration", 0, None)
    assert stored.last_result_at == START and stored.bootstrap_sent_at == START
    assert [c.kind for c in env.queue.sent] == ["ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark"]
    assert {c.command_id: c.kind for c in env.queue.sent} == stored.bootstrap
    assert stored.bootstrap_attempts == {k: 1 for k in ("ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark")}
    assert all(c.params == {} and c.run_id == run.run_id for c in env.queue.sent)
    assert seen_in_state == [True] * 4


def test_start_run_records_manifest_and_rejects_bad_one(env):
    run = env.controller().start_run("ab" * 32)
    assert env.state.runs[run.run_id].manifest_sha256 == "ab" * 32
    env.state.active = None
    with pytest.raises(svc.ControllerError) as err:
        env.controller().start_run("not-a-sha")
    assert err.value.code == "BAD_MANIFEST_SHA256"


def test_start_run_refuses_while_active_run_owns_agent(env):
    env.controller().start_run(None)
    env.clock.t += 5
    with pytest.raises(svc.ControllerError) as err:
        env.controller().start_run(None)
    assert err.value.code == "RUN_ACTIVE"
    assert len(env.state.runs) == 1 and len(env.queue.sent) == 4


@pytest.mark.parametrize("status", ["delivered", "empty", "failed", "awaiting_approval"])
def test_start_run_allowed_after_terminal_run(env, status):
    first = env.controller().start_run(None)
    env.state.runs[first.run_id] = dataclasses.replace(env.state.runs[first.run_id], status=status)
    env.clock.t += 60
    second = env.controller().start_run(None)
    assert env.state.active == second.run_id != first.run_id


def test_start_run_send_failure_is_repaired_by_same_id_resend(env):
    env.queue.fail_send = True
    with pytest.raises(ConnectionError):
        env.controller().start_run(None)
    stored = run_of(env)
    assert len(stored.bootstrap) == 4 and env.queue.sent == []
    env.queue.fail_send = False
    ctl = env.controller()                       # restarted service
    ctl.tick()
    assert env.queue.sent == []                  # not yet due
    env.clock.t += planner.RESEND_AFTER_S + 1
    ctl.tick()
    assert {c.command_id: c.kind for c in env.queue.sent} == stored.bootstrap   # same ids: the agent journal dedupes
    assert run_of(env).bootstrap_sent_at == env.clock.t


# ---- bootstrap results --------------------------------------------------------------------------------------------------------

def test_bootstrap_results_move_run_to_extracting_with_pending_marks(env):
    bootstrap(env)
    run = run_of(env)
    assert run.status == "extracting"
    assert run.bootstrap == {} and set(run.bootstrap_done) == {"ping", "list_patients", "snapshot_pm", "snapshot_ehr_mark"}
    assert run.pending_marks == {"pm": run.run_id, "ehr": WATERMARK}
    assert env.state.marks == {}                 # marks move only when the run's load completes
    assert env.queue.in_flight == [] and len(env.queue.deleted) == 4


def test_list_patients_sets_patient_states_and_plans_all_listed_patients(env):
    bootstrap(env)
    statuses = {pid: p.status for pid, p in env.state.patients.items()}
    assert statuses == {900001: "pending", 900002: "pending", 900003: "excluded", 900004: "excluded"}
    second = env.state.patients[900002]
    assert second.pm_patient_id == "PMX900002" and second.last_run_id == run_of(env).run_id
    batches = env.state.batches(run_of(env).run_id)
    assert [b.patient_profile_ids for b in batches] == [(900001, 900002, 900003, 900004)]
    assert set(batches[0].steps) == {"pm", "ehr"}


def test_batches_get_attachments_step_when_manifest_given(env):
    ctl = env.controller()
    ctl.start_run("cd" * 32)
    env.agent.answer()
    ctl.tick()
    assert set(env.state.batches(run_of(env).run_id)[0].steps) == {"pm", "ehr", "attachments"}


def test_list_patients_plans_batches_exactly_once_across_crash(env):
    ctl = env.controller()
    ctl.start_run(None)
    cmd = next(c for c in env.queue.sent if c.kind == "list_patients")
    env.agent.answered.add(cmd.command_id)
    env.queue.push(encode(env.agent.result(cmd)))
    env.state.crash_on.add("put_run")            # killed after the batches were written, before the run was
    with pytest.raises(RuntimeError):
        ctl.tick()
    run_id = env.state.active
    assert env.state.batch_puts == 1 and len(env.queue.in_flight) == 1
    env.queue.requeue()
    ctl = env.controller()                       # restarted service sees the same result again
    ctl.tick()
    assert env.state.batch_puts == 1 and len(env.state.batches(run_id)) == 1
    assert run_of(env).bootstrap_done == ("list_patients",) and env.queue.in_flight == []
    env.agent.answer()
    ctl.tick()
    assert run_of(env).status == "extracting"


def test_bootstrap_failure_retried_with_new_id_then_fails_run(env):
    env.agent.fail = {"ping": "QUERY_FAILED"}
    ctl = env.controller()
    ctl.start_run(None)
    for _ in range(planner.MAX_ATTEMPTS):
        env.agent.answer()
        ctl.tick()
    pings = [c.command_id for c in env.queue.sent if c.kind == "ping"]
    assert len(pings) == planner.MAX_ATTEMPTS and len(set(pings)) == planner.MAX_ATTEMPTS
    assert run_of(env).status == "failed"
    assert env.queue.in_flight == [] and env.queue.inbox == []


def test_bootstrap_retry_persisted_before_send(env):
    env.agent.fail = {"snapshot_pm": "QUERY_FAILED"}
    ctl = env.controller()
    ctl.start_run(None)
    env.agent.answer()
    env.queue.fail_send = True
    with pytest.raises(ConnectionError):
        ctl.tick()
    retried = [cid for cid, kind in run_of(env).bootstrap.items() if kind == "snapshot_pm"]
    assert len(retried) == 1 and run_of(env).bootstrap_attempts["snapshot_pm"] == 2
    assert retried[0] not in {c.command_id for c in env.queue.sent}


def test_bad_ehr_watermark_is_a_bootstrap_failure(env):
    ctl = env.controller()
    ctl.start_run(None)
    cmd = next(c for c in env.queue.sent if c.kind == "snapshot_ehr_mark")
    env.queue.push(encode(Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {}, data={"ehr_watermark": "yesterday"},
                                 finished_at="2026-11-23T12:00:05Z")))
    ctl.tick()
    run = run_of(env)
    assert "ehr" not in run.pending_marks and run.bootstrap_attempts["snapshot_ehr_mark"] == 2
    assert [c.kind for c in env.queue.sent].count("snapshot_ehr_mark") == 2


def test_unverified_bootstrap_artifact_is_retried(env):
    ctl = env.controller()
    ctl.start_run(None)
    cmd = next(c for c in env.queue.sent if c.kind == "snapshot_pm")
    missing = Artifact(keys.snapshot_key(CLIENT, cmd.run_id, "patient"), "0" * 64, 10, 1)
    env.queue.push(encode(Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {}, (missing,), finished_at="x")))
    ctl.tick()
    assert "pm" not in run_of(env).pending_marks and run_of(env).bootstrap_attempts["snapshot_pm"] == 2


def test_bad_or_foreign_result_message_deleted_without_state_change(env):
    ctl = env.controller()
    ctl.start_run(None)
    before = run_of(env)
    bad = env.queue.push("{not json")
    foreign = env.queue.push(encode(Result("c0001", "R20200101000000", "ping", "ok", {}, finished_at="x")))
    ctl.tick()
    assert run_of(env) == before
    assert env.queue.deleted == [bad, foreign]


def test_stale_state_on_persist_keeps_message_for_redelivery(env):
    ctl = env.controller()
    ctl.start_run(None)
    env.agent.answer()
    before = run_of(env)
    env.state.stale_on.add("put_run")            # another writer got in on the first result
    ctl.tick()
    assert len(env.queue.in_flight) == 1         # that message was not deleted
    assert len(env.queue.deleted) == 3
    env.queue.requeue()
    ctl.tick()
    assert run_of(env).status == "extracting" and run_of(env).version > before.version
    assert env.queue.in_flight == []


# ---- parse_patients -----------------------------------------------------------------------------------------------------------

def test_parse_patients():
    rows = svc.parse_patients(patients_csv_gz())
    assert rows[0] == svc.PatientRow(900001, "PMX900001", True)
    assert rows[2] == svc.PatientRow(900003, "", False)
    assert svc.parse_patients(patients_csv_gz(rows=())) == []


@pytest.mark.parametrize("data,code", [
    (b"plain text", "BAD_GZIP"),
    (patients_csv_gz(header=("patient_profile_id", "patient_id")), "BAD_HEADER"),
    (gzip.compress(b""), "BAD_HEADER"),
    (patients_csv_gz(rows=[("x1", "PMX1", 1)]), "BAD_ROW"),
    (patients_csv_gz(rows=[("-1", "PMX1", 1)]), "BAD_ROW"),
    (patients_csv_gz(rows=[("1", "PMX1", "yes")]), "BAD_ROW"),
    (patients_csv_gz(rows=[("1", "PMX1")]), "BAD_ROW"),
    (patients_csv_gz(rows=[("1", "PMX1", 1), ("1", "PMX2", 1)]), "DUPLICATE_ID"),
    (gzip.compress(b"\xff\xfe"), "BAD_GZIP"),
])
def test_parse_patients_rejects(data, code):
    with pytest.raises(svc.PatientListError) as err:
        svc.parse_patients(data)
    assert err.value.code == code
    assert "PMX" not in str(err.value)


# ---- extract commands and batch results ---------------------------------------------------------------------------------------

def synthetic_patients(count: int) -> list[tuple[int, str, int]]:
    return [(800000 + i, f"PMX{800000 + i}", 1) for i in range(count)]


def test_extract_commands_sent_after_bootstrap(env):
    bootstrap(env)
    batch = env.state.batches(run_of(env).run_id)[0]
    extracts = [c for c in env.queue.sent if c.kind.startswith("extract_")]
    assert sorted(c.kind for c in extracts) == ["extract_ehr", "extract_pm"]
    assert batch.steps == {"pm": "sent", "ehr": "sent"}
    assert {c.command_id for c in extracts} == set(batch.command_ids.values())
    ehr = next(c for c in extracts if c.kind == "extract_ehr")
    assert ehr.params == {"batch_id": "B0001", "pm_patient_ids": ["PMX900001", "PMX900002", "PMX900004"]}


def test_extract_commands_persisted_before_send_and_resent_after_restart(env):
    ctl = env.controller()
    ctl.start_run(None)
    env.agent.answer()
    env.queue.fail_send = True                   # the bootstrap results are applied, the extract sends fail
    with pytest.raises(ConnectionError):
        ctl.tick()
    batch = env.state.batches(run_of(env).run_id)[0]
    assert batch.steps == {"pm": "sent", "ehr": "sent"} and not any(c.kind.startswith("extract_") for c in env.queue.sent)
    env.queue.fail_send = False
    env.clock.t += planner.RESEND_AFTER_S + 1
    env.controller().tick()                      # restarted: the patient list is re-read from the object store
    extracts = {c.command_id: c for c in env.queue.sent if c.kind.startswith("extract_")}
    assert set(extracts) == set(batch.command_ids.values())
    ehr = next(c for c in extracts.values() if c.kind == "extract_ehr")
    assert ehr.params["pm_patient_ids"] == ["PMX900001", "PMX900002", "PMX900004"]


def test_batch_results_verify_steps_and_run_reaches_loading(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    run = run_of(env)
    assert env.state.batches(run.run_id)[0].steps == {"pm": "verified", "ehr": "verified"}
    assert run.status == "loading" and run.last_result_at == env.clock.t


def test_failed_step_fails_run(env):
    env.agent.fail = {"extract_ehr": "BAD_PARAMS"}
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()
    assert run_of(env).status == "failed"


def test_stale_batch_when_sending_skips_its_commands_until_next_tick(env):
    ctl = env.controller()
    ctl.start_run(None)
    ping = next(c for c in env.queue.sent if c.kind == "ping")
    env.agent.answered.add(ping.command_id)
    env.agent.answer()
    ctl.tick()                                   # three bootstrap kinds done, batch B0001 planned
    env.agent.answered.discard(ping.command_id)
    env.agent.answer()
    env.state.stale_on.add("put_batch")          # the extract-step write of B0001 loses to another writer
    assert ctl.tick() is None
    assert run_of(env).status == "extracting"
    assert not any(c.kind.startswith("extract_") for c in env.queue.sent)
    ctl.tick()
    assert sum(c.kind.startswith("extract_") for c in env.queue.sent) == 2


def test_end_to_end_in_memory_run(env):
    env.agent.patients = synthetic_patients(1300)    # 3 batches of up to 500
    ctl = env.controller()
    ctl.start_run(None)
    for _ in range(10):
        env.agent.answer()
        ctl.tick()
        if run_of(env).status != "extracting":
            break
    run = run_of(env)
    batches = env.state.batches(run.run_id)
    assert run.status == "loading"
    assert len(batches) == 3 and all(s == "verified" for b in batches for s in b.steps.values())
    assert run.pending_marks == {"pm": run.run_id, "ehr": WATERMARK} and env.state.marks == {}
    assert env.queue.inbox == [] and env.queue.in_flight == []
    assert len([c for c in env.queue.sent if c.kind.startswith("extract_")]) == 6


# ---- stage seam ---------------------------------------------------------------------------------------------------------------

def test_stage_seam_calls_registered_stages_and_persists_their_run(env):
    calls: list[str] = []

    def loading(run: Run) -> Run:
        calls.append(run.status)
        return dataclasses.replace(run, status="building", load_id="L001")

    def building(run: Run) -> Run:
        calls.append(run.status)
        return dataclasses.replace(run, status="awaiting_approval")

    ctl = bootstrap(env, env.controller({"loading": loading, "building": building}))
    env.agent.answer()
    ctl.tick()
    assert calls == ["loading"] and run_of(env).status == "building" and run_of(env).load_id == "L001"
    ctl.tick()
    assert calls == ["loading", "building"] and run_of(env).status == "awaiting_approval"


def test_without_a_stage_the_run_waits_in_loading_and_logs_once(env, caplog):
    ctl = bootstrap(env)
    env.agent.answer()
    with caplog.at_level("INFO", logger="oregon_sync.controller.service"):
        ctl.tick()
        ctl.tick()
        ctl.tick()
    assert run_of(env).status == "loading"
    assert sum("no_stage_configured" in r.getMessage() for r in caplog.records) == 1


# ---- liveness and resume ------------------------------------------------------------------------------------------------------

OLD_MARKS = {"ehr": "2026-11-01T00:00:00", "pm": "R20261101000000"}


def test_agent_silent_marks_unavailable_and_keeps_watermark(env):
    env.state.marks = dict(OLD_MARKS)
    ctl = bootstrap(env)                         # extract commands outstanding, the agent goes quiet
    sent = len(env.queue.sent)
    env.clock.t += svc.AGENT_SILENT_S
    assert ctl.tick() == 3
    run = run_of(env)
    assert run.status == "agent_unavailable"
    assert env.state.marks == OLD_MARKS           # both marks exactly as they were
    assert run.pending_marks == {"pm": run.run_id, "ehr": WATERMARK}
    assert len(env.queue.sent) == sent           # nothing sent once the agent is judged silent


def test_agent_not_silent_before_threshold(env):
    ctl = bootstrap(env)
    env.clock.t += svc.AGENT_SILENT_S - 1
    assert ctl.tick() is None
    assert run_of(env).status == "extracting"


def test_agent_silent_during_bootstrap(env):
    ctl = env.controller()
    ctl.start_run(None)
    env.clock.t += svc.AGENT_SILENT_S
    assert ctl.tick() == 3
    assert run_of(env).status == "agent_unavailable"


def test_silence_not_judged_without_outstanding_commands(env):
    ctl = bootstrap(env)
    env.agent.answer()
    ctl.tick()                                   # loading: nothing outstanding
    env.clock.t += 10 * svc.AGENT_SILENT_S
    assert ctl.tick() is None
    assert run_of(env).status == "loading"


def test_resume_from_agent_unavailable_keeps_command_ids(env):
    ctl = bootstrap(env)
    batch = env.state.batches(run_of(env).run_id)[0]
    env.clock.t += svc.AGENT_SILENT_S
    assert ctl.tick() == 3
    restarted = env.controller()
    restarted.resume()
    run = run_of(env)
    assert run.status == "extracting" and run.last_result_at == env.clock.t
    sent = len(env.queue.sent)
    assert restarted.tick() is None
    resent = env.queue.sent[sent:]
    assert {c.command_id for c in resent} == set(batch.command_ids.values())   # same ids: idempotent through the journal
    env.agent.answer()
    restarted.tick()
    assert run_of(env).status == "loading"


def test_resume_during_bootstrap_goes_back_to_planning(env):
    ctl = env.controller()
    ctl.start_run(None)
    ids = dict(run_of(env).bootstrap)
    env.clock.t += svc.AGENT_SILENT_S
    assert ctl.tick() == 3
    restarted = env.controller()
    restarted.resume()
    assert run_of(env).status == "planning"
    restarted.tick()
    assert {c.command_id: c.kind for c in env.queue.sent[4:]} == ids


def test_resume_leaves_other_runs_alone(env):
    ctl = bootstrap(env)
    before = run_of(env)
    ctl.resume()
    assert run_of(env) == before


# ---- run_forever --------------------------------------------------------------------------------------------------------------

def test_run_forever_returns_3_when_agent_silent(env):
    ctl = bootstrap(env)
    env.clock.t += svc.AGENT_SILENT_S
    assert ctl.run_forever(lambda: False) == 3


def test_run_forever_stops_on_request(env):
    ctl = env.controller()
    stops = iter([False, False, True])
    assert ctl.run_forever(lambda: next(stops)) == 0
    assert env.queue.receives == 2


def test_run_forever_resumes_first(env):
    ctl = bootstrap(env)
    env.clock.t += svc.AGENT_SILENT_S
    ctl.tick()
    assert env.controller().run_forever(lambda: True) == 0
    assert run_of(env).status == "extracting"


def test_run_forever_logs_class_name_and_returns_1(env, caplog):
    def broken(max_messages, wait_s):
        raise ValueError("PMX900001 leaked text")

    env.queue.receive = broken
    with caplog.at_level("INFO", logger="oregon_sync.controller.service"):
        assert env.controller().run_forever(lambda: False) == 1
    text = caplog.text
    assert "ValueError" in text and "PMX" not in text


# ---- marks --------------------------------------------------------------------------------------------------------------------

def test_commit_marks_writes_pending_marks(env):
    ctl = bootstrap(env)
    ctl.commit_marks(run_of(env))
    assert env.state.marks == {"pm": run_of(env).run_id, "ehr": WATERMARK}
    ctl.commit_marks(run_of(env))                # idempotent
    assert env.state.marks == {"pm": run_of(env).run_id, "ehr": WATERMARK}


def test_commit_marks_never_moves_ehr_watermark_backwards(env):
    later = "2026-12-01T00:00:00"
    env.state.marks = {"ehr": later, "pm": "R20261101000000"}
    ctl = bootstrap(env)
    ctl.commit_marks(run_of(env))
    assert env.state.marks == {"ehr": later, "pm": run_of(env).run_id}


# ---- status -------------------------------------------------------------------------------------------------------------------

def test_status_reports_counts_of_active_run(env):
    env.state.marks = dict(OLD_MARKS)
    ctl = bootstrap(env)
    lines = ctl.status(None)
    text = "\n".join(lines)
    assert lines[0] == "run=R20261123120000 phase=migration status=extracting started_at=2026-11-23T12:00:00Z"
    assert "batches=1" in text and "step=pm sent=1" in text and "step=ehr sent=1" in text
    assert "outstanding_commands=2 bootstrap_outstanding=0" in text
    assert "bootstrap_done=list_patients,ping,snapshot_ehr_mark,snapshot_pm" in text
    assert f"mark_pm={OLD_MARKS['pm']} mark_ehr={OLD_MARKS['ehr']} pending_marks=ehr,pm" in text
    assert "9000" not in text and "PMX" not in text   # no patient ids


def test_status_of_named_and_missing_runs(env):
    ctl = bootstrap(env)
    assert ctl.status("R20261123120000")[0].startswith("run=R20261123120000 ")
    with pytest.raises(svc.ControllerError) as err:
        ctl.status("R19990101000000")
    assert err.value.code == "NO_RUN"
    env.state.active = None
    assert ctl.status(None)[0] == "run=none"


# ---- approve-load -------------------------------------------------------------------------------------------------------------

def awaiting(env, load_id: str, status: str = "awaiting_approval") -> None:
    env.state.loads[load_id] = Load(load_id, status, {"patients.csv": 2}, None, None, 4)


def test_approve_load_copies_only_that_load(env):
    for load_id in ("L001", "L002"):
        awaiting(env, load_id)
        for name in ("patients.csv", "sub/encounters.csv"):
            env.objects.put(f"{CLIENT}/athena-loads/{load_id}/{name}", f"synthetic {load_id} {name}".encode())
    env.objects.put(f"{CLIENT}/athena-loads/L001/approved/patients.csv", b"earlier partial copy")
    copied = env.controller().approve_load("L001", "Ops Reviewer")
    assert copied == 2
    assert env.objects.copies == [
        (f"{CLIENT}/athena-loads/L001/patients.csv", f"{CLIENT}/athena-loads/L001/approved/patients.csv"),
        (f"{CLIENT}/athena-loads/L001/sub/encounters.csv", f"{CLIENT}/athena-loads/L001/approved/sub/encounters.csv"),
    ]
    assert not any(k.startswith(f"{CLIENT}/athena-loads/L002/approved/") for k in env.objects.data)
    load = env.state.loads["L001"]
    assert (load.status, load.approved_by, load.approved_at, load.version) == (
        "approved", "Ops Reviewer", "2026-11-23T12:00:00Z", 5)
    assert env.state.loads["L002"].status == "awaiting_approval"


@pytest.mark.parametrize("load_id,by,status,code", [
    ("L001", "Ops Reviewer", "building", "NOT_AWAITING_APPROVAL"),
    ("L001", "Ops Reviewer", "approved", "NOT_AWAITING_APPROVAL"),
    ("L009", "Ops Reviewer", None, "NO_LOAD"),
    ("L001", "x" * 65, "awaiting_approval", "BAD_APPROVER"),
    ("L001", "", "awaiting_approval", "BAD_APPROVER"),
    ("L001", "name; rm -rf", "awaiting_approval", "BAD_APPROVER"),
    ("../L001", "Ops Reviewer", "awaiting_approval", "BAD_LOAD_ID"),
])
def test_approve_load_refusals_change_nothing(env, load_id, by, status, code):
    if status is not None:
        awaiting(env, "L001", status)
    env.objects.put(f"{CLIENT}/athena-loads/L001/patients.csv", b"synthetic")
    before = dict(env.state.loads)
    with pytest.raises(svc.ControllerError) as err:
        env.controller().approve_load(load_id, by)
    assert err.value.code == code
    assert env.objects.copies == [] and env.state.loads == before


def test_approve_load_with_no_files_is_refused(env):
    awaiting(env, "L001")
    with pytest.raises(svc.ControllerError) as err:
        env.controller().approve_load("L001", "Ops Reviewer")
    assert err.value.code == "EMPTY_LOAD"


def test_approve_load_status_changes_only_after_every_copy(env):
    awaiting(env, "L001")
    for name in ("a.csv", "b.csv"):
        env.objects.put(f"{CLIENT}/athena-loads/L001/{name}", b"synthetic")
    real_copy = env.objects.copy

    def flaky_copy(source_key, dest_key):
        if source_key.endswith("b.csv") and not flaky_copy.failed:
            flaky_copy.failed = True
            raise ConnectionError("network")
        real_copy(source_key, dest_key)

    flaky_copy.failed = False
    env.objects.copy = flaky_copy
    with pytest.raises(ConnectionError):
        env.controller().approve_load("L001", "Ops Reviewer")
    assert env.state.loads["L001"].status == "awaiting_approval"
    assert env.controller().approve_load("L001", "Ops Reviewer") == 2      # the retry is safe
    assert env.state.loads["L001"].status == "approved"
