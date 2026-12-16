"""The agent runtime: long-poll the command queue, run the named handler, report a small result, and stay safe to restart.
Order on success is journal -> send result -> delete message, so a crash anywhere leaves a redelivery that is answered
from the journal ("replayed") instead of being run twice. Nothing here logs or sends message bodies, paths or exception
text: outcomes are counts and codes, errors are class names.

    queue = SqsQueue(sqs, command_queue_url, result_queue_url)
    registry = {"ping": lambda command, ctx: Result(...)}             # kind -> handler(command, ctx) -> Result
    run_forever(queue, Journal(Path("state/journal.jsonl")), ctx, registry, stop=lambda: False)
run_once returns idle | done | replayed | transient | rejected; transient keeps the message for redelivery."""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from oregon_sync.agent.journal import Journal
from oregon_sync.agent.uploader import is_transient

IDLE_LOG_S = 300
_CAUSE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")   # an error code such as AccessDenied; never free text
from oregon_sync.common import keys
from oregon_sync.common.protocol import KINDS, Command, ProtocolError, Result, decode_command, encode

log = logging.getLogger(__name__)

WAIT_S = 20
BUSY_WAIT_S = 1                                       # between two batches of the background job
MAX_BACKOFF_S = 300

Handler = Callable[[Command, Any], Result]


class TransientFailure(RuntimeError):
    """Raised by a handler for a temporary fault: the message is kept and redelivered later."""


@dataclass(frozen=True)
class Message:
    body: str
    receipt: str


class Queue(Protocol):
    def receive(self, wait_s: int) -> list[Message]: ...

    def delete(self, receipt: str) -> None: ...

    def extend(self, receipt: str, seconds: int) -> None: ...

    def send_result(self, body: str) -> None: ...


class SqsQueue:
    """boto3 SQS adapter: commands are read from one queue, results are sent to another."""

    def __init__(self, sqs: Any, command_queue_url: str, result_queue_url: str):
        self._sqs = sqs
        self._command_url = command_queue_url
        self._result_url = result_queue_url

    def receive(self, wait_s: int) -> list[Message]:
        response = self._sqs.receive_message(QueueUrl=self._command_url, MaxNumberOfMessages=1, WaitTimeSeconds=wait_s)
        return [Message(m["Body"], m["ReceiptHandle"]) for m in response.get("Messages", [])]

    def delete(self, receipt: str) -> None:
        self._sqs.delete_message(QueueUrl=self._command_url, ReceiptHandle=receipt)

    def extend(self, receipt: str, seconds: int) -> None:
        self._sqs.change_message_visibility(QueueUrl=self._command_url, ReceiptHandle=receipt, VisibilityTimeout=seconds)

    def send_result(self, body: str) -> None:
        self._sqs.send_message(QueueUrl=self._result_url, MessageBody=body)


def _transient(exc: BaseException) -> bool:
    return isinstance(exc, TransientFailure) or is_transient(exc)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _failed(command_id: str, run_id: str, kind: str, error_code: str) -> str | None:
    """Encoded failed result, or None when even that cannot be encoded (e.g. ids too large for a message)."""
    try:
        return encode(Result(command_id, run_id, kind, "failed", {}, error_code=error_code, finished_at=_now()))
    except ProtocolError:
        return None


def log_ids(command_id: object, run_id: object) -> str:
    """`command_id=<id> run_id=<id>` for a log line, so an operator can correlate it with the controller (ids are not PHI);
    a value that is not a well-formed id is logged as `invalid`, never as given."""
    shown = [value if keys.is_id(value) else "invalid" for value in (command_id, run_id)]
    return f"command_id={shown[0]} run_id={shown[1]}"


def _readable_ids(body: str) -> tuple[str, str, str] | None:
    """Tolerant parse of a rejected body: (command_id, run_id, kind-or-"unknown"), or None when the ids are unreadable."""
    try:
        wire = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(wire, dict) or not isinstance(wire.get("command_id"), str) or not isinstance(wire.get("run_id"), str):
        return None
    kind = wire.get("kind")
    return wire["command_id"], wire["run_id"], kind if isinstance(kind, str) and kind in KINDS else "unknown"


@contextmanager
def _heartbeat(queue: Queue, receipt: str, interval_s: float, visibility_s: int) -> Iterator[None]:
    """Keep the message invisible while a handler runs; a failing extend is counted, never fatal. Always stopped and joined."""
    stop = threading.Event()
    failures = 0

    def beat() -> None:
        nonlocal failures
        while not stop.wait(interval_s):
            try:
                queue.extend(receipt, visibility_s)
            except Exception:  # noqa: BLE001 - the handler must outlive a failed heartbeat
                failures += 1

    thread = threading.Thread(target=beat, name="heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        if failures:
            log.warning("heartbeat_failures=%d", failures)


def _execute(command: Command, ctx: Any, registry: Mapping[str, Handler], queue: Queue, receipt: str,
             heartbeat_s: float, visibility_s: int) -> str | None:
    """Run the handler and return the encoded result; a non-transient handler fault becomes a failed result.
    None means no result can be encoded at all."""
    handler = registry.get(command.kind)
    if handler is None:
        return _failed(command.command_id, command.run_id, command.kind, "BAD_PARAMS")
    try:
        with _heartbeat(queue, receipt, heartbeat_s, visibility_s):
            return encode(handler(command, ctx))
    except Exception as exc:  # noqa: BLE001 - one bad command must not stop the agent; report the class name only
        if _transient(exc):
            raise
        code = type(exc).__name__
        cause = getattr(exc, "code", "")       # e.g. UploadError.code = the AWS error code (AccessDenied, NoSuchBucket)
        detail = f" cause={cause}" if isinstance(cause, str) and _CAUSE.fullmatch(cause) else ""
    log.warning("handler_failed %s kind=%s code=%s%s", log_ids(command.command_id, command.run_id), command.kind, code,
                detail)
    return _failed(command.command_id, command.run_id, command.kind, code)


def _reject(queue: Queue, message: Message, error: ProtocolError) -> str:
    ids = _readable_ids(message.body)
    body = _failed(*ids, error.code) if ids is not None else None
    if body is not None:
        queue.send_result(body)
    queue.delete(message.receipt)
    log.warning("rejected %s code=%s answered=%s", log_ids(*ids[:2]) if ids is not None else "command_id=unreadable",
                error.code, body is not None)
    return "rejected"


def _handle(queue: Queue, journal: Journal, ctx: Any, registry: Mapping[str, Handler], message: Message,
            heartbeat_s: float, visibility_s: int) -> str:
    try:
        command = decode_command(message.body)
    except ProtocolError as exc:
        return _reject(queue, message, exc)
    ids = log_ids(command.command_id, command.run_id)
    journaled = journal.get(command.command_id)
    if journaled is not None:
        queue.send_result(journaled)
        queue.delete(message.receipt)
        log.info("command_replayed %s kind=%s", ids, command.kind)     # already done once: the stored answer is sent again
        return "replayed"
    log.info("command_received %s kind=%s", ids, command.kind)
    started = time.monotonic()
    body = _execute(command, ctx, registry, queue, message.receipt, heartbeat_s, visibility_s)
    if body is None:
        queue.delete(message.receipt)
        log.warning("rejected %s code=UNENCODABLE_RESULT", log_ids(command.command_id, command.run_id))
        return "rejected"
    journal.put(command.command_id, body)
    queue.send_result(body)
    queue.delete(message.receipt)
    log.info("command_finished %s kind=%s status=%s seconds=%d", ids, command.kind, _status(body),
             round(time.monotonic() - started))
    return "done" if command.kind in registry else "rejected"


def _status(body: str) -> str:
    """ok / partial / failed of an encoded result (our own JSON), for the log."""
    status = json.loads(body).get("status")
    return status if status in ("ok", "partial", "failed") else "unknown"


def run_once(queue: Queue, journal: Journal, ctx: Any, registry: Mapping[str, Handler], heartbeat_s: float = 60,
             visibility_s: int = 900, wait_s: int = WAIT_S) -> str:
    try:
        messages = queue.receive(wait_s)
        if not messages:
            return "idle"
        return _handle(queue, journal, ctx, registry, messages[0], heartbeat_s, visibility_s)
    except Exception as exc:  # noqa: BLE001 - only transient faults are absorbed; anything else fails loud
        if not _transient(exc):
            raise
        log.warning("transient code=%s", type(exc).__name__)
        return "transient"


def _background(step: Callable[[], bool]) -> bool:
    try:
        return step()
    except Exception as exc:  # noqa: BLE001 - e.g. a full disk: the agent must still answer commands; tried again later
        log.error("background_failed code=%s", type(exc).__name__)
        return False


def run_forever(queue: Queue, journal: Journal, ctx: Any, registry: Mapping[str, Handler], stop: Callable[[], bool],
                sleep: Callable[[float], None] = time.sleep,
                jitter: Callable[[], float] = lambda: random.uniform(0, 1),
                clock: Callable[[], float] = time.monotonic, background: Callable[[], bool] = lambda: False) -> None:
    """background: does one piece of the saved job and says whether it did any; called only when no command is waiting."""
    consecutive, handled, last_note, worked = 0, 0, clock(), False
    log.info("waiting_for_commands commands_handled=%d", handled)
    while not stop():
        outcome = run_once(queue, journal, ctx, registry, wait_s=BUSY_WAIT_S if worked else WAIT_S)
        worked = outcome == "idle" and _background(background)
        if outcome == "transient":
            consecutive += 1
            sleep(min(MAX_BACKOFF_S, 2**consecutive) + jitter())
        else:
            consecutive = 0
        if outcome in ("done", "replayed", "rejected"):
            handled, last_note = handled + 1, clock()
        elif clock() - last_note >= IDLE_LOG_S:           # a sign of life while nothing arrives
            log.info("waiting_for_commands commands_handled=%d", handled)
            last_note = clock()
