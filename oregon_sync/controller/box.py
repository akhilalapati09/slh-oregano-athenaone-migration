"""The box: our EC2 Linux instance running SQL Server with the staging database (oregano_stage), reached only through SSM Run
Command. Starts it when stopped, runs shell scripts on it with bounded waits, and loads one extract batch from S3 into the
staging database in one transaction. The ETL itself stays an operator tool (etl/run_etl.py --src-db oregano_stage), and
stopping the box is the operator's job too (no stop_if_idle here).

    b = Box(ssm, ec2, "i-0123456789abcdef0", "my-sync-bucket")   # boto3 clients with timeouts, built by main.py
    b.ensure_running()                                            # BoxError("BOX_NOT_READY") after READY_WAIT_S
    counts = b.load_batch("acme", "r1", "b0001", [1001, 1002], include_reference=True)   # {table: LoadCount}

Errors are BoxError(code, table, detail): a stable code, a table name, and at most the box's own trailing '@@' marker line -
never other command output, which could quote data. Nothing here logs or sends row values or the sa password: the
password is read on the box by SA_ENV; SSM command text holds only ids, table names and PatientProfileIds."""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from botocore.exceptions import ClientError

log = logging.getLogger(__name__)

# Box conventions, restated from aws/monitor/migration_monitor.py (a desktop app, not importable here; a test keeps them
# equal). SA_ENV fetches the sa password ON the box into SQLCMDPASSWORD: never printed, never leaves the box.
SQLCMD = "/opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C"
SA_ENV = (r"""SEC=$(grep SA_SECRET_ARN /etc/slh-migration/restore.env | cut -d"'" -f2); """
          r"""SQLCMDPASSWORD=$(aws secretsmanager get-secret-value --region us-east-1 --secret-id "$SEC" """
          r"""--query SecretString --output text); export SQLCMDPASSWORD""")

READY_WAIT_S = 900          # start + SSM agent online
READY_POLL_S = 15
DELIVERY_TIMEOUT_S = 600    # SSM: the command must start on the box within this
POLL_FIRST_S, POLL_MAX_S = 2, 30
GRACE_S = 60                # beyond the command's executionTimeout before we stop waiting
MISSING_RETRIES = 5         # InvocationDoesNotExist right after send_command
MAX_SCRIPT_BYTES = 60_000   # SSM commands parameter limit, with margin
PENDING = ("Pending", "InProgress", "Delayed", "Cancelling")
MARKER = re.compile(r"@@[A-Z_]+(=[A-Za-z0-9_.-]*)?( [A-Z_]+=[A-Za-z0-9_.-]*)*")
COMMENT = re.compile(r"[A-Za-z0-9 ._:=/-]{1,100}")
INSTANCE = re.compile(r"i-[0-9a-f]{8,17}")
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
DATABASE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class BoxError(RuntimeError):
    def __init__(self, code: str, table: str = "", detail: str = ""):
        super().__init__(code + (f" table={table}" if table else "") + (f" detail={detail}" if detail else ""))
        self.code = code
        self.table = table
        self.detail = detail


class Ssm(Protocol):
    def send_command(self, **kwargs: Any) -> dict: ...

    def get_command_invocation(self, **kwargs: Any) -> dict: ...

    def describe_instance_information(self, **kwargs: Any) -> dict: ...


class Ec2(Protocol):
    def describe_instances(self, **kwargs: Any) -> dict: ...

    def start_instances(self, **kwargs: Any) -> dict: ...


def _last_marker(out: str) -> str:
    """The last stdout line when it is one of the box script's own '@@' markers, else '' (output can quote data)."""
    lines = out.strip().splitlines()
    return lines[-1] if lines and MARKER.fullmatch(lines[-1]) else ""


def _aws_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


class Box:
    def __init__(self, ssm: Ssm, ec2: Ec2, instance_id: str, bucket: str, stage_db: str = "oregano_stage",
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        for name, value, pattern in (("instance_id", instance_id, INSTANCE), ("bucket", bucket, BUCKET),
                                     ("stage_db", stage_db, DATABASE)):
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise BoxError("BAD_PARAMS", detail=name)
        self._ssm, self._ec2, self._iid = ssm, ec2, instance_id
        self.bucket, self.stage_db = bucket, stage_db
        self._clock, self._sleep = clock, sleep

    # ---- instance ----

    def _state(self) -> str:
        reservations = self._ec2.describe_instances(InstanceIds=[self._iid])["Reservations"]
        return reservations[0]["Instances"][0]["State"]["Name"]

    def _ssm_online(self) -> bool:
        info = self._ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [self._iid]}])
        return any(i.get("PingStatus") == "Online" for i in info.get("InstanceInformationList", []))

    def ensure_running(self) -> None:
        """Running and reachable through SSM within READY_WAIT_S; a stopped box is started (a stopping one once stopped)."""
        deadline = self._clock() + READY_WAIT_S
        while True:
            state = self._state()
            if state in ("terminated", "shutting-down"):
                raise BoxError("BOX_TERMINATED")
            if state == "stopped":
                log.info("box_start instance=%s", self._iid)
                self._ec2.start_instances(InstanceIds=[self._iid])
            elif state == "running" and self._ssm_online():
                return
            if self._clock() >= deadline:
                raise BoxError("BOX_NOT_READY")
            self._sleep(READY_POLL_S)

    # ---- SSM ----

    def run_script(self, script: str, timeout_s: int, comment: str) -> str:
        """Run a shell script as root on the box; its stdout when SSM reports Success. Polls with capped exponential
        backoff until a terminal status or timeout_s + GRACE_S. comment is stored by AWS: ids and words only."""
        if len(script.encode("utf-8")) > MAX_SCRIPT_BYTES:
            raise BoxError("SCRIPT_TOO_LARGE")
        if not COMMENT.fullmatch(comment):
            raise BoxError("BAD_PARAMS", detail="comment")
        sent = self._ssm.send_command(InstanceIds=[self._iid], DocumentName="AWS-RunShellScript", Comment=comment,
                                      TimeoutSeconds=DELIVERY_TIMEOUT_S,
                                      Parameters={"commands": [script], "executionTimeout": [str(timeout_s)]})
        command_id = sent["Command"]["CommandId"]
        deadline = self._clock() + timeout_s + GRACE_S
        delay, missing = POLL_FIRST_S, 0
        while True:
            self._sleep(delay)
            delay = min(delay * 2, POLL_MAX_S)
            try:
                invocation = self._ssm.get_command_invocation(CommandId=command_id, InstanceId=self._iid)
            except ClientError as exc:
                if _aws_code(exc) != "InvocationDoesNotExist":
                    raise
                missing += 1
                if missing > MISSING_RETRIES:
                    raise BoxError("SSM_INVOCATION_MISSING") from exc
                continue
            status, out = invocation["Status"], invocation.get("StandardOutputContent", "")
            if status == "Success":
                return out
            if status not in PENDING:
                log.warning("box_command_failed status=%s", status)
                raise BoxError(f"SSM_{status.upper()}", detail=_last_marker(out))
            if self._clock() >= deadline:
                raise BoxError("SSM_WAIT_EXCEEDED")
