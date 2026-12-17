"""Unit tests for oregon_sync/agent/journal.py and loop.py. Synthetic data only; queues are fakes or botocore Stubbers.
   py -m pytest oregon_sync/agent -q"""
from __future__ import annotations

import json
import logging
import threading

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber

from oregon_sync.agent import loop
from oregon_sync.agent.journal import Journal, JournalError
from oregon_sync.agent.loop import Message, SqsQueue, TransientFailure, run_forever, run_once
from oregon_sync.agent.uploader import UploadError
from oregon_sync.common import protocol as p

CMD_URL = "https://sqs.us-east-1.amazonaws.com/1/cmd"
RES_URL = "https://sqs.us-east-1.amazonaws.com/1/res"
SECRET = "Smith, John 1960-01-01"
DEEP = "[" * 100_000 + "]" * 100_000


def _command(**kw) -> p.Command:
    base = dict(command_id="c1", run_id="r1", kind="ping", params={}, issued_at="2026-11-23T00:00:00Z")
    return p.Command(**{**base, **kw})


def _ok(cmd: p.Command, ctx) -> p.Result:
    return p.Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {"n": 1}, finished_at="2026-11-23T00:00:01Z")


def _msg(cmd: p.Command | None = None, receipt: str = "rc1") -> Message:
    return Message(p.encode(cmd or _command()), receipt)


def _heartbeat_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "heartbeat"]


class FakeQueue:
    def __init__(self, messages=(), events=None):
        self.messages = list(messages)
        self.events = events if events is not None else []
        self.sent: list[str] = []
        self.deleted: list[str] = []
        self.extended = threading.Event()
        self.extend_calls: list[tuple[str, int]] = []
        self.receive_error: Exception | None = None
        self.send_error: Exception | None = None
        self.extend_error: Exception | None = None

    def receive(self, wait_s: int) -> list[Message]:
        if self.receive_error:
            raise self.receive_error
        return [self.messages.pop(0)] if self.messages else []

    def delete(self, receipt: str) -> None:
        self.events.append("delete")
        self.deleted.append(receipt)

    def extend(self, receipt: str, seconds: int) -> None:
        self.extend_calls.append((receipt, seconds))
        self.extended.set()
        if self.extend_error:
            raise self.extend_error

    def send_result(self, body: str) -> None:
        self.events.append("send")
        if self.send_error:
            raise self.send_error
        self.sent.append(body)


class RecordingJournal(Journal):
    def __init__(self, path, events):
        super().__init__(path)
        self.events = events

    def put(self, command_id: str, encoded_result: str) -> None:
        self.events.append("journal")
        super().put(command_id, encoded_result)


@pytest.fixture
def journal(tmp_path):
    return Journal(tmp_path / "state" / "journal.jsonl")


# ---- Journal ------------------------------------------------------------------------------------------------------------

def test_journal_round_trip_survives_restart(tmp_path):
    path = tmp_path / "deep" / "j.jsonl"
    first = Journal(path)
    assert first.get("c1") is None
    first.put("c1", '{"a":1}')
    first.put("c1", '{"a":1}')  # same value: no-op
    assert len(path.read_text().splitlines()) == 1
    assert Journal(path).get("c1") == '{"a":1}'


def test_journal_ignores_and_discards_torn_final_line(tmp_path):
    path = tmp_path / "j.jsonl"
    Journal(path).put("c1", "r1")
    with path.open("ab") as fh:
        fh.write(b'{"command_id": "c2", "res')  # crash mid-write
    journal = Journal(path)
    assert journal.get("c1") == "r1" and journal.get("c2") is None
    journal.put("c3", "r3")  # must not be glued onto the torn fragment
    reloaded = Journal(path)
    assert (reloaded.get("c1"), reloaded.get("c3")) == ("r1", "r3")


@pytest.mark.parametrize(
    "line", ["not json", "[1]", json.dumps({"command_id": "c"}), json.dumps({"command_id": 1, "result": "r"})]
)
def test_journal_corrupt_complete_line_raises_typed_error(tmp_path, line):
    path = tmp_path / "j.jsonl"
    path.write_text(json.dumps({"command_id": "c1", "result": "r"}) + "\n" + line + "\n")
    with pytest.raises(JournalError):
        Journal(path)


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "m"}}, "SendMessage")


# ---- run_once -----------------------------------------------------------------------------------------------------------

def test_idle_when_no_message(journal):
    assert run_once(FakeQueue(), journal, None, {"ping": _ok}) == "idle"


def test_success_order_journal_send_delete(tmp_path):
    events: list[str] = []
    queue = FakeQueue([_msg()], events)
    journal = RecordingJournal(tmp_path / "j.jsonl", events)
    assert run_once(queue, journal, None, {"ping": _ok}) == "done"
    assert events == ["journal", "send", "delete"]
    assert queue.deleted == ["rc1"] and p.decode_result(queue.sent[0]).status == "ok"
    assert journal.get("c1") == queue.sent[0]


def test_duplicate_delivery_replays_without_rerun(journal):
    calls = []

    def handler(cmd, ctx):
        calls.append(cmd.command_id)
        return _ok(cmd, ctx)

    first = FakeQueue([_msg()])
    assert run_once(first, journal, None, {"ping": handler}) == "done"
    again = FakeQueue([_msg(receipt="rc2")])
    assert run_once(again, journal, None, {"ping": handler}) == "replayed"
    assert calls == ["c1"] and again.sent == first.sent and again.deleted == ["rc2"]


@pytest.mark.parametrize(
    "error",
    [TransientFailure(SECRET), UploadError("SlowDown", True), ConnectionResetError(), TimeoutError(),
     EndpointConnectionError(endpoint_url="https://x")],
)
def test_transient_keeps_message_and_no_journal(journal, error):
    def handler(cmd, ctx):
        raise error

    queue = FakeQueue([_msg()])
    assert run_once(queue, journal, None, {"ping": handler}) == "transient"
    assert queue.sent == [] and queue.deleted == [] and journal.get("c1") is None


def test_transient_on_receive(journal):
    queue = FakeQueue()
    queue.receive_error = ConnectionError()
    assert run_once(queue, journal, None, {}) == "transient"


def test_transient_on_send_keeps_message_and_next_delivery_replays(journal):
    queue = FakeQueue([_msg()])
    queue.send_error = TimeoutError()
    assert run_once(queue, journal, None, {"ping": _ok}) == "transient"
    assert queue.deleted == [] and journal.get("c1") is not None
    queue.send_error = None
    queue.messages.append(_msg())
    assert run_once(queue, journal, None, {"ping": _ok}) == "replayed"
    assert queue.deleted == ["rc1"] and len(queue.sent) == 1


def test_queue_client_error_transient_on_receive(journal):
    queue = FakeQueue()
    queue.receive_error = _client_error("ExpiredToken")
    assert run_once(queue, journal, None, {}) == "transient"


def test_queue_throttling_on_send_after_journal_keeps_message_and_replays(journal):
    queue = FakeQueue([_msg()])
    queue.send_error = _client_error("ThrottlingException")
    assert run_once(queue, journal, None, {"ping": _ok}) == "transient"
    assert queue.deleted == [] and journal.get("c1") is not None
    queue.send_error = None
    queue.messages.append(_msg())
    assert run_once(queue, journal, None, {"ping": _ok}) == "replayed"
    assert queue.deleted == ["rc1"]


def test_permanent_queue_client_error_propagates(journal):
    queue = FakeQueue()
    queue.receive_error = _client_error("AccessDenied")
    with pytest.raises(ClientError):
        run_once(queue, journal, None, {})


def test_oversize_ids_are_deleted_without_result_when_rejection_cannot_be_encoded(journal):
    body = json.dumps({"command_id": "c" * 250_000, "run_id": "r1", "kind": "ping"})
    queue = FakeQueue([Message(body, "rc9")])
    assert run_once(queue, journal, None, {"ping": _ok}) == "rejected"
    assert queue.sent == [] and queue.deleted == ["rc9"]


def test_failed_result_that_cannot_be_encoded_is_deleted_not_journaled(journal):
    cmd = _command(command_id="c" * 245_650)

    def handler(c, ctx):
        raise KeyError("x")

    queue = FakeQueue([_msg(cmd)])
    assert run_once(queue, journal, None, {"ping": handler}) == "rejected"
    assert queue.sent == [] and queue.deleted == ["rc1"] and journal.get(cmd.command_id) is None


def test_bad_message_deleted_with_failed_result(journal):
    body = json.dumps({**json.loads(p.encode(_command())), "version": 2})
    queue = FakeQueue([Message(body, "rc9")])
    assert run_once(queue, journal, None, {"ping": _ok}) == "rejected"
    result = p.decode_result(queue.sent[0])
    assert (result.status, result.error_code, result.kind, result.command_id, result.run_id) == (
        "failed", "BAD_VERSION", "ping", "c1", "r1")
    assert queue.deleted == ["rc9"] and journal.get("c1") is None


def test_unknown_kind_is_reported_as_unknown(journal):
    body = json.dumps({**json.loads(p.encode(_command())), "kind": "rm -rf"})
    queue = FakeQueue([Message(body, "rc9")])
    assert run_once(queue, journal, None, {}) == "rejected"
    result = p.decode_result(queue.sent[0])
    assert (result.kind, result.error_code) == ("unknown", "UNKNOWN_KIND")


@pytest.mark.parametrize(
    "body", ["{", "[1]", json.dumps({"command_id": "c1"}), json.dumps({"command_id": 1, "run_id": "r"}), DEEP],
    ids=["bad_json", "not_object", "no_run_id", "id_not_string", "deeply_nested"],
)
def test_unreadable_ids_just_delete(journal, body):
    queue = FakeQueue([Message(body, "rc9")])
    assert run_once(queue, journal, None, {}) == "rejected"
    assert queue.sent == [] and queue.deleted == ["rc9"]


def test_unregistered_kind_answered_bad_params_and_journaled(journal):
    queue = FakeQueue([_msg(_command(kind="snapshot_pm"))])
    assert run_once(queue, journal, None, {"ping": _ok}) == "rejected"
    result = p.decode_result(queue.sent[0])
    assert (result.status, result.error_code, result.kind) == ("failed", "BAD_PARAMS", "snapshot_pm")
    assert queue.deleted == ["rc1"] and journal.get("c1") == queue.sent[0]


def test_unexpected_error_reports_class_name_only(journal):
    def handler(cmd, ctx):
        raise KeyError(SECRET)

    queue = FakeQueue([_msg()])
    assert run_once(queue, journal, None, {"ping": handler}) == "done"
    result = p.decode_result(queue.sent[0])
    assert (result.status, result.error_code) == ("failed", "KeyError")
    assert SECRET not in queue.sent[0] and SECRET not in journal.get("c1")
    assert queue.deleted == ["rc1"]


def test_permanent_upload_error_is_a_failed_result(journal, caplog):
    def handler(cmd, ctx):
        raise UploadError("AccessDenied", False)

    queue = FakeQueue([_msg()])
    with caplog.at_level(logging.WARNING):
        assert run_once(queue, journal, None, {"ping": handler}) == "done"
    assert p.decode_result(queue.sent[0]).error_code == "UploadError"
    assert any(m.endswith("code=UploadError cause=AccessDenied") for m in caplog.messages)   # the AWS reason, log only


def test_handler_returning_invalid_result_becomes_failed_result(journal):
    def handler(cmd, ctx):
        return p.Result(cmd.command_id, cmd.run_id, cmd.kind, "ok", {"n": 1}, error_code=SECRET)

    queue = FakeQueue([_msg()])
    assert run_once(queue, journal, None, {"ping": handler}) == "done"
    result = p.decode_result(queue.sent[0])
    assert (result.status, result.error_code) == ("failed", "ProtocolError") and SECRET not in queue.sent[0]


def test_ctx_is_passed_to_the_handler(journal):
    seen = []

    def handler(cmd, ctx):
        seen.append(ctx)
        return _ok(cmd, ctx)

    run_once(FakeQueue([_msg()]), journal, "CTX", {"ping": handler})
    assert seen == ["CTX"]


def test_heartbeat_extends_visibility(journal):
    queue = FakeQueue([_msg(receipt="rcH")])

    def handler(cmd, ctx):
        assert queue.extended.wait(timeout=10), "heartbeat never extended visibility"
        return _ok(cmd, ctx)

    assert run_once(queue, journal, None, {"ping": handler}, heartbeat_s=0.001, visibility_s=123) == "done"
    assert queue.extend_calls[0] == ("rcH", 123)
    assert _heartbeat_threads() == []


def test_failing_heartbeat_does_not_kill_the_handler_and_thread_is_joined(journal):
    queue = FakeQueue([_msg()])
    queue.extend_error = ConnectionError()

    def handler(cmd, ctx):
        assert queue.extended.wait(timeout=10)
        return _ok(cmd, ctx)

    assert run_once(queue, journal, None, {"ping": handler}, heartbeat_s=0.001) == "done"
    assert _heartbeat_threads() == []


def test_heartbeat_is_stopped_when_handler_raises(journal):
    def handler(cmd, ctx):
        raise TransientFailure("x")

    assert run_once(FakeQueue([_msg()]), journal, None, {"ping": handler}, heartbeat_s=0.001) == "transient"
    assert _heartbeat_threads() == []


# ---- run_forever --------------------------------------------------------------------------------------------------------

def test_backoff_grows_and_resets(monkeypatch):
    outcomes = iter(["transient", "transient", "transient", "done", "transient", "idle"])
    monkeypatch.setattr(loop, "run_once", lambda *a, **k: next(outcomes))
    sleeps: list[float] = []
    state = {"left": 6}

    def stop() -> bool:
        state["left"] -= 1
        return state["left"] < 0

    run_forever(None, None, None, {}, stop, sleep=sleeps.append, jitter=lambda: 0.5)
    assert sleeps == [2.5, 4.5, 8.5, 2.5]


def test_backoff_is_capped_at_300(monkeypatch):
    monkeypatch.setattr(loop, "run_once", lambda *a, **k: "transient")
    sleeps: list[float] = []
    run_forever(None, None, None, {}, lambda: len(sleeps) >= 12, sleep=sleeps.append, jitter=lambda: 0.0)
    assert sleeps[:8] == [2, 4, 8, 16, 32, 64, 128, 256] and sleeps[8:] == [300] * 4


def test_stop_is_checked_before_each_iteration(monkeypatch):
    monkeypatch.setattr(loop, "run_once", lambda *a, **k: pytest.fail("must not run"))
    run_forever(None, None, None, {}, lambda: True)


# ---- SqsQueue -----------------------------------------------------------------------------------------------------------

@pytest.fixture
def sqs():
    return boto3.client("sqs", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")


def test_sqs_receive_long_polls_one_message(sqs):
    poll = {"QueueUrl": CMD_URL, "MaxNumberOfMessages": 1, "WaitTimeSeconds": 20}
    with Stubber(sqs) as stub:
        stub.add_response("receive_message", {"Messages": [{"Body": "b", "ReceiptHandle": "rh"}]}, poll)
        stub.add_response("receive_message", {}, poll)
        queue = SqsQueue(sqs, CMD_URL, RES_URL)
        assert queue.receive(20) == [Message("b", "rh")]
        assert queue.receive(20) == []


def test_sqs_delete_extend_and_send_result(sqs):
    with Stubber(sqs) as stub:
        stub.add_response("delete_message", {}, {"QueueUrl": CMD_URL, "ReceiptHandle": "rh"})
        stub.add_response(
            "change_message_visibility", {}, {"QueueUrl": CMD_URL, "ReceiptHandle": "rh", "VisibilityTimeout": 900}
        )
        sent = {"MessageId": "m", "MD5OfMessageBody": "x"}
        stub.add_response("send_message", sent, {"QueueUrl": RES_URL, "MessageBody": "body"})
        queue = SqsQueue(sqs, CMD_URL, RES_URL)
        queue.delete("rh")
        queue.extend("rh", 900)
        queue.send_result("body")
        stub.assert_no_pending_responses()


# ---- final review minor 7m: ids on the log lines ------------------------------------------------------------------------------

def test_loop_log_lines_carry_the_command_and_run_ids(journal, caplog):
    def handler(cmd, ctx):
        raise KeyError(SECRET)

    bad_version = json.dumps({**json.loads(p.encode(_command(command_id="c2", run_id="r 2"))), "version": 2})
    queue = FakeQueue([_msg(), Message(bad_version, "rc9")])
    with caplog.at_level("WARNING", logger="oregon_sync.agent.loop"):
        run_once(queue, journal, None, {"ping": handler})
        run_once(queue, journal, None, {"ping": handler})
    assert "handler_failed command_id=c1 run_id=r1 kind=ping code=KeyError" in caplog.messages
    assert "rejected command_id=c2 run_id=invalid code=BAD_VERSION answered=True" in caplog.messages[1]
    assert SECRET not in caplog.text


# ---------- operator-visible progress lines (ids, kinds, statuses and durations only) ----------

def test_a_command_logs_received_and_finished_with_status_and_duration(journal, caplog):
    queue = FakeQueue([_msg()])
    with caplog.at_level(logging.INFO):
        assert run_once(queue, journal, None, {"ping": _ok}) == "done"
    assert "command_received command_id=c1 run_id=r1 kind=ping" in caplog.messages
    finished = [m for m in caplog.messages if m.startswith("command_finished command_id=c1 run_id=r1 kind=ping status=ok")]
    assert len(finished) == 1 and finished[0].split("seconds=")[1].isdigit()


def test_a_repeated_command_logs_that_the_stored_answer_was_resent(journal, caplog):
    queue = FakeQueue([_msg(), _msg(receipt="rc2")])
    run_once(queue, journal, None, {"ping": _ok})
    with caplog.at_level(logging.INFO):
        assert run_once(queue, journal, None, {"ping": _ok}) == "replayed"
    assert "command_replayed command_id=c1 run_id=r1 kind=ping" in caplog.messages


def test_an_idle_agent_says_it_is_waiting_every_few_minutes(journal, caplog):
    now, polls = [0.0], []

    def stop():
        polls.append(1)
        now[0] += 100.0                                     # each empty poll takes 100 s on the fake clock
        return len(polls) > 7

    with caplog.at_level(logging.INFO):
        run_forever(FakeQueue(), journal, None, {"ping": _ok}, stop=stop, sleep=lambda s: None, clock=lambda: now[0])
    waiting = [m for m in caplog.messages if m.startswith("waiting_for_commands")]
    # once at start, then every IDLE_LOG_S (300 s) without a command: 7 polls of 100 s = 700 s -> 2 more
    assert waiting == ["waiting_for_commands commands_handled=0"] * 3


# ---------- background job (agent 3.5.0): one batch between two looks at the queue ----------

class WaitQueue(FakeQueue):
    def __init__(self, messages=()):
        super().__init__(list(messages))
        self.waits: list[int] = []

    def receive(self, wait_s):
        self.waits.append(wait_s)
        return super().receive(wait_s)


def _loop(queue, journal, background, rounds):
    turns = iter(range(rounds))
    run_forever(queue, journal, None, {"ping": _ok}, stop=lambda: next(turns, None) is None, sleep=lambda s: None,
                background=background)


def test_background_work_runs_only_when_the_queue_is_empty_and_shortens_the_wait(journal):
    steps, queue = [], WaitQueue([_msg()])
    _loop(queue, journal, lambda: steps.append(len(queue.waits)) or len(steps) < 3, 5)
    assert steps == [2, 3, 4, 5]                            # the command first, then one batch per empty look
    assert queue.waits == [20, 20, 1, 1, 20]                # no work left to do: back to the long wait


def test_background_fault_does_not_stop_the_agent(journal, caplog):
    def broken():
        raise OSError(SECRET)
    queue = WaitQueue()
    _loop(queue, journal, broken, 2)
    assert queue.waits == [20, 20] and "background_failed code=OSError" in caplog.messages and SECRET not in caplog.text
