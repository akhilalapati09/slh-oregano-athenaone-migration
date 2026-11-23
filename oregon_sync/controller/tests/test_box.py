"""Unit tests for oregon_sync/controller/box.py. No AWS: SSM and EC2 are in-memory fakes, time is injected; the load script is
checked as text and its box-side program is run locally on synthetic files (headers and schema rows only).
   py -m pytest oregon_sync/controller/tests/test_box.py -q"""
from __future__ import annotations

import ast
import base64
import csv
import gzip
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from oregon_sync.controller import box, stage_schema
from oregon_sync.controller.box import Box, BoxError
from oregon_sync.controller.tests import test_stage_schema as tss

ROOT = Path(__file__).resolve().parents[3]
IID = "i-0123456789abcdef0"
BUCKET = "test-sync-bucket"
SECRET = "TESTPATIENT"  # synthetic row value: must never reach a script, a comment, an error or the SQL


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


# ---------- load_script ----------

def script(**overrides) -> str:
    args = {"bucket": BUCKET, "client": "acme", "run_id": "r1", "batch_id": "b0001", "patient_profile_ids": [1002, 1001],
            "include_reference": True, "stage_db": "oregano_stage", **overrides}
    return box.load_script(**args)


def decoded(text: str) -> tuple[str, dict]:
    """(the program the script ships, its parameters) - decoded from the script text."""
    code = re.search(r"^echo ([A-Za-z0-9+/=]+) \| base64 -d \| gunzip > build\.py$", text, re.M).group(1)
    params = re.search(r"^P=([A-Za-z0-9+/=]+)$", text, re.M).group(1)
    return gzip.decompress(base64.b64decode(code)).decode("utf-8"), json.loads(base64.b64decode(params))


def test_load_script_is_strict_shell_with_a_private_folder_removed_on_exit():
    text = script()
    lines = text.splitlines()
    assert lines[0] == "set -euo pipefail" and lines[1] == "umask 077"
    assert "S=/data/sync" in lines and "R=$S/r1" in lines and "D=$R/b0001" in lines
    trap = lines.index("trap 'rm -rf -- \"$D\"' EXIT")
    assert trap < next(i for i, line in enumerate(lines) if line.startswith("aws s3 cp"))
    assert 'install -d -m 0700 -o mssql -g mssql "$D" "$D/pm" "$D/ehr"' in lines  # PHI: readable by SQL Server only


def test_load_script_takes_the_lock_then_removes_every_stale_batch_folder():
    """A load killed by an SSM timeout / reboot never ran its EXIT trap: its PHI folder is removed by the next load, once
    the lock proves no other load is running. Run-level _columns.csv files (depth 2, files) are kept."""
    lines = script().splitlines()
    lock = lines.index(f"flock -w {box.LOCK_WAIT_S} 9 || fail BOX_BUSY")
    stale = lines.index('find "$S" -mindepth 2 -maxdepth 2 -type d -exec rm -rf -- {} + || fail STALE_CLEANUP_FAILED')
    assert lines[lock - 1] == 'exec 9> "$S/.load.lock"'
    assert lock < stale < lines.index("trap 'rm -rf -- \"$D\"' EXIT") < lines.index(
        'install -d -m 0700 -o mssql -g mssql "$D" "$D/pm" "$D/ehr"')
    assert box.LOCK_WAIT_S < box.LOAD_TIMEOUT_S


def test_load_script_downloads_unpacks_prepares_and_loads_in_order():
    text = script()
    prefix = f"s3://{BUCKET}/acme/sync/r1/batches/b0001/"
    assert f'aws s3 cp --recursive --only-show-errors "{prefix}pm/" "$D/pm/" || fail S3_COPY_FAILED' in text
    assert f'aws s3 cp --recursive --only-show-errors "{prefix}ehr/" "$D/ehr/" || fail S3_COPY_FAILED' in text
    assert "find \"$D\" -type f -name '*.csv.gz' -exec gunzip -f -- {} + || fail GUNZIP_FAILED" in text
    lines = text.splitlines()
    guard = lines.index("python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || fail PYTHON_TOO_OLD")
    prepare, load = lines.index('python3 -I build.py prepare "$P"'), lines.index('python3 -I build.py load "$P"')
    install = lines.index('install -m 0640 -o root -g mssql pm/ref__columns.csv "$R/_columns.csv" '
                          '|| fail "LOAD_FILE_SET TABLE=ref__columns"')
    chown, password = lines.index('chown -R mssql:mssql "$D"'), lines.index(box.SA_ENV)
    assert guard < prepare < install < chown < password < lines.index("sql columns.sql columns.out") < load
    assert [line for line in lines if line.startswith("python3 -I")] == [lines[prepare], lines[load]]
    assert [line for line in lines if line.startswith("sql ")] == [
        "sql columns.sql columns.out", "sql schema.sql schema.tsv", "sql load.sql load.out"]
    assert lines[-2:] == ["unset SQLCMDPASSWORD", "grep '^@@' load.out"]


def test_load_script_without_reference_skips_reference_files_and_the_schema_reload():
    text = script(include_reference=False)
    assert "--exclude 'ref_*'" in text and "_columns.csv" not in text and "columns.sql" not in text
    assert "build.py prepare" in text and "build.py load" in text and "sql schema.sql schema.tsv" in text


def test_load_script_runs_sqlcmd_with_the_box_password_convention_and_never_prints_it():
    text = script()
    assert text.count(box.SA_ENV) == 1
    assert f'{box.SQLCMD} -b -x -I -d oregano_stage -h -1 -W -i "$1" > "$2" 2>&1' in text
    without_sa_env = text.replace(box.SA_ENV, "")
    assert "SQLCMDPASSWORD" not in without_sa_env.replace("unset SQLCMDPASSWORD", "")
    assert "secretsmanager" not in without_sa_env and "-P " not in text


def test_load_script_ships_the_stage_schema_program_and_only_ids_as_parameters():
    program, params = decoded(script(expect_ehr=False))
    assert program.startswith(Path(stage_schema.__file__).read_text(encoding="utf-8")) and program.endswith(box.DRIVER)
    assert params == {"run_id": "r1", "batch_id": "b0001", "patient_ids": [1001, 1002], "include_reference": True,
                      "expect_ehr": False, "folder": "/data/sync/r1/b0001", "columns": "/data/sync/r1/_columns.csv"}
    ast.parse(program, feature_version=(3, 10))


def test_driver_imports_what_it_uses():
    tree = ast.parse(box.DRIVER)
    imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert {"_re", "_csv", "_json", "_os", "_sys", "_base64"} <= imported
    assert not re.search(r"(?<![\w.])re\.", box.DRIVER)  # never stage_schema's module-level `re`


def test_load_script_is_deterministic_and_fits_ssm_with_a_full_batch():
    ids = list(range(10**12, 10**12 + 500))
    assert script(patient_profile_ids=ids) == script(patient_profile_ids=ids)
    assert len(script(patient_profile_ids=ids).encode("utf-8")) < box.MAX_SCRIPT_BYTES


HOSTILE = ['"; rm -rf /', "a'b", "$(reboot)", "`id`", "a b", "a;b", "../x", "", "x" * 65]


@pytest.mark.parametrize("field", ["client", "run_id", "batch_id"])
@pytest.mark.parametrize("value", HOSTILE)
def test_load_script_refuses_hostile_ids_before_building_anything(field, value):
    with pytest.raises(BoxError) as info:
        script(**{field: value})
    assert (info.value.code, info.value.detail) == ("BAD_PARAMS", field)
    assert value not in str(info.value) or value == ""


@pytest.mark.parametrize("ids", [[], [True], ["1001"], [0], [-5], [1.0], [2**63], "1001"])
def test_load_script_refuses_anything_but_positive_int_patient_ids(ids):
    with pytest.raises(BoxError) as info:
        script(patient_profile_ids=ids)
    assert (info.value.code, info.value.detail) == ("BAD_PARAMS", "patient_profile_ids")


@pytest.mark.parametrize("field, value", [("bucket", '"; rm -rf /'), ("bucket", "$(id)"), ("stage_db", "x]; DROP--"),
                                          ("include_reference", "yes"), ("expect_ehr", 1)])
def test_load_script_refuses_unsafe_settings(field, value):
    with pytest.raises(BoxError) as info:
        script(**{field: value})
    assert (info.value.code, info.value.detail) == ("BAD_PARAMS", field)


# ---------- the shipped program, run locally on synthetic files ----------

PM_RECORDS, EHR_RECORDS = 3, 3
# As the signed-off runner writes it (csv.writer default: CRLF): a quoted last field with a comma, an empty last field,
# a quoted line break inside a value.
EHR_CRLF = b'HDID,NAME,DESCRIPTION\r\n1,BP SYSTOLIC,"a, b"\r\n2,x,\r\n3,"multi\r\nline",z\r\n'
EHR_LF = b'HDID,NAME,DESCRIPTION\n1,BP SYSTOLIC,"a, b"\n2,x,\n3,"multi\r\nline",z\n'


def _write_csv(path: Path, rows, lineterminator="\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh, lineterminator=lineterminator).writerows(rows)


def _box_folder(tmp_path: Path, include_reference=True, ehr=True) -> Path:
    """tmp/r1/b0001 laid out as on the box after download + gunzip; every data value is a synthetic marker value."""
    folder = tmp_path / "r1" / "b0001"
    for stem, header in tss.pm_headers(include_reference).items():
        rows = tss.columns_rows() if stem == "ref__columns" else [header] + [[SECRET] * len(header)] * PM_RECORDS
        _write_csv(folder / "pm" / f"{stem}.csv", rows)
    (folder / "ehr").mkdir(parents=True, exist_ok=True)
    if ehr:
        _write_csv(folder / "ehr" / "EHR_S01_problems.csv",
                   [tss.EHR_HEADERS["EHR_S01_problems"]] + [[SECRET] * 4] * EHR_RECORDS, lineterminator="\r\n")
        (folder / "ehr" / "EHR_S05_vitals_B.csv").write_bytes(EHR_CRLF)
    schema = ["\t".join(["S", *(v.replace("\\N", "") for v in row)]) for row in tss.columns_rows()[1:]]
    (folder / "schema.tsv").write_text("\n".join(schema) + "\n", encoding="utf-8")
    return folder


def _run_program(text: str, folder: Path, mode: str) -> subprocess.CompletedProcess:
    program, _ = decoded(text)
    (folder / "build.py").write_text(program, encoding="utf-8")
    encoded = re.search(r"^P=(\S+)$", text, re.M).group(1)
    return subprocess.run([sys.executable, "-I", "build.py", mode, encoded], cwd=folder, capture_output=True, text=True,
                          timeout=60)


def _prepared(tmp_path: Path, text: str | None = None, **folder_kwargs) -> Path:
    folder, text = _box_folder(tmp_path, **folder_kwargs), text or script()
    for mode in ("prepare", "load"):
        done = _run_program(text, folder, mode)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", ""), mode
    return folder


def test_box_program_renders_the_sql_files_from_the_rewritten_and_counted_files(tmp_path):
    folder = _prepared(tmp_path)
    columns_records = len(tss.columns_rows()) - 1
    assert (folder / "columns.sql").read_text(encoding="utf-8") == stage_schema.source_columns_sql(
        "r1", "/data/sync/r1/_columns.csv", columns_records)
    assert (folder / "schema.sql").read_text(encoding="utf-8") == stage_schema.schema_sql("r1")
    pm_files = tss.files(tss.pm_headers(), PM_RECORDS)
    pm_files["ref__columns"] = stage_schema.CsvFile(tuple(tss.HEADER), columns_records)
    expected = stage_schema.load_sql(tss.batch(patient_ids=(1001, 1002), pm=pm_files, ehr=tss.files(tss.EHR_HEADERS, 3)),
                                     tss.source_schema(), {})
    assert (folder / "load.sql").read_text(encoding="utf-8") == expected
    assert not any(SECRET in p.read_text(encoding="utf-8") for p in folder.glob("*.sql"))
    assert SECRET not in (folder / "manifest.json").read_text(encoding="utf-8")


def test_box_program_rewrites_crlf_ehr_files_so_the_last_field_loads_clean(tmp_path):
    """The runner's CRLF files would leave a trailing CR in every last field under ROWTERMINATOR 0x0a."""
    folder = _prepared(tmp_path)
    assert (folder / "ehr" / "EHR_S05_vitals_B.csv").read_bytes() == EHR_LF
    rewritten = (folder / "ehr" / "EHR_S01_problems.csv").read_bytes()
    assert b"\r" not in rewritten and rewritten.count(b"\n") == 1 + EHR_RECORDS
    sql = (folder / "load.sql").read_text(encoding="utf-8")
    assert "IF (SELECT COUNT_BIG(*) FROM land.[ehr_s05_vitals_b]) <> 3 THROW 50003, " \
           "N'@@ERROR=LOAD_FILE_ROWS TABLE=ehr_s05_vitals_b', 1;" in sql
    assert f"FROM land.[PatientVisit]) <> {PM_RECORDS} THROW 50003" in sql


def test_box_program_rewrites_pm_files_unchanged_in_content_and_keeps_long_values(tmp_path):
    folder = _box_folder(tmp_path)
    long_text = "y" * 200_000  # over the csv module's default field limit
    _write_csv(folder / "pm" / "Employer.csv", [["EmployerId", "Name"], ["1", long_text], ["2", ""], ["3", r"\N"]])
    assert _run_program(script(), folder, "prepare").returncode == 0
    assert (folder / "pm" / "Employer.csv").read_bytes() == f'EmployerId,Name\n1,{long_text}\n2,\n3,\\N\n'.encode()
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["pm"]["Employer"]["records"] == 3


@pytest.mark.parametrize("change, marker", [
    (lambda f: (f / "pm" / "PatientRace.csv").unlink(), "@@ERROR=LOAD_FILE_SET TABLE=PatientRace"),
    (lambda f: (f / "pm" / "notes.txt").write_text(SECRET, encoding="utf-8"), "@@ERROR=LOAD_FILE_SET TABLE=notes.txt"),
    (lambda f: [p.unlink() for p in (f / "ehr").iterdir()], "@@ERROR=LOAD_FILE_SET TABLE=ehr"),
    (lambda f: (f / "pm" / "Employer.csv").write_text("EmployerId,Name\n1\n", encoding="utf-8"),
     "@@ERROR=LOAD_FILE_SHAPE TABLE=Employer"),
    (lambda f: (f / "pm" / "Employer.csv").write_text("", encoding="utf-8"), "@@ERROR=LOAD_FILE_SHAPE TABLE=Employer"),
    (lambda f: _write_csv(f / "pm" / "ref__columns.csv", [["TABLE_NAME", "COLUMN_NAME"], ["T", "A"]]),
     "@@ERROR=STAGE_COLUMNS_INVALID"),
])
def test_box_program_prepare_refuses_a_batch_it_cannot_load_exactly(tmp_path, change, marker):
    folder = _box_folder(tmp_path)
    change(folder)
    done = _run_program(script(), folder, "prepare")
    assert (done.returncode, done.stdout.strip(), done.stderr) == (2, marker, "")
    assert not (folder / "manifest.json").exists() and SECRET not in done.stdout


def test_box_program_drops_nul_characters_while_rewriting_and_counts_them(tmp_path):
    """Python 3.10's csv module refuses NUL ('line contains NUL'); the driver filters NULs out before the parser sees
    them. Asserted on the rewritten bytes, so it does not depend on this interpreter's own NUL tolerance (3.13 here)."""
    folder = _box_folder(tmp_path)
    raw = b'EmployerId,Name\n1,"TEST\x00 EMPLOYER, A"\n2,PLAIN\x00\x00\n3,clean\n'
    (folder / "pm" / "Employer.csv").write_bytes(raw)
    done = _run_program(script(), folder, "prepare")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert (folder / "pm" / "Employer.csv").read_bytes() == b'EmployerId,Name\n1,"TEST EMPLOYER, A"\n2,PLAIN\n3,clean\n'
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["pm"]["Employer"]["nuls"], manifest["pm"]["Employer"]["records"]) == (3, 3)
    assert sum(f["nuls"] for files in manifest.values() for f in files.values()) == 3
    assert _run_program(script(), folder, "load").returncode == 0
    sql = (folder / "load.sql").read_text(encoding="utf-8")
    assert sql.index("COMMIT TRANSACTION;") < sql.index("SELECT N'@@NULS=3';") < sql.index("SELECT N'@@DONE';")


def test_box_program_maps_a_malformed_csv_file_to_load_file_shape_naming_it(tmp_path):
    folder = _box_folder(tmp_path)
    (folder / "pm" / "Employer.csv").write_bytes(b'EmployerId,Name\n1,"bad"quote\n')
    done = _run_program(script(), folder, "prepare")
    assert (done.returncode, done.stdout.strip(), done.stderr) == (2, "@@ERROR=LOAD_FILE_SHAPE TABLE=Employer", "")


def test_box_program_accepts_an_empty_ehr_prefix_when_none_was_expected(tmp_path):
    folder = _prepared(tmp_path, script(expect_ehr=False), ehr=False)
    assert "ehr." not in (folder / "load.sql").read_text(encoding="utf-8")


def test_load_batch_is_delete_then_insert_in_one_transaction(tmp_path):
    sql = (_prepared(tmp_path) / "load.sql").read_text(encoding="utf-8")
    assert sql.count("BEGIN TRANSACTION;") == 1 and sql.count("COMMIT TRANSACTION;") == 1
    assert sql.index("SET XACT_ABORT ON;") < sql.index("BEGIN TRANSACTION;")
    begin, commit = sql.index("BEGIN TRANSACTION;"), sql.index("COMMIT TRANSACTION;")
    owner_deletes = [(m.start(), m.group(1)) for m in re.finditer(r"DELETE t FROM dbo\.\[(\w+)\] t\n WHERE .*?#batch_ids", sql,
                                                                    re.S)]
    order = [t for _, t in owner_deletes]
    assert order.index("PatientVisitDiags") < order.index("PatientVisit") and order[-1] == "PatientProfile"
    assert order.index("PatientVisitProcs") < order.index("PatientVisit")
    for spec in stage_schema.TABLES:
        insert = sql.index(f"INSERT dbo.[{spec.table}] (")
        key_delete = sql.index(f"DELETE t FROM dbo.[{spec.table}] t WHERE t.[{spec.key}] IN")
        assert begin < key_delete < insert < commit, spec.table
        assert all(p < insert for p, _ in owner_deletes), spec.table
    for table in ("ehr_s01_problems", "ehr_s05_vitals_b"):
        assert begin < sql.index(f"FROM ehr.[{table}]") < sql.index(f"INSERT ehr.[{table}]") < commit


def test_box_program_reports_drift_as_a_marker_and_writes_no_load_script(tmp_path):
    folder = _box_folder(tmp_path)
    assert _run_program(script(), folder, "prepare").returncode == 0
    with open(folder / "schema.tsv", "a", encoding="utf-8") as fh:
        fh.write("E\tdbo.PatientVisit\tPatientVisitId\t1\tint\t\t10\t0\t\tYES\n")  # staging lacks PatientProfileId
    done = _run_program(script(), folder, "load")
    assert done.returncode == 2 and done.stdout.strip().splitlines()[-1] == "@@ERROR=STAGE_SCHEMA_DRIFT TABLE=PatientVisit"
    assert not (folder / "load.sql").exists() and SECRET not in done.stdout + done.stderr


def test_box_program_unexpected_failure_reports_the_exception_class_only(tmp_path):
    folder = _box_folder(tmp_path)
    assert _run_program(script(), folder, "prepare").returncode == 0
    (folder / "schema.tsv").unlink()
    done = _run_program(script(), folder, "load")
    assert (done.returncode, done.stdout.strip(), done.stderr) == (2, "@@ERROR=BUILD_FAILED TYPE=FileNotFoundError", "")


# ---------- load_batch and its markers ----------

def markers(include_reference=True, **override) -> str:
    tables = [s.table for s in stage_schema.TABLES if include_reference or s.kind != stage_schema.REFERENCE]
    lines = [f"@@TABLE={t} LANDED={override.get(t, (3, 3, 0))[0]} LOADED={override.get(t, (3, 3, 0))[1]} "
             f"NULLED={override.get(t, (3, 3, 0))[2]}" for t in tables]
    return "\n".join(["", *lines, "@@TABLE=ehr_s01_problems LANDED=2 LOADED=2 NULLED=0", "@@NULS=0", "@@DONE", ""])


def test_parse_nuls_reads_the_dropped_nul_count_and_requires_the_marker():
    assert box.parse_nuls(markers().replace("@@NULS=0", "@@NULS=7")) == 7
    assert box.parse_nuls(markers()) == 0
    with pytest.raises(BoxError, match="LOAD_INCOMPLETE"):
        box.parse_nuls(markers().replace("@@NULS=0\n", ""))


def test_load_batch_without_the_nul_marker_is_incomplete():
    b, _ = _box(FakeSsm([_status("Success", markers().replace("@@NULS=0\n", ""))]))
    with pytest.raises(BoxError, match="LOAD_INCOMPLETE"):
        b.load_batch("acme", "r1", "b0001", [1001], True)


def test_load_batch_logs_the_dropped_nul_count(caplog):
    b, _ = _box(FakeSsm([_status("Success", markers().replace("@@NULS=0", "@@NULS=4"))]))
    with caplog.at_level("INFO", logger="oregon_sync.controller.box"):
        b.load_batch("acme", "r1", "b0001", [1001], True)
    assert "nuls_dropped=4" in caplog.text


def test_parse_load_output_returns_counts_per_table():
    counts = box.parse_load_output(markers(PatientVisit=(5, 5, 2)), include_reference=True)
    assert counts["PatientVisit"] == box.LoadCount(5, 5, 2) and counts["ehr_s01_problems"] == box.LoadCount(2, 2, 0)
    assert len(counts) == len(stage_schema.TABLES) + 1


def test_parse_load_output_without_done_is_incomplete():
    with pytest.raises(BoxError, match="LOAD_INCOMPLETE"):
        box.parse_load_output(markers().replace("@@DONE", ""), include_reference=True)


def test_parse_load_output_missing_pm_table_is_incomplete():
    out = "\n".join(line for line in markers().splitlines() if "Guarantor" not in line)
    with pytest.raises(BoxError) as info:
        box.parse_load_output(out, include_reference=True)
    assert (info.value.code, info.value.table) == ("LOAD_INCOMPLETE", "Guarantor")


def test_parse_load_output_row_mismatch_names_the_table():
    with pytest.raises(BoxError) as info:
        box.parse_load_output(markers(Employer=(4, 3, 0)), include_reference=True)
    assert (info.value.code, info.value.table) == ("LOAD_ROW_MISMATCH", "Employer")


def test_load_batch_runs_one_script_and_returns_the_counts():
    ssm = FakeSsm([_status("Success", markers(include_reference=False))])
    b, _ = _box(ssm)
    counts = b.load_batch("acme", "r1", "b0001", [1001], include_reference=False)
    assert counts["PatientProfile"] == box.LoadCount(3, 3, 0)
    sent, = ssm.sent
    assert sent["Comment"] == "oregon-sync stage load r1 b0001"
    assert sent["Parameters"]["executionTimeout"] == [str(box.LOAD_TIMEOUT_S)]
    assert sent["Parameters"]["commands"] == [script(patient_profile_ids=[1001], include_reference=False)]


def test_load_batch_twice_sends_the_same_script():
    ssm = FakeSsm([_status("Success", markers())])
    b, _ = _box(ssm)
    first = b.load_batch("acme", "r1", "b0001", [1002, 1001], include_reference=True)
    second = b.load_batch("acme", "r1", "b0001", [1001, 1002], include_reference=True)
    assert first == second and ssm.sent[0]["Parameters"] == ssm.sent[1]["Parameters"]


def test_load_batch_keeps_its_positional_signature_and_takes_expect_ehr_by_keyword():
    ssm = FakeSsm([_status("Success", markers())])
    b, _ = _box(ssm)
    b.load_batch("acme", "r1", "b0001", [1001], True)
    b.load_batch("acme", "r1", "b0001", [1001], True, expect_ehr=False)
    assert [decoded(s["Parameters"]["commands"][0])[1]["expect_ehr"] for s in ssm.sent] == [True, False]
    with pytest.raises(BoxError, match="BAD_PARAMS"):
        b.load_batch("acme", "r1", "b0001", [1001], True, expect_ehr="no")


@pytest.mark.parametrize("marker, code, table, detail", [
    ("@@ERROR=STAGE_SCHEMA_DRIFT TABLE=PatientVisit", "STAGE_SCHEMA_DRIFT", "PatientVisit", ""),
    ("@@ERROR=LOAD_ROW_MISMATCH TABLE=Employer", "LOAD_ROW_MISMATCH", "Employer", ""),
    ("@@ERROR=SQL_FAILED MSG=4864", "SQL_FAILED", "", "MSG=4864"),
    ("@@ERROR=BUILD_FAILED TYPE=FileNotFoundError", "BUILD_FAILED", "", "TYPE=FileNotFoundError"),
    ("@@ERROR=S3_COPY_FAILED", "S3_COPY_FAILED", "", ""),
    ("@@ERROR=LOAD_CONVERSION TABLE=PatientVisit", "LOAD_CONVERSION", "PatientVisit", ""),
    ("@@ERROR=LOAD_FILE_ROWS TABLE=ehr_s01_problems", "LOAD_FILE_ROWS", "ehr_s01_problems", ""),
    ("@@ERROR=LOAD_FILE_SET TABLE=ehr", "LOAD_FILE_SET", "ehr", ""),
    ("@@ERROR=PYTHON_TOO_OLD", "PYTHON_TOO_OLD", "", ""),
    ("TESTPATIENT", "SSM_FAILED", "", ""),
])
def test_load_batch_failure_maps_the_box_marker_to_a_typed_error(marker, code, table, detail):
    b, _ = _box(FakeSsm([_status("Failed", f"some output\n{marker}\n")]))
    with pytest.raises(BoxError) as info:
        b.load_batch("acme", "r1", "b0001", [1001], include_reference=False)
    assert (info.value.code, info.value.table, info.value.detail) == (code, table, detail)
    assert "TESTPATIENT" not in str(info.value)


def test_load_batch_refuses_an_oversized_batch_before_sending():
    ssm = FakeSsm([_status("Success")])
    b, _ = _box(ssm)
    with pytest.raises(BoxError, match="SCRIPT_TOO_LARGE"):
        b.load_batch("acme", "r1", "b0001", list(range(10**15, 10**15 + 20000)), include_reference=False)
    assert not ssm.sent


@pytest.mark.parametrize("value", HOSTILE)
def test_load_batch_refuses_hostile_values_before_sending(value):
    ssm = FakeSsm([_status("Success")])
    b, _ = _box(ssm)
    with pytest.raises(BoxError, match="BAD_PARAMS"):
        b.load_batch(value, "r1", "b0001", [1001], include_reference=False)
    assert not ssm.sent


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
