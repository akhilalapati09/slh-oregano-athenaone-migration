"""Command line of the Oregon sync controller (one ECS Fargate task at a time; the image's default command is `run`).

    python -m oregon_sync.controller.main start-run --phase migration|delta [--manifest-sha256 X]   # bootstrap a run
    python -m oregon_sync.controller.main run                                                  # the service loop
    python -m oregon_sync.controller.main status [--run R]                                     # counts only
    python -m oregon_sync.controller.main etl-done --etl-run 7 [--run R]                      # the ETL export is in S3
    python -m oregon_sync.controller.main sync-now [--full-snapshot]                           # a delta cycle now
    python -m oregon_sync.controller.main pause-schedule --by "Ops Reviewer"                  # no interval delta;
    python -m oregon_sync.controller.main resume-schedule --by "Ops Reviewer"                 # sync-now is still honoured
    python -m oregon_sync.controller.main approve-load L001 --by "Ops Reviewer" [--allow-unbalanced]   # copy to approved/
    python -m oregon_sync.controller.main reject-load L001 --by "Ops Reviewer" --reason WRONG_ETL_RUN  # refuse a load
    python -m oregon_sync.controller.main resume [--run R]                                     # unavailable or failed
    python -m oregon_sync.controller.main fail-run [--run R] --reason POISON_EHR_BATCH         # give up on a run
Configuration comes from the task definition's environment: SYNC_CLIENT, SYNC_BUCKET, SYNC_COMMAND_QUEUE_URL,
SYNC_RESULT_QUEUE_URL, SYNC_STATE_TABLE, SYNC_BOX_INSTANCE_ID and AWS_REGION; optional SYNC_INTERVAL_HOURS (delta cycle,
default 24, 1..168). Command output goes to stdout, logs to
stderr (ids, counts, codes and exception class names only). Exit codes: 0 done / stopped, 1 unexpected error, 2 refused
request or configuration error, 3 agent judged silent (the run is now agent_unavailable; the restarted `run` idles until
the agent answers an outstanding command or the operator runs `resume`).
build_app is the only place that builds AWS clients."""
from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from oregon_sync.common.protocol import Command, encode
from oregon_sync.controller import scheduler, stages
from oregon_sync.controller.box import Box
from oregon_sync.controller.operator import ControllerError, Operator
from oregon_sync.controller.service import WAIT_S, Controller, Message
from oregon_sync.controller.state import StateStore

log = logging.getLogger("oregon_sync.controller")

DOWNLOAD_CHUNK = 1024 * 1024
AWS_TIMEOUTS = {"connect_timeout": 10, "read_timeout": 60, "retries": {"mode": "standard", "total_max_attempts": 3}}
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
ENV_NAMES = {
    "client": "SYNC_CLIENT", "bucket": "SYNC_BUCKET", "command_queue_url": "SYNC_COMMAND_QUEUE_URL",
    "result_queue_url": "SYNC_RESULT_QUEUE_URL", "state_table": "SYNC_STATE_TABLE", "region": "AWS_REGION",
    "box_instance_id": "SYNC_BOX_INSTANCE_ID",
}


class SettingsError(RuntimeError):
    """A required environment variable is missing or blank; carries the variable name only."""

    def __init__(self, variable: str):
        super().__init__(f"missing environment variable {variable}")
        self.variable = variable


@dataclass(frozen=True)
class Settings:
    client: str
    bucket: str
    command_queue_url: str
    result_queue_url: str
    state_table: str
    region: str
    box_instance_id: str
    sync_interval_hours: int = scheduler.DEFAULT_HOURS


def load_env(environ: Mapping[str, str]) -> Settings:
    values = {}
    for name, variable in ENV_NAMES.items():
        value = environ.get(variable, "").strip()
        if not value:
            raise SettingsError(variable)
        values[name] = value
    try:
        hours = scheduler.interval_hours(environ.get("SYNC_INTERVAL_HOURS"))
    except ValueError:
        raise SettingsError("SYNC_INTERVAL_HOURS") from None
    return Settings(**values, sync_interval_hours=hours)


# ---- boto3 adapters -----------------------------------------------------------------------------------------------------------

class SqsQueue:
    """Commands go to the command queue; results are read from (and deleted on) the result queue."""

    def __init__(self, sqs: Any, command_queue_url: str, result_queue_url: str):
        self._sqs = sqs
        self._command_url = command_queue_url
        self._result_url = result_queue_url

    def send(self, command: Command) -> None:
        self._sqs.send_message(QueueUrl=self._command_url, MessageBody=encode(command))

    def receive(self, max_messages: int, wait_s: int) -> list[Message]:
        response = self._sqs.receive_message(QueueUrl=self._result_url, MaxNumberOfMessages=max_messages, WaitTimeSeconds=wait_s)
        return [Message(m["Body"], m["ReceiptHandle"]) for m in response.get("Messages", [])]

    def delete(self, receipt: str) -> None:
        self._sqs.delete_message(QueueUrl=self._result_url, ReceiptHandle=receipt)


class S3Objects:
    """The controller's object store: one bucket; listings are paginated, copies are server-side."""

    def __init__(self, s3: Any, bucket: str):
        self._s3 = s3
        self._bucket = bucket

    def read(self, key: str) -> bytes:
        body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def keys(self, prefix: str) -> list[str]:
        pages = self._s3.get_paginator("list_objects_v2").paginate(Bucket=self._bucket, Prefix=prefix)
        return [obj["Key"] for page in pages for obj in page.get("Contents", [])]

    def copy(self, source_key: str, dest_key: str) -> None:
        self._s3.copy_object(Bucket=self._bucket, Key=dest_key, CopySource={"Bucket": self._bucket, "Key": source_key})

    @contextlib.contextmanager
    def open(self, key: str) -> Iterator[BinaryIO]:
        """The object's body as a binary stream (read as it is consumed), closed on exit."""
        body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
        try:
            yield body
        finally:
            body.close()

    def download(self, key: str, path: Path) -> None:
        """Streams the object to a local file in DOWNLOAD_CHUNK pieces (never the whole body in memory)."""
        body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
        try:
            with open(path, "wb") as out:
                for chunk in body.iter_chunks(DOWNLOAD_CHUNK):
                    out.write(chunk)
        finally:
            body.close()

    def upload(self, path: Path, key: str) -> None:
        """One PUT streamed from the local file (bucket default encryption applies; a load file stays far below 5 GB)."""
        with open(path, "rb") as body:
            self._s3.put_object(Bucket=self._bucket, Key=key, Body=body)

    def head_object(self, **kwargs: Any) -> dict:
        return self._s3.head_object(**kwargs)

    def modified_at(self, key: str) -> float:
        return self._s3.head_object(Bucket=self._bucket, Key=key)["LastModified"].timestamp()


@dataclass(frozen=True)
class App:
    controller: Controller  # the loop and start-run (queue access)
    operator: Operator      # status, approve-load, ... (state and objects only)


def build_app(settings: Settings) -> App:
    """Real AWS clients (task role credentials, timeouts, standard retries) and the M5 stages (loading, building)."""
    import boto3
    from botocore.config import Config

    session = boto3.session.Session(region_name=settings.region)
    sqs, s3, ddb, ssm, ec2 = (session.client(name, config=Config(**AWS_TIMEOUTS))
                              for name in ("sqs", "s3", "dynamodb", "ssm", "ec2"))
    state, objects = StateStore(ddb, settings.state_table), S3Objects(s3, settings.bucket)
    queue = SqsQueue(sqs, settings.command_queue_url, settings.result_queue_url)
    box = Box(ssm, ec2, settings.box_instance_id, settings.bucket)
    ctx = stages.StageContext(state, objects, box, time.time, settings.client, settings.bucket,
                              logging.getLogger("oregon_sync.controller.stages"))
    controller = Controller(state, queue, objects, settings.client, settings.bucket, time.time, lambda: uuid.uuid4().hex,
                            stages.registry(ctx), schedule_hours=settings.sync_interval_hours)
    return App(controller, Operator(state, objects, settings.client, time.time))


# ---- sub-commands -------------------------------------------------------------------------------------------------------------

def _run(app: App, args: argparse.Namespace) -> int:
    """Until SIGTERM (ECS stop): the current tick finishes (at most one WAIT_S long poll plus its work), then exit 0."""
    stop = threading.Event()
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
    try:
        log.info("controller_started wait_s=%d", WAIT_S)
        return app.controller.run_forever(stop.is_set)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _start_run(app: App, args: argparse.Namespace) -> int:
    run = app.controller.start_run(args.manifest_sha256, args.phase)
    print(f"started run={run.run_id} phase={run.phase}")
    return 0


def _status(app: App, args: argparse.Namespace) -> int:
    for line in app.operator.status(args.run):
        print(line)
    return 0


def _etl_done(app: App, args: argparse.Namespace) -> int:
    run = app.operator.etl_done(args.etl_run, args.run)
    print(f"etl-done run={run.run_id} etl_run={run.etl_run}")
    return 0


def _sync_now(app: App, args: argparse.Namespace) -> int:
    print(f"sync requested {app.operator.sync_now(args.full_snapshot)}")
    return 0


def _pause_schedule(app: App, args: argparse.Namespace) -> int:
    print(f"schedule={app.operator.pause_schedule(args.by)}")
    return 0


def _resume_schedule(app: App, args: argparse.Namespace) -> int:
    print(f"schedule={app.operator.resume_schedule(args.by)}")
    return 0


def _approve_load(app: App, args: argparse.Namespace) -> int:
    files = app.operator.approve_load(args.load_id, args.by, args.allow_unbalanced)
    print(f"approved load={args.load_id} files={files}")
    warning = app.operator.pending_warning(args.load_id)
    if warning:
        print(warning)
    return 0


def _reject_load(app: App, args: argparse.Namespace) -> int:
    load = app.operator.reject_load(args.load_id, args.by, args.reason)
    print(f"rejected load={load.load_id} run={load.run_id} reason={load.rejected_reason}")
    return 0


def _resume(app: App, args: argparse.Namespace) -> int:
    run = app.operator.resume(args.run)
    print(f"resumed run={run.run_id} status={run.status}")
    return 0


def _fail_run(app: App, args: argparse.Namespace) -> int:
    run = app.operator.fail_run(args.run, args.reason)
    print(f"failed run={run.run_id} reason={args.reason}")
    return 0


COMMANDS: dict[str, Callable[[App, argparse.Namespace], int]] = {
    "run": _run, "start-run": _start_run, "status": _status, "etl-done": _etl_done, "approve-load": _approve_load,
    "reject-load": _reject_load, "resume": _resume, "fail-run": _fail_run, "sync-now": _sync_now,
    "pause-schedule": _pause_schedule, "resume-schedule": _resume_schedule,
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oregon_sync.controller.main", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start-run", help="create a run and send the bootstrap commands to the agent")
    start.add_argument("--phase", choices=("migration", "delta"), required=True)
    start.add_argument("--manifest-sha256", help="SHA-256 of the attachments manifest; adds the attachments step")
    commands.add_parser("run", help="the service loop: results in, commands out, until SIGTERM")
    status = commands.add_parser("status", help="counts of the active (or the given) run")
    status.add_argument("--run", help="run id (default: the active run)")
    etl = commands.add_parser("etl-done", help="the ETL run (etl/run_etl.py --src-db <staging>) is exported: build the load")
    etl.add_argument("--etl-run", type=int, required=True, help="the ETL run id N (its files are in <client>/extracts/run_N/)")
    etl.add_argument("--run", help="run id (default: the active run)")
    sync = commands.add_parser("sync-now", help="ask the service loop for a delta cycle as soon as no run is in progress")
    sync.add_argument("--full-snapshot", action="store_true",
                      help="ignore the previous PM snapshot: every listed patient is re-extracted (re-baseline)")
    pause = commands.add_parser("pause-schedule", help="no interval-triggered delta until resume-schedule; sync-now is still "
                                "honoured (the final delta of a cutover freeze)")
    pause.add_argument("--by", required=True, help="operator: 1-64 characters [A-Za-z0-9 ._@-]")
    resume_schedule = commands.add_parser("resume-schedule", help="interval-triggered deltas again")
    resume_schedule.add_argument("--by", required=True, help="operator: 1-64 characters [A-Za-z0-9 ._@-]")
    approve = commands.add_parser("approve-load", help="copy a load to its approved/ folder and mark it approved")
    approve.add_argument("load_id", help="e.g. L001")
    approve.add_argument("--by", required=True, help="approver: 1-64 characters [A-Za-z0-9 ._@-]")
    approve.add_argument("--allow-unbalanced", action="store_true",
                         help="approve although reconciliation.json is not balanced (review it first)")
    reject = commands.add_parser("reject-load", help="refuse a load: rejected, its run failed (a new run may start)")
    reject.add_argument("load_id", help="e.g. L001")
    reject.add_argument("--by", required=True, help="1-64 characters [A-Za-z0-9 ._@-]")
    reject.add_argument("--reason", required=True, help="a code such as WRONG_ETL_RUN ([A-Za-z_][A-Za-z0-9_]{0,63})")
    resume = commands.add_parser("resume",
                                 help="agent_unavailable run -> planning / extracting; failed in extracting / loading -> there")
    resume.add_argument("--run", help="run id (default: the active run)")
    fail = commands.add_parser("fail-run", help="mark a run failed (e.g. a command the agent never finishes)")
    fail.add_argument("--run", help="run id (default: the active run)")
    fail.add_argument("--reason", required=True, help="a code such as POISON_EHR_BATCH ([A-Za-z_][A-Za-z0-9_]{0,63})")
    return parser


def _setup_logging() -> logging.Handler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("botocore", "boto3", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handler


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None,
         wire: Callable[[Settings], App] = build_app) -> int:
    args = _parser().parse_args(argv)
    handler = _setup_logging()
    try:
        return _dispatch(args, os.environ if environ is None else environ, wire)
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def _dispatch(args: argparse.Namespace, environ: Mapping[str, str], wire: Callable[[Settings], App]) -> int:
    try:
        settings = load_env(environ)
    except SettingsError as exc:
        print(f"Controller not started: {exc}", file=sys.stderr)
        return 2
    try:
        app = wire(settings)
    except Exception as exc:  # noqa: BLE001 - e.g. ImportError for a missing package; class name only
        log.error("controller_not_wired code=%s", type(exc).__name__)
        return 2
    try:
        return COMMANDS[args.command](app, args)
    except ControllerError as exc:
        print(f"{args.command} refused: {exc.code}" + (f" {exc.detail}" if exc.detail else ""), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - logged by class name only (messages can quote data)
        log.error("command_failed command=%s code=%s", args.command, type(exc).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
