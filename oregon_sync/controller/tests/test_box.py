"""Unit tests for oregon_sync/controller/box.py. No AWS: SSM and EC2 are in-memory fakes, time is injected; the load script is
checked as text and its box-side program is run locally on synthetic files (headers and schema rows only).
   py -m pytest oregon_sync/controller/tests/test_box.py -q"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from oregon_sync.controller import box
from oregon_sync.controller.box import Box, BoxError

ROOT = Path(__file__).resolve().parents[3]
IID = "i-0123456789abcdef0"
BUCKET = "test-sync-bucket"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _missing() -> ClientError:
    return ClientError({"Error": {"Code": "InvocationDoesNotExist", "Message": "x"}}, "GetCommandInvocation")


class FakeSsm:
    """get_command_invocation answers from `answers` (a dict, or an exception to raise); the last answer repeats."""

    def __init__(self, answers=(), ping=("Online",)):
        self.answers = list(answers)
        self.ping = list(ping)
        self.sent: list[dict] = []
        self.polls = 0

    def send_command(self, **kwargs):
        self.sent.append(kwargs)
        return {"Command": {"CommandId": "cmd-1"}}

    def get_command_invocation(self, **kwargs):
        assert kwargs == {"CommandId": "cmd-1", "InstanceId": IID}
        self.polls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def describe_instance_information(self, **kwargs):
        assert kwargs == {"Filters": [{"Key": "InstanceIds", "Values": [IID]}]}
        status = self.ping.pop(0) if len(self.ping) > 1 else self.ping[0]
        return {"InstanceInformationList": [] if status is None else [{"InstanceId": IID, "PingStatus": status}]}


class FakeEc2:
    def __init__(self, states=("running",)):
        self.states = list(states)
        self.started: list[list[str]] = []

    def describe_instances(self, **kwargs):
        assert kwargs == {"InstanceIds": [IID]}
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"Reservations": [{"Instances": [{"InstanceId": IID, "State": {"Name": state}}]}]}

    def start_instances(self, **kwargs):
        self.started.append(kwargs["InstanceIds"])
        return {}


def _box(ssm=None, ec2=None, clock=None) -> tuple[Box, Clock]:
    clock = clock or Clock()
    return Box(ssm or FakeSsm(), ec2 or FakeEc2(), IID, BUCKET, clock=clock, sleep=clock.sleep), clock


def _status(status, out=""):
    return {"Status": status, "StandardOutputContent": out, "StandardErrorContent": "stderr is never read"}


# ---------- conventions shared with the desktop monitor ----------

def test_box_conventions_equal_the_monitors_without_importing_it():
    tree = ast.parse((ROOT / "aws" / "monitor" / "migration_monitor.py").read_text(encoding="utf-8"))
    values = {t.id: node.value for node in tree.body if isinstance(node, ast.Assign) for t in node.targets
              if isinstance(t, ast.Name) and t.id in ("SQLCMD", "SA_ENV")}
    assert ast.literal_eval(values["SQLCMD"]) == box.SQLCMD
    assert ast.literal_eval(values["SA_ENV"]) == box.SA_ENV


def test_box_module_does_not_import_the_agent_or_the_monitor():
    source = Path(box.__file__).read_text(encoding="utf-8")
    assert "oregon_sync.agent" not in source and "migration_monitor" not in source.replace(
        "aws/monitor/migration_monitor.py", "")


# ---------- run_script ----------

def test_run_script_sends_shell_document_and_returns_stdout_on_success():
    ssm = FakeSsm([_status("Pending"), _status("InProgress"), _status("Success", "@@DONE\n")])
    b, clock = _box(ssm)
    assert b.run_script("echo hi", 300, "oregon-sync test") == "@@DONE\n"
    sent, = ssm.sent
    assert sent["DocumentName"] == "AWS-RunShellScript" and sent["InstanceIds"] == [IID]
    assert sent["Parameters"] == {"commands": ["echo hi"], "executionTimeout": ["300"]}
    assert sent["Comment"] == "oregon-sync test" and sent["TimeoutSeconds"] == box.DELIVERY_TIMEOUT_S
    assert ssm.polls == 3 and clock.sleeps == [2, 4, 8]


def test_run_script_backoff_is_capped():
    ssm = FakeSsm([_status("InProgress")] * 8 + [_status("Success")])
    b, clock = _box(ssm)
    b.run_script("true", 3600, "oregon-sync test")
    assert max(clock.sleeps) == box.POLL_MAX_S and clock.sleeps[:4] == [2, 4, 8, 16]


@pytest.mark.parametrize("status, code", [("Failed", "SSM_FAILED"), ("TimedOut", "SSM_TIMEDOUT"),
                                          ("Cancelled", "SSM_CANCELLED")])
def test_run_script_terminal_failure_carries_status_and_only_a_trailing_marker(status, code):
    b, _ = _box(FakeSsm([_status(status, "gunzip ok\n@@ERROR=STAGE_SCHEMA_DRIFT TABLE=PatientProfile\n")]))
    with pytest.raises(BoxError) as info:
        b.run_script("false", 60, "oregon-sync test")
    assert (info.value.code, info.value.detail) == (code, "@@ERROR=STAGE_SCHEMA_DRIFT TABLE=PatientProfile")


@pytest.mark.parametrize("out", ["TESTPATIENT, ANN 1970-01-15\n", "@@ERROR=SQL_FAILED value 'TESTPATIENT'\n", "",
                                 "@@TABLE=Employer LANDED=1\nTESTPATIENT\n"])
def test_run_script_failure_never_carries_arbitrary_output(out):
    b, _ = _box(FakeSsm([_status("Failed", out)]))
    with pytest.raises(BoxError) as info:
        b.run_script("false", 60, "oregon-sync test")
    assert info.value.detail == "" and "TESTPATIENT" not in str(info.value)


def test_run_script_wait_is_bounded():
    ssm = FakeSsm([_status("InProgress")])
    b, clock = _box(ssm)
    start = clock.now
    with pytest.raises(BoxError) as info:
        b.run_script("sleep 9999", 120, "oregon-sync test")
    assert info.value.code == "SSM_WAIT_EXCEEDED"
    assert 120 + box.GRACE_S <= clock.now - start <= 120 + box.GRACE_S + box.POLL_MAX_S


def test_run_script_retries_invocation_not_yet_visible():
    ssm = FakeSsm([_missing(), _missing(), _status("Success", "ok")])
    b, _ = _box(ssm)
    assert b.run_script("true", 60, "oregon-sync test") == "ok" and ssm.polls == 3


def test_run_script_gives_up_when_the_invocation_never_appears():
    ssm = FakeSsm([_missing()])
    b, _ = _box(ssm)
    with pytest.raises(BoxError) as info:
        b.run_script("true", 3600, "oregon-sync test")
    assert info.value.code == "SSM_INVOCATION_MISSING" and ssm.polls == box.MISSING_RETRIES + 1


def test_run_script_other_aws_errors_propagate():
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "x"}}, "GetCommandInvocation")
    b, _ = _box(FakeSsm([denied]))
    with pytest.raises(ClientError):
        b.run_script("true", 60, "oregon-sync test")


def test_run_script_refuses_oversized_script_before_sending():
    ssm = FakeSsm([_status("Success")])
    b, _ = _box(ssm)
    with pytest.raises(BoxError) as info:
        b.run_script("x" * (box.MAX_SCRIPT_BYTES + 1), 60, "oregon-sync test")
    assert info.value.code == "SCRIPT_TOO_LARGE" and not ssm.sent


@pytest.mark.parametrize("comment", ["", "x" * 101, "patient TESTPATIENT, ANN", "a\nb", "$(id)"])
def test_run_script_refuses_comments_that_could_carry_data(comment):
    ssm = FakeSsm([_status("Success")])
    b, _ = _box(ssm)
    with pytest.raises(BoxError) as info:
        b.run_script("true", 60, comment)
    assert info.value.code == "BAD_PARAMS" and not ssm.sent


# ---------- ensure_running ----------

def test_ensure_running_already_running_and_online_starts_nothing():
    ec2 = FakeEc2(["running"])
    b, clock = _box(FakeSsm(ping=["Online"]), ec2)
    b.ensure_running()
    assert ec2.started == [] and clock.sleeps == []


def test_ensure_running_starts_a_stopped_box_and_waits_for_ssm():
    ec2 = FakeEc2(["stopped", "pending", "running", "running", "running"])
    ssm = FakeSsm(ping=[None, "ConnectionLost", "Online"])
    b, _ = _box(ssm, ec2)
    b.ensure_running()
    assert ec2.started == [[IID]]


def test_ensure_running_waits_for_a_stopping_box_then_starts_it():
    ec2 = FakeEc2(["stopping", "stopped", "pending", "running"])
    b, _ = _box(FakeSsm(ping=["Online"]), ec2)
    b.ensure_running()
    assert ec2.started == [[IID]]


def test_ensure_running_times_out_after_the_bounded_wait():
    ec2 = FakeEc2(["stopped", "pending"])
    b, clock = _box(FakeSsm(ping=[None]), ec2)
    start = clock.now
    with pytest.raises(BoxError) as info:
        b.ensure_running()
    assert info.value.code == "BOX_NOT_READY"
    assert box.READY_WAIT_S <= clock.now - start <= box.READY_WAIT_S + box.READY_POLL_S


def test_ensure_running_running_but_ssm_offline_times_out():
    b, _ = _box(FakeSsm(ping=["ConnectionLost"]), FakeEc2(["running"]))
    with pytest.raises(BoxError, match="BOX_NOT_READY"):
        b.ensure_running()


def test_ensure_running_terminated_box_fails_at_once():
    b, clock = _box(FakeSsm(), FakeEc2(["terminated"]))
    with pytest.raises(BoxError) as info:
        b.ensure_running()
    assert info.value.code == "BOX_TERMINATED" and clock.sleeps == []


# ---------- construction ----------

@pytest.mark.parametrize("kwargs", [
    {"instance_id": "i-123; rm -rf /"}, {"instance_id": "$(id)"}, {"bucket": "Bad_Bucket"}, {"bucket": "b`id`"},
    {"bucket": "a"}, {"stage_db": "oregano stage"}, {"stage_db": "x]; DROP DATABASE y--"},
])
def test_box_refuses_unsafe_settings(kwargs):
    args = {"instance_id": IID, "bucket": BUCKET, "stage_db": "oregano_stage", **kwargs}
    with pytest.raises(BoxError) as info:
        Box(FakeSsm(), FakeEc2(), args["instance_id"], args["bucket"], args["stage_db"])
    assert info.value.code == "BAD_PARAMS" and "rm -rf" not in str(info.value) and "DROP" not in str(info.value)
