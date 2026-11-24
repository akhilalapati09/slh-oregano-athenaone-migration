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

import base64
import gzip
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.controller import stage_schema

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
LOAD_TIMEOUT_S = 3600
LOCK_WAIT_S = 1800          # for an earlier load still running on the box (flock); within LOAD_TIMEOUT_S
SYNC_ROOT = "/data/sync"    # /data/sync/<run_id>/<batch_id>: the batch's files (PHI) while it loads, removed on exit
PENDING = ("Pending", "InProgress", "Delayed", "Cancelling")
MARKER = re.compile(r"@@[A-Z_]+(=[A-Za-z0-9_.-]*)?( [A-Z_]+=[A-Za-z0-9_.-]*)*")
ERROR_MARKER = re.compile(r"@@ERROR=([A-Z0-9_]+)(?: TABLE=([A-Za-z0-9_.-]+))?(?: ((?:MSG|TYPE)=[A-Za-z0-9_]+))?")
TABLE_MARKER = re.compile(r"@@TABLE=([A-Za-z0-9_]+) LANDED=(\d+) LOADED=(\d+) NULLED=(\d+)")
NULS_MARKER = re.compile(r"@@NULS=(\d+)")
COMMENT = re.compile(r"[A-Za-z0-9 ._:=/-]{1,100}")
INSTANCE = re.compile(r"i-[0-9a-f]{8,17}")
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
DATABASE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_ID_CHARS = 64           # stage.batch_log run_id / batch_id
MAX_FOLDER_CHARS = 128      # client folder inside the bucket

# Appended to stage_schema.py to make the program run on the box (python3 -I build.py <mode> <params>, in the batch
# folder). prepare: checks the file set, rewrites every downloaded file in place as LF-terminated, minimally quoted CSV
# (the runner's EHR files end lines with CRLF; BULK INSERT splits on LF) with NUL characters removed, while counting its
# data records and the NULs dropped - streamed, one line at a time - and writes manifest.json (headers and counts),
# columns.sql and schema.sql. load: manifest.json +
# schema.tsv -> load.sql. A failure prints one '@@ERROR=<code> [TABLE=<name>]' line (or the exception class name), never
# a traceback, and exits 2. Reads only headers and schema text into memory; values only pass through.
DRIVER = r'''

# ---------- box driver (appended by oregon_sync/controller/box.py) ----------
import base64 as _base64
import csv as _csv
import json as _json
import os as _os
import re as _re
import sys as _sys

_SAFE = _re.compile(r"[A-Za-z0-9_.-]+")
_csv.field_size_limit(2 ** 31 - 1)  # document text and notes can exceed the 128 KB default


def _stems(folder):
    names = sorted(_os.listdir(folder))
    unknown = [n for n in names if not n.endswith(".csv")]
    if unknown:
        raise StageSchemaError("LOAD_FILE_SET", unknown[0])
    return [n[:-len(".csv")] for n in names]


class _NulFilter:
    # The file's text lines with every NUL character removed, one line at a time; `dropped` counts them. Python 3.10's
    # csv module refuses NUL ('line contains NUL', lifted only in 3.11), so the parser never sees one on any version.
    def __init__(self, lines):
        self._lines, self.dropped = lines, 0

    def __iter__(self):
        return self

    def __next__(self):
        line = next(self._lines)
        if "\x00" in line:
            self.dropped += line.count("\x00")
            line = line.replace("\x00", "")
        return line


def _rewrite(folder, stem):
    # The file again as LF-terminated, minimally quoted CSV, same values minus NULs; header, data records, NULs dropped.
    # Malformed CSV (strict parsing) fails as LOAD_FILE_SHAPE naming the file, never as a traceback.
    path = _os.path.join(folder, stem + ".csv")
    with open(path, encoding="utf-8", newline="") as src, open(path + ".tmp", "w", encoding="utf-8", newline="") as dst:
        text = _NulFilter(iter(src))
        rows, out = _csv.reader(text, strict=True), _csv.writer(dst, lineterminator="\n", quoting=_csv.QUOTE_MINIMAL)
        try:
            header = next(rows, None)
            if not header:
                raise StageSchemaError("LOAD_FILE_SHAPE", stem)
            out.writerow(header)
            records = 0
            for row in rows:
                if len(row) != len(header):
                    raise StageSchemaError("LOAD_FILE_SHAPE", stem)
                out.writerow(row)
                records += 1
        except _csv.Error:
            raise StageSchemaError("LOAD_FILE_SHAPE", stem) from None
    _os.replace(path + ".tmp", path)
    return {"header": header, "records": records, "nuls": text.dropped}


def _write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _prepare(p):
    pm, ehr = _stems("pm"), _stems("ehr")
    check_file_set(pm, ehr, p["include_reference"], p["expect_ehr"])
    manifest = {"pm": {s: _rewrite("pm", s) for s in pm}, "ehr": {s: _rewrite("ehr", s) for s in ehr}}
    if p["include_reference"]:
        with open("pm/ref__columns.csv", encoding="utf-8", newline="") as fh:
            parse_columns(_csv.reader(fh))
        _write("columns.sql", source_columns_sql(p["run_id"], p["columns"], manifest["pm"]["ref__columns"]["records"]))
    _write("schema.sql", schema_sql(p["run_id"]))
    _write("manifest.json", _json.dumps(manifest))


def _load(p):
    with open("manifest.json", encoding="utf-8") as fh:
        manifest = _json.load(fh)
    files = {k: {s: CsvFile(tuple(f["header"]), f["records"], f["nuls"]) for s, f in v.items()}
             for k, v in manifest.items()}
    with open("schema.tsv", encoding="utf-8") as fh:
        source, existing = parse_schema(fh)
    batch = BatchFiles(p["run_id"], p["batch_id"], tuple(p["patient_ids"]), p["folder"], files["pm"], files["ehr"],
                       p["include_reference"], p["expect_ehr"])
    _write("load.sql", load_sql(batch, source, existing))


def _main(mode, encoded):
    p = _json.loads(_base64.b64decode(encoded))
    if mode not in ("prepare", "load"):
        raise StageSchemaError("STAGE_BAD_MODE")
    (_prepare if mode == "prepare" else _load)(p)
    return 0


if __name__ == "__main__":
    try:
        _sys.exit(_main(*_sys.argv[1:3]))
    except StageSchemaError as exc:
        print(f"@@ERROR={exc.code}" + (f" TABLE={exc.table}" if _SAFE.fullmatch(exc.table) else ""))
    except Exception as exc:
        print(f"@@ERROR=BUILD_FAILED TYPE={type(exc).__name__}")
    _sys.exit(2)
'''


class BoxError(RuntimeError):
    def __init__(self, code: str, table: str = "", detail: str = ""):
        super().__init__(code + (f" table={table}" if table else "") + (f" detail={detail}" if detail else ""))
        self.code = code
        self.table = table
        self.detail = detail


@dataclass(frozen=True)
class LoadCount:
    landed: int   # data records the box counted in the rewritten file; the landing table was checked to hold exactly these
    loaded: int   # rows inserted into staging
    nulled: int   # values that did not convert (always 0 in a committed load: one fails the batch, LOAD_CONVERSION)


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


# ---------- the load script (pure) ----------

def program() -> str:
    """The program shipped to the box: stage_schema.py as it is in this image, plus DRIVER."""
    return Path(stage_schema.__file__).read_text(encoding="utf-8") + DRIVER


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _checked(client: str, run_id: str, batch_id: str, patient_profile_ids: Sequence[int], include_reference: bool,
             expect_ehr: bool, bucket: str, stage_db: str) -> list[int]:
    """Every value that goes into the shell / SQL text, validated; the sorted distinct patient ids."""
    if not keys.is_folder(client) or len(client) > MAX_FOLDER_CHARS:      # the client folder may be a path in the bucket
        raise BoxError("BAD_PARAMS", detail="client")
    for name, value in (("run_id", run_id), ("batch_id", batch_id)):
        if not keys.is_id(value) or len(value) > MAX_ID_CHARS:
            raise BoxError("BAD_PARAMS", detail=name)
    for name, value, pattern in (("bucket", bucket, BUCKET), ("stage_db", stage_db, DATABASE)):
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise BoxError("BAD_PARAMS", detail=name)
    for name, value in (("include_reference", include_reference), ("expect_ehr", expect_ehr)):
        if not isinstance(value, bool):
            raise BoxError("BAD_PARAMS", detail=name)
    ids = patient_profile_ids
    if not isinstance(ids, (list, tuple)) or not ids or any(type(i) is not int or not 0 < i < 2 ** 63 for i in ids):
        raise BoxError("BAD_PARAMS", detail="patient_profile_ids")
    return sorted(set(ids))


def load_script(bucket: str, client: str, run_id: str, batch_id: str, patient_profile_ids: Sequence[int],
                include_reference: bool, stage_db: str, expect_ehr: bool = True) -> str:
    """The one shell script that loads a batch on the box (as root, through SSM): take the load lock, remove stale batch
    folders (a killed load never ran its trap), download the batch's pm/ and ehr/ files into a private folder removed on
    exit, gunzip, let the shipped program check the file set and rewrite + count every file, (first batch: refresh the
    run's source schema), build load.sql and run it with sqlcmd -b; prints only the '@@' markers. Holds ids, table names
    and patient ids."""
    ids = _checked(client, run_id, batch_id, patient_profile_ids, include_reference, expect_ehr, bucket, stage_db)
    prefix = f"s3://{bucket}/{keys.batch_prefix(client, run_id, batch_id)}"
    params = {"run_id": run_id, "batch_id": batch_id, "patient_ids": ids, "include_reference": include_reference,
              "expect_ehr": expect_ehr, "folder": f"{SYNC_ROOT}/{run_id}/{batch_id}",
              "columns": f"{SYNC_ROOT}/{run_id}/_columns.csv"}
    code = _b64(gzip.compress(program().encode("utf-8"), mtime=0))
    sqlcmd = f'{SQLCMD} -b -x -I -d {stage_db} -h -1 -W -i "$1" > "$2" 2>&1'
    on_error = ('m=$(grep -m1 -oE "^@@ERROR=[A-Z_]+( TABLE=[A-Za-z0-9_]+)?" "$2" || true); [ -n "$m" ] && fail "${m#@@ERROR=}"; '
                'n=$(grep -m1 -o "Msg [0-9]*" "$2" | tr -dc 0-9 || true); fail "SQL_FAILED MSG=${n:-0}"')
    exclude = "" if include_reference else " --exclude 'ref_*'"
    reference = ['install -m 0640 -o root -g mssql pm/ref__columns.csv "$R/_columns.csv" '
                 '|| fail "LOAD_FILE_SET TABLE=ref__columns"'] if include_reference else []
    columns = ["sql columns.sql columns.out"] if include_reference else []
    return "\n".join([
        "set -euo pipefail",
        "umask 077",
        f"S={SYNC_ROOT}",
        f"R=$S/{run_id}",
        f"D=$R/{batch_id}",
        'fail() { echo "@@ERROR=$1"; exit 1; }',
        f'sql() {{ {sqlcmd} || {{ {on_error}; }}; }}',
        'install -d -m 0750 -o root -g mssql "$S" "$R"',
        'exec 9> "$S/.load.lock"',  # one load at a time, also across a controller restart mid-load
        f"flock -w {LOCK_WAIT_S} 9 || fail BOX_BUSY",
        # every batch folder: PHI of killed loads too
        'find "$S" -mindepth 2 -maxdepth 2 -type d -exec rm -rf -- {} + || fail STALE_CLEANUP_FAILED',
        "trap 'rm -rf -- \"$D\"' EXIT",
        'install -d -m 0700 -o mssql -g mssql "$D" "$D/pm" "$D/ehr"',
        f'aws s3 cp --recursive --only-show-errors{exclude} "{prefix}pm/" "$D/pm/" || fail S3_COPY_FAILED',
        f'aws s3 cp --recursive --only-show-errors "{prefix}ehr/" "$D/ehr/" || fail S3_COPY_FAILED',
        "find \"$D\" -type f -name '*.csv.gz' -exec gunzip -f -- {} + || fail GUNZIP_FAILED",
        'cd "$D"',
        f"echo {code} | base64 -d | gunzip > build.py",
        f"P={_b64(json.dumps(params, separators=(',', ':')).encode('ascii'))}",
        "python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || fail PYTHON_TOO_OLD",
        'python3 -I build.py prepare "$P"',
        *reference,
        'chown -R mssql:mssql "$D"',  # BULK INSERT reads the rewritten files as the mssql user
        SA_ENV,
        *columns,
        "sql schema.sql schema.tsv",
        'python3 -I build.py load "$P"',
        "sql load.sql load.out",
        "unset SQLCMDPASSWORD",
        "grep '^@@' load.out",
    ]) + "\n"


def parse_nuls(out: str) -> int:
    """The '@@NULS=<n>' line of a load: NUL characters the box removed from the batch's files (not an error). Every
    complete load prints it, so a missing line is LOAD_INCOMPLETE, never silently 0."""
    found = [int(m[1]) for m in map(NULS_MARKER.fullmatch, (line.strip() for line in out.splitlines())) if m]
    if len(found) != 1:
        raise BoxError("LOAD_INCOMPLETE", detail="NULS")
    return found[0]


def parse_load_output(out: str, include_reference: bool) -> dict[str, LoadCount]:
    """The '@@TABLE=' lines of a load -> {table: LoadCount}. No '@@DONE', or a PM table (reference tables too when
    include_reference) without its line -> LOAD_INCOMPLETE; landed != loaded -> LOAD_ROW_MISMATCH."""
    lines = [line.strip() for line in out.splitlines()]
    counts = {m[1]: LoadCount(int(m[2]), int(m[3]), int(m[4])) for m in map(TABLE_MARKER.fullmatch, lines) if m}
    if "@@DONE" not in lines:
        raise BoxError("LOAD_INCOMPLETE")
    for spec in stage_schema.TABLES:
        if spec.table not in counts and (include_reference or spec.kind != stage_schema.REFERENCE):
            raise BoxError("LOAD_INCOMPLETE", spec.table)
    for table, count in counts.items():
        if count.landed != count.loaded:
            raise BoxError("LOAD_ROW_MISMATCH", table)
    return counts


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

    # ---- load ----

    def load_batch(self, client: str, run_id: str, batch_id: str, patient_profile_ids: Sequence[int],
                   include_reference: bool, expect_ehr: bool = True) -> dict[str, LoadCount]:
        """Load one extract batch into the staging database in one transaction (see load_script and
        stage_schema.load_sql). Idempotent: loading the same batch again replaces the same rows. A failure on the box
        raises BoxError with the box's code and table (LOAD_FILE_SET, LOAD_FILE_ROWS, LOAD_CONVERSION, STAGE_SCHEMA_DRIFT,
        SQL_FAILED, ...). expect_ehr=False: the batch's EHR step had nothing to extract, so no EHR file is required."""
        script = load_script(self.bucket, client, run_id, batch_id, patient_profile_ids, include_reference, self.stage_db,
                             expect_ehr)
        try:
            out = self.run_script(script, LOAD_TIMEOUT_S, f"oregon-sync stage load {run_id} {batch_id}"[:100])
        except BoxError as exc:
            m = ERROR_MARKER.fullmatch(exc.detail)
            if m is None:
                raise
            log.warning("stage_load_failed run=%s batch=%s code=%s table=%s", run_id, batch_id, m[1], m[2] or "")
            raise BoxError(m[1], m[2] or "", m[3] or "") from exc
        counts, nuls = parse_load_output(out, include_reference), parse_nuls(out)
        log.info("stage_load run=%s batch=%s tables=%d rows=%d nuls_dropped=%d", run_id, batch_id, len(counts),
                 sum(c.loaded for c in counts.values()), nuls)
        return counts
