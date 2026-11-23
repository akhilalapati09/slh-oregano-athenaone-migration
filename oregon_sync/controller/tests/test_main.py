"""Unit tests for oregon_sync/controller/main.py: environment loading, the sub-commands and the boto3 adapters. The controller is
wired to the in-memory fakes of tests/fakes.py; boto3 clients are stubbed (botocore Stubber) or built but never called.
Synthetic values only.
   py -m pytest oregon_sync/controller/tests/test_main.py -q"""
from __future__ import annotations

import dataclasses
import io
import logging

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from oregon_sync.common.protocol import Command, encode
from oregon_sync.controller import main as m
from oregon_sync.controller import service as svc
from oregon_sync.controller.items import Load, Run
from oregon_sync.controller.operator import Operator
from oregon_sync.controller.tests.fakes import (
    BUCKET, CLIENT, Clock, FakeAgent, FakeObjects, FakeQueue, FakeState, Ids, patients_csv_gz,
)

ENV = {
    "SYNC_CLIENT": CLIENT, "SYNC_BUCKET": BUCKET, "SYNC_COMMAND_QUEUE_URL": "https://sqs.example/1/commands",
    "SYNC_RESULT_QUEUE_URL": "https://sqs.example/1/results", "SYNC_STATE_TABLE": "acme-sync-state", "AWS_REGION": "us-east-1",
    "SYNC_BOX_INSTANCE_ID": "i-0123456789abcdef0",
}


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    yield
    for handler in [h for h in root.handlers if h not in before]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(level)


@pytest.fixture
def fakes():
    state, queue, objects = FakeState(), FakeQueue(), FakeObjects()
    clock = Clock()
    controller = svc.Controller(state, queue, objects, CLIENT, BUCKET, clock, Ids(), {})
    operator = Operator(state, objects, CLIENT, clock)
    return dataclasses.make_dataclass("Fakes", ["state", "queue", "objects", "clock", "controller", "operator"])(
        state, queue, objects, clock, controller, operator)


def cli(fakes, *argv):
    return m.main(list(argv), environ=ENV, wire=lambda settings: m.App(fakes.controller, fakes.operator))


# ---- environment --------------------------------------------------------------------------------------------------------------

def test_load_env_reads_task_definition_names():
    s = m.load_env(ENV)
    assert (s.client, s.bucket, s.state_table, s.region) == (CLIENT, BUCKET, "acme-sync-state", "us-east-1")
    assert (s.command_queue_url, s.result_queue_url) == (ENV["SYNC_COMMAND_QUEUE_URL"], ENV["SYNC_RESULT_QUEUE_URL"])
    assert s.box_instance_id == "i-0123456789abcdef0"


@pytest.mark.parametrize("name", sorted(ENV))
@pytest.mark.parametrize("value", [None, "  "])
def test_load_env_missing_or_blank_names_the_variable_only(name, value):
    environ = {k: v for k, v in ENV.items() if k != name} | ({name: value} if value is not None else {})
    with pytest.raises(m.SettingsError) as err:
        m.load_env(environ)
    assert err.value.variable == name
    assert all(v not in str(err.value) for k, v in ENV.items() if k != name)


def test_missing_environment_exits_2_with_one_line(capsys):
    environ = {k: v for k, v in ENV.items() if k != "SYNC_BUCKET"}
    assert m.main(["status"], environ=environ, wire=lambda s: pytest.fail("must not wire")) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert err == ["Controller not started: missing environment variable SYNC_BUCKET"]


# ---- sub-commands -------------------------------------------------------------------------------------------------------------

def test_help_lists_the_sub_commands(capsys):
    with pytest.raises(SystemExit) as exit_info:
        m.main(["--help"])
    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    assert all(name in out for name in ("start-run", "run", "status", "etl-done", "approve-load", "reject-load", "resume",
                                        "fail-run"))


def test_start_run_prints_run_id(fakes, capsys):
    assert cli(fakes, "start-run", "--phase", "migration", "--manifest-sha256", "ef" * 32) == 0
    assert capsys.readouterr().out.strip() == "started run=R20261123120000 phase=migration"
    assert fakes.state.runs["R20261123120000"].manifest_sha256 == "ef" * 32
    assert len(fakes.queue.sent) == 4


def test_start_run_refused_while_active_exits_2_one_line(fakes, capsys):
    cli(fakes, "start-run", "--phase", "migration")
    capsys.readouterr()
    assert cli(fakes, "start-run", "--phase", "migration") == 2
    captured = capsys.readouterr()
    assert captured.err.strip().splitlines() == ["start-run refused: RUN_ACTIVE"] and captured.out == ""


def test_start_run_refused_after_migration_done_exits_2_one_line(fakes, capsys):
    fakes.state.marks["migration_done"] = "R20261101000000"
    assert cli(fakes, "start-run", "--phase", "migration") == 2
    assert capsys.readouterr().err.strip().splitlines() == ["start-run refused: MIGRATION_DONE"]


def test_start_run_delta_needs_an_approved_migration(fakes, capsys):
    assert cli(fakes, "start-run", "--phase", "delta") == 2
    assert capsys.readouterr().err.strip().splitlines() == ["start-run refused: NO_MIGRATION"]
    fakes.state.marks.update({"migration_done": "R20261101000000", "ehr": "2026-11-01T00:00:00"})
    assert cli(fakes, "start-run", "--phase", "delta") == 0
    assert capsys.readouterr().out.strip() == "started run=R20261123120000 phase=delta"
    assert [c.kind for c in fakes.queue.sent] == ["ping", "list_patients", "snapshot_pm", "changed_ehr"]


def test_status_prints_counts_only(fakes, capsys):
    agent = FakeAgent(fakes.queue, fakes.objects)
    fakes.controller.start_run(None)
    agent.answer()
    fakes.controller.tick()
    capsys.readouterr()
    assert cli(fakes, "status") == 0
    out = capsys.readouterr().out
    assert out.startswith("run=R20261123120000 phase=migration status=extracting")
    assert "batches=1" in out and "outstanding_commands=2" in out and "step=pm sent=1" in out
    assert "9000" not in out and "PMX" not in out    # neither profile ids nor PM PatientIds
    assert patients_csv_gz() not in out.encode()


def test_status_of_unknown_run_exits_2(fakes, capsys):
    assert cli(fakes, "status", "--run", "R19990101000000") == 2
    assert capsys.readouterr().err.strip() == "status refused: NO_RUN"


def test_approve_load_cli(fakes, capsys):
    fakes.state.loads["L003"] = Load("L003", "awaiting_approval", {"patients.csv": 1}, None, None, 0, balanced=False)
    fakes.objects.put(f"{CLIENT}/athena-loads/L003/patients.csv", b"synthetic")
    assert cli(fakes, "approve-load", "L003", "--by", "Ops Reviewer") == 2
    assert capsys.readouterr().err.strip() == "approve-load refused: LOAD_UNBALANCED"
    assert cli(fakes, "approve-load", "L003", "--by", "Ops Reviewer", "--allow-unbalanced") == 0
    assert capsys.readouterr().out.strip() == "approved load=L003 files=1"
    assert cli(fakes, "approve-load", "L003", "--by", "Ops Reviewer") == 0          # repeatable: finishes the steps
    assert capsys.readouterr().out.strip() == "approved load=L003 files=1"


def test_etl_done_cli(fakes, capsys):
    fakes.state.runs["R20261123120000"] = Run("R20261123120000", "migration", "building", None, "2026-11-23T12:00:00Z", 2)
    fakes.state.active = "R20261123120000"
    assert cli(fakes, "etl-done", "--etl-run", "7") == 2
    assert capsys.readouterr().err.strip() == "etl-done refused: ETL_EXPORT_MISSING"
    fakes.objects.put(f"{CLIENT}/extracts/run_7/demographicsmatch.csv", b"synthetic")
    assert cli(fakes, "etl-done", "--etl-run", "7", "--run", "R20261123120000") == 0
    assert capsys.readouterr().out.strip() == "etl-done run=R20261123120000 etl_run=7"
    assert fakes.state.runs["R20261123120000"].etl_run == 7
    assert cli(fakes, "etl-done", "--etl-run", "0") == 2
    assert capsys.readouterr().err.strip() == "etl-done refused: BAD_ETL_RUN"


def test_a_refusal_with_a_detail_prints_it(fakes, capsys):
    fakes.state.loads["L005"] = Load("L005", "awaiting_approval", {"gone.csv": 1}, None, None, 0, balanced=True)
    assert cli(fakes, "approve-load", "L005", "--by", "Ops Reviewer") == 2
    assert capsys.readouterr().err.strip() == "approve-load refused: LOAD_FILE_MISSING gone.csv"


def test_reject_load_cli(fakes, capsys):
    fakes.state.runs["R20261123120000"] = Run("R20261123120000", "migration", "awaiting_approval", "L004",
                                              "2026-11-23T12:00:00Z", 3)
    fakes.state.loads["L004"] = Load("L004", "awaiting_approval", {"patients.csv": 1}, None, None, 0, "R20261123120000")
    assert cli(fakes, "reject-load", "L004", "--by", "Ops Reviewer", "--reason", "WRONG_ETL_RUN") == 0
    assert capsys.readouterr().out.strip() == "rejected load=L004 run=R20261123120000 reason=WRONG_ETL_RUN"
    assert fakes.state.runs["R20261123120000"].failed_in == "approval"
    assert cli(fakes, "reject-load", "L004", "--by", "Ops Reviewer", "--reason", "not a code") == 2
    assert capsys.readouterr().err.strip() == "reject-load refused: BAD_REASON"


def test_resume_and_fail_run_cli(fakes, capsys):
    agent = FakeAgent(fakes.queue, fakes.objects)
    fakes.controller.start_run(None)
    agent.answer()
    fakes.controller.tick()
    capsys.readouterr()
    assert cli(fakes, "resume") == 2
    assert capsys.readouterr().err.strip() == "resume refused: NOT_AGENT_UNAVAILABLE"
    fakes.clock.t += svc.AGENT_SILENT_S
    assert fakes.controller.tick() == 3
    assert cli(fakes, "resume", "--run", "R20261123120000") == 0
    assert capsys.readouterr().out.strip() == "resumed run=R20261123120000 status=extracting"
    assert cli(fakes, "fail-run", "--reason", "bad reason") == 2
    assert capsys.readouterr().err.strip() == "fail-run refused: BAD_REASON"
    assert cli(fakes, "fail-run", "--reason", "POISON_EHR_BATCH") == 0
    assert capsys.readouterr().out.strip() == "failed run=R20261123120000 reason=POISON_EHR_BATCH"
    assert fakes.state.runs["R20261123120000"].status == "failed"


def test_run_returns_the_loop_exit_code(fakes):
    fakes.controller.run_forever = lambda stop: 3
    assert cli(fakes, "run") == 3


def test_unexpected_error_exits_1_with_class_name_only(fakes, capsys):
    def broken(run_id):
        raise ValueError("PMX900001 leaked text")

    fakes.operator.status = broken
    assert cli(fakes, "status") == 1
    captured = capsys.readouterr()
    assert "ValueError" in captured.err and "PMX" not in captured.err + captured.out


def test_wiring_failure_exits_2_with_class_name_only(capsys):
    def wire(settings):
        raise ImportError("secret-ish detail")

    assert m.main(["status"], environ=ENV, wire=wire) == 2
    err = capsys.readouterr().err
    assert "ImportError" in err and "secret-ish" not in err


# ---- adapters -----------------------------------------------------------------------------------------------------------------

class FakeSqs:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def send_message(self, **kw):
        self.calls.append(("send", kw))

    def receive_message(self, **kw):
        self.calls.append(("receive", kw))
        return {"Messages": [{"Body": "b1", "ReceiptHandle": "rh1"}]}

    def delete_message(self, **kw):
        self.calls.append(("delete", kw))


def test_sqs_queue_sends_commands_and_reads_results():
    sqs = FakeSqs()
    queue = m.SqsQueue(sqs, ENV["SYNC_COMMAND_QUEUE_URL"], ENV["SYNC_RESULT_QUEUE_URL"])
    command = Command("c1", "R1", "ping", {}, "2026-11-23T12:00:00Z")
    queue.send(command)
    assert queue.receive(10, 20) == [svc.Message("b1", "rh1")]
    queue.delete("rh1")
    assert sqs.calls == [
        ("send", {"QueueUrl": ENV["SYNC_COMMAND_QUEUE_URL"], "MessageBody": encode(command)}),
        ("receive", {"QueueUrl": ENV["SYNC_RESULT_QUEUE_URL"], "MaxNumberOfMessages": 10, "WaitTimeSeconds": 20}),
        ("delete", {"QueueUrl": ENV["SYNC_RESULT_QUEUE_URL"], "ReceiptHandle": "rh1"}),
    ]


@pytest.fixture
def s3():
    client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
    with Stubber(client) as stub:
        yield client, stub
        stub.assert_no_pending_responses()


def test_s3_objects_read_list_copy_head(s3):
    client, stub = s3
    data = b"synthetic body"
    stub.add_response("get_object", {"Body": StreamingBody(io.BytesIO(data), len(data))}, {"Bucket": BUCKET, "Key": "a/k1"})
    stub.add_response("list_objects_v2", {"Contents": [{"Key": "a/k1"}], "IsTruncated": True, "NextContinuationToken": "t"},
                      {"Bucket": BUCKET, "Prefix": "a/"})
    stub.add_response("list_objects_v2", {"Contents": [{"Key": "a/k2"}], "IsTruncated": False},
                      {"Bucket": BUCKET, "Prefix": "a/", "ContinuationToken": "t"})
    stub.add_response("list_objects_v2", {"IsTruncated": False}, {"Bucket": BUCKET, "Prefix": "b/"})
    stub.add_response("copy_object", {},
                      {"Bucket": BUCKET, "Key": "a/approved/k1", "CopySource": {"Bucket": BUCKET, "Key": "a/k1"}})
    stub.add_response("head_object", {"ContentLength": 3}, {"Bucket": BUCKET, "Key": "a/k1", "ChecksumMode": "ENABLED"})
    objects = m.S3Objects(client, BUCKET)
    assert objects.read("a/k1") == data
    assert objects.keys("a/") == ["a/k1", "a/k2"]
    assert objects.keys("b/") == []
    objects.copy("a/k1", "a/approved/k1")
    assert objects.head_object(Bucket=BUCKET, Key="a/k1", ChecksumMode="ENABLED")["ContentLength"] == 3


def test_s3_objects_download_streams_to_a_file_and_upload_puts_from_a_file(s3, tmp_path):
    client, stub = s3
    data = b"synthetic,header\r\nTESTPATIENT,01/15/1970\r\n" * 1000
    stub.add_response("get_object", {"Body": StreamingBody(io.BytesIO(data), len(data))}, {"Bucket": BUCKET, "Key": "a/x.csv"})
    stub.add_response("put_object", {}, {"Bucket": BUCKET, "Key": "a/athena-loads/L001/x.csv", "Body": ANY})
    objects = m.S3Objects(client, BUCKET)
    local = tmp_path / "x.csv"
    objects.download("a/x.csv", local)
    assert local.read_bytes() == data
    objects.upload(local, "a/athena-loads/L001/x.csv")


def test_build_app_uses_timeouts_and_region_and_registers_the_stages():
    app = m.build_app(m.load_env(ENV))
    ctl = app.controller
    assert set(ctl._stages) == {"loading", "building"}
    ctx = ctl._stages["loading"]._ctx
    assert ctl._stages["building"]._ctx is ctx and (ctx.client, ctx.bucket) == (CLIENT, BUCKET)
    assert ctx.state is ctl._state and ctx.objects is ctl._objects
    box = ctx.box
    assert (box._iid, box.bucket, box.stage_db) == ("i-0123456789abcdef0", BUCKET, "oregano_stage")
    clients = [ctl._queue._sqs, ctl._objects._s3, ctl._state._ddb, box._ssm, box._ec2]
    assert app.operator._state is ctl._state and app.operator._objects is ctl._objects
    for client in clients:
        config = client.meta.config
        assert (config.connect_timeout, config.read_timeout) == (10, 60)
        assert config.retries == {"mode": "standard", "total_max_attempts": 3}
        assert client.meta.region_name == "us-east-1"
    assert [c.meta.service_model.service_name for c in clients] == ["sqs", "s3", "dynamodb", "ssm", "ec2"]


def test_a_bad_box_instance_id_is_a_wiring_failure(capsys):
    assert m.main(["status"], environ=ENV | {"SYNC_BOX_INSTANCE_ID": "not-an-instance"}) == 2
    assert "controller_not_wired code=BoxError" in capsys.readouterr().err


def test_sync_now_cli_and_the_interval_setting(fakes, capsys):
    assert cli(fakes, "sync-now") == 2
    assert capsys.readouterr().err.strip() == "sync-now refused: NO_MIGRATION"
    fakes.state.marks["migration_done"] = "R20261101000000"
    assert cli(fakes, "sync-now") == 0
    assert capsys.readouterr().out.strip() == "sync requested pending:2026-11-23T12:00:00Z"
    assert m.load_env(ENV).sync_interval_hours == 24
    assert m.load_env(ENV | {"SYNC_INTERVAL_HOURS": "6"}).sync_interval_hours == 6
    with pytest.raises(m.SettingsError) as err:
        m.load_env(ENV | {"SYNC_INTERVAL_HOURS": "0"})
    assert err.value.variable == "SYNC_INTERVAL_HOURS"
    assert m.build_app(m.load_env(ENV | {"SYNC_INTERVAL_HOURS": "6"})).controller._schedule_hours == 6


def test_approve_load_cli_warns_about_pending_appointments(fakes, capsys):
    fakes.state.loads["L006"] = Load("L006", "awaiting_approval", {"patients.csv": 1}, None, None, 0, balanced=True,
                                     appointments_pending="composite")
    fakes.objects.put(f"{CLIENT}/athena-loads/L006/patients.csv", b"synthetic")
    assert cli(fakes, "approve-load", "L006", "--by", "Ops Reviewer") == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out == ["approved load=L006 files=1", "warning: appointments not diffed - changes pending until Appointment "
                   "Record Number 1 carries the PM appointment id"]



def test_sync_now_full_snapshot_cli(fakes, capsys):
    fakes.state.marks["migration_done"] = "R20261101000000"
    assert cli(fakes, "sync-now", "--full-snapshot") == 0
    assert capsys.readouterr().out.strip() == "sync requested pending-full:2026-11-23T12:00:00Z"


def test_pause_and_resume_schedule_cli(fakes, capsys):
    assert cli(fakes, "pause-schedule", "--by", "Ops Reviewer") == 0
    assert capsys.readouterr().out.strip() == "schedule=paused"
    assert cli(fakes, "resume-schedule", "--by", "Ops Reviewer") == 0
    assert capsys.readouterr().out.strip() == "schedule=active"
    with pytest.raises(SystemExit):
        m.main(["--help"])
    assert "sync-now is still honoured" in capsys.readouterr().out
