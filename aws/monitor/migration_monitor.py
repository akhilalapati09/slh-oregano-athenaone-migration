"""SLH migration monitor - desktop console for a client migration box (EC2 + SQL Server) over AWS SSM.

Views are read-only. Actions (S3 backup copy, restore, start/restart SQL Server, SQL extracts) ask for confirmation and are
appended to the local audit log. Uses the AWS profile `slh-migration-deployer`. The sa password is read on the box itself
and never reaches this app; the SFTP password is typed only into the box's Session Manager shell.

    python migration_monitor.py                 # GUI
    python migration_monitor.py --selftest      # fetch once, print a summary, exit (no GUI)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
import zlib
import tkinter as tk
import webbrowser
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import boto3
from botocore.config import Config

import client_box

PROFILE = "slh-migration-deployer"
REGION = "us-east-1"
SHARED_BUCKET = client_box.SHARED_BUCKET   # data bucket from storage.json (slh-rpa-intg = testing, slh-rpa = production)
HERE = Path(__file__).resolve().parent
SQL_DIR = HERE.parent.parent / "sql"          # Oregano/sql: library/ (raw_*, map_*) and pm/ (athenaOne import files)
AUDIT_LOG = HERE.parent / "audit-log.md"
SETTINGS = HERE / "settings.json"
ERROR_LOG = HERE / "monitor-errors.log"
APP_ID = "SmartlinkHealth.SLHMigrationMonitor"   # Windows taskbar identity; must equal the shortcuts' AppUserModel.ID
DEFAULT_SFTP_CONFIG = HERE.parent.parent / "config.json"
AWS_CFG = Config(connect_timeout=10, read_timeout=60, retries={"max_attempts": 3, "mode": "standard"})
PROBE_WAIT_S, QUERY_WAIT_S, EXTRACT_WAIT_S = 45, 180, 900
AUTO_REFRESH_S = 60
SSM_OUTPUT_LIMIT = 24000            # SSM returns at most ~24k chars of stdout inline
BOX_DIR = "/opt/slh-migration"
SQLCMD = "/opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C"

# Fetches the sa password on the box into SQLCMDPASSWORD (never printed, never leaves the box).
SA_ENV = (r"""SEC=$(grep SA_SECRET_ARN /etc/slh-migration/restore.env | cut -d"'" -f2); """
          r"""SQLCMDPASSWORD=$(aws secretsmanager get-secret-value --region us-east-1 --secret-id "$SEC" """
          r"""--query SecretString --output text); export SQLCMDPASSWORD""")

# Read-only probe: KEY=VALUE lines plus delimited log sections. Reads metadata and the box's own logs - no PHI.
BOX_PROBE = r"""
S=/var/lib/slh-migration
echo "markers=$(ls -1 $S 2>/dev/null | grep -E '^[A-Z0-9_]+$|\.done$' | tr '\n' ' ')"
echo "mssql=$(systemctl is-active mssql-server)"
echo "lftp=$(pgrep -x lftp >/dev/null && echo running || echo stopped)"
echo "restore_unit=$(systemctl is-active slh-migration-restore 2>/dev/null)"
echo "s3copy_unit=$(systemctl is-active slh-migration-s3copy 2>/dev/null)"
t=$(cat $S/sftp-pull.target 2>/dev/null); echo "pull_target=$t"
[ -n "$t" ] && [ -f "$t" ] && echo "pull_bytes=$(du -B1 "$t" | cut -f1)" && echo "pull_apparent=$(stat -c %s "$t")"
pt=$(grep -o 'download complete: [0-9]*' /var/log/slh-migration-sftp-pull.log 2>/dev/null | tail -1 | awk '{print $3}')
[ -n "$pt" ] && echo "pull_total=$pt"
cp=$(pgrep -f "aws s3 cp" | head -1)
[ -n "$cp" ] && echo "s3copy_read=$(awk '/^rchar/ {print $2}' /proc/$cp/io 2>/dev/null)"
src=$(grep -o 'copy start [^ ]*' /var/log/slh-migration-s3copy.log 2>/dev/null | tail -1 | cut -d' ' -f3)
[ -n "$src" ] && [ -f "$src" ] && echo "s3copy_total=$(stat -c %s "$src")"
for m in /data /restore; do
  mountpoint -q $m && df -B1 --output=size,used,avail $m | tail -1 | awk -v m=$m '{print "disk_"m"="$1","$2","$3}'
done
find /restore /data/extracts -maxdepth 3 -type f ! -name '*.lftp-pget-status' ! -name '.extract.*' \
     -printf 'file=%p|%s|%TY-%Tm-%Td %TH:%TM\n' 2>/dev/null | sort
echo "uptime=$(cut -d. -f1 /proc/uptime)"
if systemctl is-active --quiet mssql-server; then
  __SA_ENV__
  __SQLCMD__ -b -h -1 -W -s '|' -Q "SET NOCOUNT ON;
    SELECT 'db=' + d.name COLLATE DATABASE_DEFAULT + '|' + d.state_desc COLLATE DATABASE_DEFAULT + '|'
         + CASE d.is_read_only WHEN 1 THEN 'READ_ONLY' ELSE 'READ_WRITE' END
         + '|' + CAST(CAST(SUM(f.size) * 8.0 / 1024 AS decimal(12,1)) AS varchar(20))
    FROM sys.databases d JOIN sys.master_files f ON f.database_id = d.database_id
    WHERE d.database_id > 4 GROUP BY d.name, d.state_desc, d.is_read_only;
    SELECT 'restore_pct=' + CAST(CAST(percent_complete AS int) AS varchar(5)) FROM sys.dm_exec_requests
    WHERE command LIKE 'RESTORE%';
    SELECT 'sqlver=' + CAST(SERVERPROPERTY('ProductVersion') AS varchar(20)) COLLATE DATABASE_DEFAULT + ' '
         + CAST(SERVERPROPERTY('Edition') AS varchar(40)) COLLATE DATABASE_DEFAULT;" 2>&1
  unset SQLCMDPASSWORD
fi
for f in bootstrap sftp-pull s3copy restore extract; do
  echo "@@LOG $f"; tail -n 80 /var/log/slh-migration-$f.log 2>/dev/null
done
""".replace("__SA_ENV__", SA_ENV).replace("__SQLCMD__", SQLCMD)

FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC|EXECUTE|GRANT|REVOKE|DENY|BACKUP|RESTORE|SHUTDOWN|"
    r"DBCC|KILL|RECONFIGURE|OPENROWSET|OPENQUERY|OPENDATASOURCE|BULK|INTO|SP_CONFIGURE|XP_\w+)\b", re.IGNORECASE)


# ---------------------------------------------------------------- pure helpers (unit-testable, no AWS / UI)
def read_only_sql(sql: str) -> tuple[bool, str]:
    """Allow only read statements: strips comments and string literals, then rejects write/admin keywords.
    'INTO' is blocked to stop SELECT ... INTO. The restored database is also READ_ONLY on the server."""
    s = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    s = re.sub(r"--[^\n]*", " ", s)
    s = re.sub(r"N?'(?:[^']|'')*'", "''", s)
    if not s.strip():
        return False, "empty query"
    m = FORBIDDEN_SQL.search(s)
    return (False, f"'{m.group(1).upper()}' is not allowed - read-only queries only") if m else (True, "")


def within_scope(uri: str, allowed: str) -> bool:
    """True when the S3 URI is inside the folder the box role may write to."""
    return bool(allowed) and uri.startswith(allowed) and ".." not in uri


def s3_split(uri: str) -> tuple[str, str]:
    """'s3://bucket/a/b' -> ('bucket', 'a/b')."""
    if not uri.startswith("s3://"):
        raise ValueError(f"not an s3:// URI: {uri}")
    bucket, _, key = uri[5:].partition("/")
    return bucket, key


def local_target(folder: str, key: str) -> Path:
    """Local path for a downloaded S3 object: the object's file name only, so a key can never escape the folder."""
    name = key.rsplit("/", 1)[-1]
    if not name or name in (".", ".."):
        raise ValueError(f"no file name in key: {key}")
    return Path(folder) / name


def parse_probe(text: str) -> tuple[dict, list, dict, list]:
    """Probe stdout -> (key/values, databases, logs, files)."""
    box, dbs, logs, files, current = {}, [], {}, [], None
    for line in text.splitlines():
        if line.startswith("@@LOG "):
            current = line[6:].strip()
            logs[current] = []
        elif current:
            logs[current].append(line)
        elif line.startswith("db="):
            name, state, mode, mb = (line[3:].split("|") + ["", "", "", ""])[:4]
            dbs.append({"name": name, "state": state, "mode": mode, "size_mb": mb})
        elif line.startswith("file="):
            parts = line[5:].rsplit("|", 2)                  # path|size|modified (older probes: path|size)
            path, size, modified = (parts + [""])[:3] if len(parts) == 3 else (parts[0], parts[-1], "")
            files.append({"path": path, "size": size, "modified": modified})
        elif "=" in line:
            k, v = line.split("=", 1)
            box[k.strip()] = v.strip()
    return box, dbs, {k: "\n".join(v) for k, v in logs.items()}, files


def human(n) -> str:
    try:
        b = float(n)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return f"{b:,.1f} {unit}"
        b /= 1024
    return "-"


def card_view(state: str, fraction: float | None) -> tuple[str, bool]:
    """Pipeline card -> (badge text, show progress bar). The bar is only for work in progress; finished work shows
    its health."""
    if state == "now":
        return ("RUNNING" + (f"  {fraction * 100:.0f}%" if fraction is not None else ""), True)
    return ({"done": "✓ HEALTHY", "fail": "✗ FAILED"}.get(state, "WAITING"), False)


def overlay_mode(instance_state: str) -> str | None:
    """Instance state -> None (box usable) | 'stopped' (offer Start) | 'transition' (starting / stopping)."""
    if instance_state == "stopped":
        return "stopped"
    if instance_state in ("pending", "stopping"):
        return "transition"
    return None


def ratio(done, total) -> float | None:
    try:
        d, t = float(done), float(total)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, d / t)) if t > 0 else None


def stage_states(box: dict, dbs: list) -> list[tuple[str, str, str, float | None]]:
    """(stage, state, detail, fraction) for the pipeline strip; state in done|now|wait|fail.
    fraction is 0..1 when progress is measurable, None when only 'still moving' is known."""
    m = box.get("markers", "")
    pull = "done" if "SFTP_PULL_DONE" in m else "fail" if "SFTP_PULL_FAILED" in m else \
        "now" if box.get("lftp") == "running" else "wait"
    copy = "done" if "S3_COPY_DONE" in m else "fail" if "S3_COPY_FAILED" in m else \
        "now" if box.get("s3copy_unit") == "active" else "wait"
    rest = "done" if "RESTORE_DONE" in m else "fail" if "RESTORE_FAILED" in m else \
        "now" if box.get("restore_pct") or box.get("restore_unit") == "active" else "wait"
    def frac(state, value):
        return 1.0 if state == "done" else (value if state == "now" else 0.0)
    boot = "done" if "BOOTSTRAP_DONE" in m else "fail" if "BOOTSTRAP_FAILED" in m else "now"
    copy_frac = ratio(box.get("s3copy_read"), box.get("s3copy_total"))
    rest_frac = ratio(box.get("restore_pct"), 100)
    if copy == "now" and copy_frac is not None:
        copy_detail = f"{human(box.get('s3copy_read'))} of {human(box.get('s3copy_total'))}"
    else:
        copy_detail = {"now": "copying...", "done": "done"}.get(copy, "see Actions tab")
    return [
        ("Box ready", boot, box.get("sqlver") or ("SQL Server " + box["mssql"] if box.get("mssql") else "installing"),
         frac(boot, None)),
        ("SFTP download", pull, f"{human(box.get('pull_bytes'))} on disk" if box.get("pull_bytes") else "not started",
         frac(pull, ratio(box.get("pull_bytes"), box.get("pull_total")))),
        ("S3 backup copy", copy, copy_detail, frac(copy, copy_frac)),
        ("Restore", rest, f"{box['restore_pct']}%" if box.get("restore_pct") else
         (dbs[0]["name"] if dbs else "no user database yet"), frac(rest, rest_frac)),
    ]


def load_sftp_defaults(path: Path) -> dict:
    """Non-secret SFTP fields from config.json. Any password field is ignored and never kept in memory."""
    try:
        sftp = json.loads(path.read_text(encoding="utf-8")).get("sftp", {})
    except (OSError, ValueError):
        return {}
    return {"host": sftp.get("host", ""), "user": sftp.get("username", ""), "remote": sftp.get("filepath", ""),
            "port": str(sftp.get("port", 22))}


def log_error(e: BaseException) -> None:
    """Append a traceback to monitor-errors.log (the app runs windowless, so errors are otherwise invisible).
    Tracebacks hold code locations and messages, not query results."""
    import traceback
    try:
        with ERROR_LOG.open("a", encoding="utf-8") as f:
            f.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S}\n{''.join(traceback.format_exception(e))}\n")
    except OSError:
        pass


def audit(action: str, target: str, result: str) -> None:
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    row = f"| {ts} | User (monitor app) | {action} | {target} | {result} |\n".replace("\r", " ")
    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(row)


# ---------------------------------------------------------------- AWS
@dataclass
class Snapshot:
    taken: str = ""
    stack: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)
    instance: dict = field(default_factory=dict)
    box: dict = field(default_factory=dict)
    dbs: list = field(default_factory=list)
    logs: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    error: str = ""


class AwsFacade:
    """Thin boto3 wrapper; every call bounded by timeouts and retries (AWS_CFG)."""

    def __init__(self, profile: str = PROFILE, region: str = REGION) -> None:
        s = boto3.Session(profile_name=profile, region_name=region)
        self.cfn = s.client("cloudformation", config=AWS_CFG)
        self.ec2 = s.client("ec2", config=AWS_CFG)
        self.ssm = s.client("ssm", config=AWS_CFG)
        self.tag = s.client("resourcegroupstaggingapi", config=AWS_CFG)
        self.s3 = s.client("s3", config=AWS_CFG)
        self.sm = s.client("secretsmanager", config=AWS_CFG)

    # ----- new client box (CloudFormation): preview -> create -> progress; preview can be discarded at no cost
    def stack_exists(self, name: str) -> bool:
        try:
            status = self.cfn.describe_stacks(StackName=name)["Stacks"][0]["StackStatus"]
        except self.cfn.exceptions.ClientError as e:
            if "does not exist" in str(e):
                return False
            raise
        return status != "REVIEW_IN_PROGRESS"          # an abandoned preview is not a real stack

    def preview_create(self, spec: client_box.ClientSpec) -> tuple[str, list[dict]]:
        """CREATE change set (nothing is launched yet). Returns (change set id, changes)."""
        name = client_box.standard_names(spec)["Stack"]
        body = (HERE.parent / client_box.TEMPLATE_FILE).read_text(encoding="utf-8")
        cs = self.cfn.create_change_set(
            StackName=name, ChangeSetName=f"create-{datetime.now():%Y%m%d%H%M%S}", ChangeSetType="CREATE",
            TemplateBody=body, Parameters=client_box.stack_parameters(spec), Tags=client_box.stack_tags(spec),
            Capabilities=["CAPABILITY_NAMED_IAM"], Description="migration-monitor: new client box")
        arn = cs["Id"]
        try:
            self.cfn.get_waiter("change_set_create_complete").wait(ChangeSetName=arn,
                                                                   WaiterConfig={"Delay": 5, "MaxAttempts": 60})
        except Exception:
            reason = self.cfn.describe_change_set(ChangeSetName=arn).get("StatusReason", "change set failed")
            self.discard_preview(name, arn)
            raise RuntimeError(reason) from None
        return arn, self.cfn.describe_change_set(ChangeSetName=arn).get("Changes", [])

    def discard_preview(self, stack: str, arn: str) -> None:
        """Delete an unexecuted CREATE change set and the empty REVIEW_IN_PROGRESS stack it leaves behind."""
        try:
            self.cfn.delete_change_set(ChangeSetName=arn)
        finally:
            s = self.cfn.describe_stacks(StackName=stack)["Stacks"][0]
            if s["StackStatus"] == "REVIEW_IN_PROGRESS":
                self.cfn.delete_stack(StackName=stack)

    def execute(self, arn: str) -> None:
        self.cfn.execute_change_set(ChangeSetName=arn)

    def create_progress(self, stack: str) -> tuple[str, int, str]:
        """(stack status, resources created so far, latest failure reason or '')."""
        s = self.cfn.describe_stacks(StackName=stack)["Stacks"][0]["StackStatus"]
        events = self.cfn.describe_stack_events(StackName=stack)["StackEvents"]
        done = {e["LogicalResourceId"] for e in events
                if e["ResourceStatus"] == "CREATE_COMPLETE" and e["ResourceType"] != "AWS::CloudFormation::Stack"}
        fail = next((f"{e['LogicalResourceId']}: {e.get('ResourceStatusReason', '')}" for e in events
                     if e["ResourceStatus"].endswith("FAILED")), "")
        return s, len(done), fail

    def secret(self, arn: str) -> str:
        return self.sm.get_secret_value(SecretId=arn)["SecretString"]

    def leftovers(self, project: str) -> list[str]:
        """ARNs of everything still tagged with this client's Project tag."""
        out = []
        for page in self.tag.get_paginator("get_resources").paginate(TagFilters=[{"Key": "Project", "Values": [project]}]):
            out += [r["ResourceARN"] for r in page.get("ResourceTagMappingList", [])]
        return out

    def list_files(self, uri: str) -> list[tuple[str, int, str]]:
        """(key, size, last-modified) of the objects under an s3:// folder, newest first."""
        bucket, prefix = s3_split(uri)
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            out += [(o["Key"], o["Size"], o["LastModified"].strftime("%Y-%m-%d %H:%M"))
                    for o in page.get("Contents", []) if not o["Key"].endswith("/")]
        return sorted(out, key=lambda r: r[2], reverse=True)

    def download(self, uri: str, dest: Path, progress) -> int:
        """Download to dest via a .part file (renamed only when complete). progress(bytes) is called per chunk."""
        bucket, key = s3_split(uri)
        part = dest.with_name(dest.name + ".part")
        self.s3.download_file(bucket, key, str(part), Callback=progress)
        part.replace(dest)
        return dest.stat().st_size

    def migration_stacks(self) -> list[str]:
        """Found by tag (Workload=data-migration): the deployer may call tag:GetResources, not ListStacks."""
        names, token = set(), ""
        while True:
            r = self.tag.get_resources(TagFilters=[{"Key": "Workload", "Values": ["data-migration"]}],
                                       ResourceTypeFilters=["cloudformation:stack"], PaginationToken=token)
            for m in r["ResourceTagMappingList"]:
                name = m["ResourceARN"].split(":stack/")[1].split("/")[0]
                if name.startswith("slh-migration-") and "-to-" in name:
                    names.add(name)
            token = r.get("PaginationToken", "")
            if not token:
                return sorted(names)

    def stack(self, name: str) -> tuple[dict, dict]:
        s = self.cfn.describe_stacks(StackName=name)["Stacks"][0]
        out = {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}
        out["Status"] = s["StackStatus"]
        return out, {p["ParameterKey"]: p.get("ParameterValue", "") for p in s.get("Parameters", [])}

    def instance(self, iid: str) -> dict:
        i = self.ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
        tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
        return {"id": iid, "state": i["State"]["Name"], "type": i["InstanceType"], "ip": i.get("PrivateIpAddress", "-"),
                "az": i["Placement"]["AvailabilityZone"], "name": tags.get("Name", ""),
                "expires": tags.get("ExpiresOn", ""), "owner": tags.get("Owner", "")}

    def run(self, iid: str, script: str, wait_s: int = PROBE_WAIT_S, comment: str = "migration-monitor") -> tuple[str, str]:
        cid = self.ssm.send_command(InstanceIds=[iid], DocumentName="AWS-RunShellScript", TimeoutSeconds=max(60, wait_s),
                                    Comment=comment[:100], Parameters={"commands": [script],
                                                                       "executionTimeout": [str(wait_s)]})
        cid = cid["Command"]["CommandId"]
        deadline = time.time() + wait_s + 15
        while time.time() < deadline:
            time.sleep(2)
            try:
                r = self.ssm.get_command_invocation(CommandId=cid, InstanceId=iid)
            except self.ssm.exceptions.InvocationDoesNotExist:
                continue
            if r["Status"] not in ("Pending", "InProgress", "Delayed"):
                return r.get("StandardOutputContent", ""), r.get("StandardErrorContent", "")
        raise TimeoutError(f"box command did not finish within {wait_s}s")

    def set_power(self, iid: str, start: bool) -> None:
        (self.ec2.start_instances if start else self.ec2.stop_instances)(InstanceIds=[iid])


def show_bar_widget(bar, detail) -> None:
    """Show a stage's progress bar under its detail line (the speed line below it may be hidden, so it is no anchor)."""
    bar.pack(fill="x", pady=(6, 2), after=detail)


def collect(aws: AwsFacade, stack: str) -> Snapshot:
    snap = Snapshot(taken=datetime.now().strftime("%H:%M:%S"))
    try:
        snap.stack, snap.params = aws.stack(stack)
        snap.instance = aws.instance(snap.stack["InstanceId"])
        if snap.instance["state"] == "running":
            out, _ = aws.run(snap.instance["id"], BOX_PROBE, comment="migration-monitor probe (read-only)")
            snap.box, snap.dbs, snap.logs, snap.files = parse_probe(out)
    except Exception as e:  # shown in the status bar
        snap.error = f"{type(e).__name__}: {e}"
    return snap


def sql_upload(sql: str) -> str:
    """Shell fragment that writes the SQL to a temp file on the box (base64, so no quoting issues)."""
    b64 = base64.b64encode(sql.encode("utf-8")).decode()
    return f"Q=$(mktemp /tmp/mm-XXXXXX.sql); echo {b64} | base64 -d > \"$Q\"; "


GRID_SEP = "\x1f"   # ASCII unit separator: column separator for on-screen results (never appears in normal data)


def normalize_delim(text: str) -> str | None:
    """User-typed delimiter -> one character ('\\t' or 'tab' means a tab); None when invalid."""
    t = text if text in ("\t", " ") else text.strip()
    if t.lower() in ("\\t", "tab"):
        return "\t"
    return t if len(t) == 1 else None


def parse_sqlcmd(out: str, sep: str = GRID_SEP) -> tuple[list[tuple[list[str], list[list[str]]]], list[str]]:
    """sqlcmd -W -s <sep> output -> ([(columns, rows), ...], message lines). A header is a line followed by a
    dashes line with the same number of separators. A row with too few columns had a line break inside a value:
    the next line is joined back onto it."""
    lines, sets, msgs, i = out.splitlines(), [], [], 0
    is_rule = lambda hdr, ln: ln.count(sep) == hdr.count(sep) and "-" in ln and set(ln) <= {"-", sep}
    is_msg = lambda ln: re.match(r"^Msg \d+, Level \d+", ln) is not None

    def ends_set(j: int) -> bool:
        return (j >= len(lines) or lines[j] == "" or is_msg(lines[j])
                or (j + 1 < len(lines) and is_rule(lines[j], lines[j + 1])))

    while i < len(lines):
        if i + 1 < len(lines) and is_rule(lines[i], lines[i + 1]):
            cols, rows, i = lines[i].split(sep), [], i + 2
            while not ends_set(i):
                row = lines[i].split(sep)
                # join continuation lines while the row is short, or while the next line cannot be a row by itself
                while not ends_set(i + 1) and (len(row) < len(cols) or lines[i + 1].count(sep) < len(cols) - 1):
                    i += 1
                    nxt = lines[i].split(sep)
                    row = row[:-1] + [row[-1] + " " + nxt[0]] + nxt[1:]
                rows.append(row)
                i += 1
            sets.append((cols, rows))
        else:
            if lines[i].strip():
                msgs.append(lines[i])
            i += 1
    return sets, msgs


DEPLOY_PS1 = HERE.parent / "deploy.ps1"
PASSWORD_CLEAR_S = 60                          # sa password is wiped from the clipboard after this many seconds


def connection_settings(host: str, db: str) -> str:
    """Connection details for IntelliJ / DBeaver / SSMS (no password)."""
    return (f"Type: Microsoft SQL Server\nHost: {host}\nPort: 1433\nAuthentication: SQL Server (user & password)\n"
            f"User: sa\nDatabase: {db}\nTrust server certificate: true (trustServerCertificate=true)\n"
            f"JDBC URL: jdbc:sqlserver://{host}:1433;databaseName={db};encrypt=true;trustServerCertificate=true\n"
            "Network: connect to the Virginia or Mumbai VPN first.")


def project_tag(params: dict) -> str:
    """Project tag shared by every resource of one client stack (used by the leftovers check)."""
    keys = ("ClientCode", "SourceSystem", "TargetSystem")
    return "slh-{}-{}-to-{}-migration".format(*(params[k] for k in keys)) if all(params.get(k) for k in keys) else ""


LIBRARY_GROUPS =(("library", "raw_", "Raw"), ("library", "map_", "Map"), ("oregon_migration_queries/1_pm_extract", "PM_E", "athenaOne"))


def query_library(sql_dir: Path) -> list[tuple[str, Path]]:
    """(label, path) for the SQL library: Raw and Map from sql/library, athenaOne import files from sql/oregon_migration_queries/1_pm_extract."""
    out = []
    for folder, prefix, group in LIBRARY_GROUPS:
        for p in sorted((sql_dir / folder).glob(f"{prefix}*.sql")):
            name = p.stem[len(prefix):].lstrip("0123456789_").replace("_", " ")
            out.append((f"{group} · {name}", p))
    return out


def decode_payload(b64: str) -> tuple[str, bool]:
    """gzip+base64 query output from the box -> (text, truncated). When SSM cut the output short, the readable
    part is decoded and trimmed to its last complete line. Text that is not base64 (e.g. a shell error) is returned as-is."""
    s = "".join(b64.split())
    s = s[: -len("--outputtruncated--")] if s.endswith("--outputtruncated--") else s   # SSM's cut marker
    if not s or not re.fullmatch(r"[A-Za-z0-9+/=]+", s):
        return b64, False
    try:
        raw = base64.b64decode(s[: len(s) // 4 * 4])
    except ValueError:
        return b64, False
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        data = d.decompress(raw)
    except zlib.error:
        return b64, False
    text = data.decode("utf-8", errors="replace")
    if d.eof:
        return text, False
    return text[: text.rfind("\n") + 1], True


def to_delimited(cols: list[str], rows: list[list[str]], delim: str) -> str:
    """Header + rows joined by delim; values containing the delimiter, a quote or a newline are double-quoted."""
    def cell(v: str) -> str:
        return '"' + v.replace('"', '""') + '"' if (delim in v or '"' in v or "\n" in v) else v
    return "".join(delim.join(cell(v) for v in r) + "\n" for r in [cols, *rows])


# ---------------------------------------------------------------- UI
COLORS = {"done": "#2f7d4f", "now": "#a86200", "wait": "#6b7780", "fail": "#b23a3a"}


class MonitorApp(tk.Tk):
    def __init__(self, aws: AwsFacade) -> None:
        super().__init__()
        self.aws, self.results, self.busy, self.after_id = aws, queue.Queue(), False, None
        self.refresh_pending = False
        self.snap = Snapshot()
        self.samples: dict[str, tuple[float, float]] = {}   # stage -> (time, bytes) for speed / time-left
        self.settings = self._load_settings()
        self.title("SLH migration monitor")
        self._set_icon()
        self.geometry("1280x860")
        self.minsize(1040, 680)
        self._style()
        self._build()
        self.after(200, self._load_stacks)
        self.after(300, self._drain)

    # ---------- settings (non-secret, per stack)
    def _load_settings(self) -> dict:
        try:
            return json.loads(SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_settings(self) -> None:
        stack = self.stack_var.get()
        if not stack:
            return
        self.settings[stack] = {k: v.get() for k, v in self.fields.items()}
        try:
            SETTINGS.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        except OSError:
            pass

    # ---------- layout
    def _build(self) -> None:
        top = ttk.Frame(self, padding=(12, 10))
        top.pack(fill="x")
        ttk.Label(top, text="Client box:").pack(side="left")
        self.stack_var = tk.StringVar()
        self.stack_box = ttk.Combobox(top, textvariable=self.stack_var, width=52, state="readonly")
        self.stack_box.pack(side="left", padx=6)
        self.stack_box.bind("<<ComboboxSelected>>", lambda _e: (self._apply_settings(), self.refresh()))
        ttk.Button(top, text="Refresh", command=self.refresh).pack(side="left", padx=4)
        ttk.Button(top, text="+ New client box", command=lambda: NewClientDialog(self)).pack(side="left", padx=4)
        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text=f"Auto-refresh {AUTO_REFRESH_S}s", variable=self.auto_var).pack(side="left", padx=8)
        self.stop_btn = ttk.Button(top, text="Stop instance", command=lambda: self._power(False))
        self.stop_btn.pack(side="right")
        self.start_btn = ttk.Button(top, text="Start instance", command=lambda: self._power(True))
        self.start_btn.pack(side="right", padx=4)

        self.body = ttk.Frame(self)                         # cards + tabs; the stopped-box overlay covers this
        self.body.pack(fill="both", expand=True)
        pipe = ttk.Frame(self.body, padding=(12, 0))
        pipe.pack(fill="x")
        self.stage_labels = []
        for i in range(4):
            f = tk.Frame(pipe, bd=1, relief="solid", padx=10, pady=8, bg="#ffffff")
            f.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 6, 0))
            pipe.columnconfigure(i, weight=1)
            head = tk.Frame(f, bg="#ffffff")             # title left, health badge top-right on the same line
            head.pack(fill="x")
            labels = (tk.Label(head, font=("Segoe UI", 10, "bold"), anchor="w", bg="#ffffff"),
                      tk.Label(head, font=("Segoe UI", 9, "bold"), anchor="e", bg="#ffffff"),
                      tk.Label(f, font=("Segoe UI", 9), anchor="w", fg="#5b6b75", wraplength=250, justify="left", bg="#ffffff"))
            labels[0].pack(side="left")
            labels[1].pack(side="right")
            labels[2].pack(fill="x")
            bar = ttk.Progressbar(f, mode="determinate", maximum=100)
            bar.pack(fill="x", pady=(6, 2))
            speed = tk.Label(f, font=("Segoe UI", 8), anchor="w", fg="#5b6b75", bg="#ffffff")
            speed.pack(fill="x")
            self.stage_labels.append((f, *labels, bar, speed))

        nb = ttk.Notebook(self.body, padding=(12, 10))
        nb.pack(fill="both", expand=True)
        self._build_overlay()
        self.overview = self._tree(nb, ("item", "value"), (260, 820), "Overview")
        nb.add(self._actions_tab(nb), text="Actions")
        nb.add(self._sql_tab(nb), text="SQL")
        nb.add(self._etl_tab(nb), text="ETL")
        self.db_tree = self._tree(nb, ("name", "state", "mode", "size"), (340, 160, 160, 160), "Databases")
        nb.add(self._box_files_tab(nb), text="Box files")
        self.log_texts = {}
        nb.add(self._logs_tab(nb), text="Logs")

        self.status = tk.StringVar(value="Loading client boxes...")
        ttk.Label(self, textvariable=self.status, padding=(12, 4), anchor="w", relief="sunken").pack(fill="x", side="bottom")
        self._apply_settings()

    def _build_overlay(self) -> None:
        """Covers the cards and tabs while the box is stopped (Start button) or starting / stopping (progress)."""
        self.overlay = tk.Frame(self.body, bg="#eef1f4")
        inner = tk.Frame(self.overlay, bg="#eef1f4")
        inner.place(relx=0.5, rely=0.4, anchor="center")
        self.ov_title = tk.Label(inner, font=("Segoe UI", 18, "bold"), bg="#eef1f4", fg="#2b3a42")
        self.ov_title.pack()
        self.ov_text = tk.Label(inner, font=("Segoe UI", 10), bg="#eef1f4", fg="#5b6b75", justify="center")
        self.ov_text.pack(pady=(6, 14))
        self.ov_btn = ttk.Button(inner, text="▶  Start instance", command=lambda: self._power(True))
        self.ov_bar = ttk.Progressbar(inner, mode="indeterminate", length=320)
        self.ov_mode = None

    def _show_overlay(self, mode: str | None, iid: str) -> None:
        if mode == self.ov_mode:
            return
        self.ov_mode = mode
        self.ov_btn.pack_forget()
        self.ov_bar.stop()
        self.ov_bar.pack_forget()
        if mode is None:
            self.overlay.place_forget()
            return
        if mode == "stopped":
            self.ov_title.config(text="Instance is stopped")
            self.ov_text.config(text=f"{iid}\nDatabase, disks and the .bak are kept. Only the disks are billed while stopped.\n"
                                     "Start it to see status, run queries and actions (ready in about 2 minutes).")
            self.ov_btn.pack(ipadx=18, ipady=6)
        else:
            self.ov_title.config(text="Instance is changing state...")
            self.ov_text.config(text=f"{iid}\nThis takes 1-2 minutes. The screen refreshes every 15 seconds.")
            self.ov_bar.pack()
            self.ov_bar.start(12)
        self.overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.overlay.lift()

    def _tree(self, nb, cols, widths, title) -> ttk.Treeview:
        frame = ttk.Frame(nb)
        tree = ttk.Treeview(frame, columns=cols, show="headings")
        for c, w in zip(cols, widths):
            tree.heading(c, text=c.title())
            tree.column(c, width=w, anchor="w")
        tree.pack(fill="both", expand=True)
        nb.add(frame, text=title)
        return tree

    def _box_files_tab(self, nb) -> ttk.Frame:
        tab = ttk.Frame(nb, padding=8)
        bar = ttk.Frame(tab)
        bar.pack(fill="x", pady=(0, 6))
        self.bf_btn = ttk.Button(bar, text="Download selected to this PC...", style="Accent.TButton",
                                 command=self._download_box_files)
        self.bf_btn.pack(side="left")
        self.bf_bar = ttk.Progressbar(bar, mode="determinate", maximum=100, length=260)
        self.bf_bar.pack(side="left", padx=10)
        self.bf_lbl = ttk.Label(bar, text="Select one or more ETL output files (Ctrl/Shift-click). The .bak backup cannot be "
                                          "downloaded here (full PHI backup; its copy is in S3).", style="Muted.TLabel")
        self.bf_lbl.pack(side="left")
        frame = ttk.Frame(tab)
        frame.pack(fill="both", expand=True)
        cols = ("path", "size", "modified")
        self.file_tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        for c, title, w in (("path", "Path on the box", 700), ("size", "Size", 140), ("modified", "Modified (UTC)", 170)):
            self.file_tree.heading(c, text=title, anchor="w")
            self.file_tree.column(c, width=w, anchor="e" if c == "size" else "w")
        ys = ttk.Scrollbar(frame, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.file_tree.pack(fill="both", expand=True)
        self.file_tree.bind("<Double-1>", lambda _e: self._download_box_files())
        return tab

    def _download_box_files(self) -> None:
        """Box file -> S3 (only if no copy yet) -> this PC. ETL outputs under /data/extracts/run_N/ already have an S3
        copy at <extracts scope>/run_N/; anything else under /data/extracts is uploaded to <extracts scope>/box/ first."""
        paths = [self.file_tree.item(i)["values"][0] for i in self.file_tree.selection()]
        if not paths:
            messagebox.showinfo("Download", "Select one or more files first.")
            return
        blocked = [p for p in paths if not str(p).startswith("/data/extracts/")]
        if blocked:
            messagebox.showerror("Download", "Only ETL / extract output files can be downloaded here:\n\n" + "\n".join(blocked))
            return
        scope, iid = self._extract_scope(), self._iid()
        if not scope or not iid:
            messagebox.showerror("Download", "Pick a running client box first.")
            return
        bucket, prefix = s3_split(scope)
        targets = []
        for p in paths:
            rel = str(p)[len("/data/extracts/"):]
            targets.append((str(p), f"s3://{bucket}/{prefix}{rel if rel.startswith('run_') else 'box/' + rel}"))

        def stage():
            """Upload to S3 only the files that are not there yet (same size = already there)."""
            have = {f"s3://{bucket}/{k}": size for k, size, _m in self.aws.list_files(scope)}
            sizes = {f["path"]: int(f["size"]) for f in self.snap.files if str(f.get("size", "")).isdigit()}
            todo = [(p, u) for p, u in targets if have.get(u) != sizes.get(p)]
            for p, u in todo:
                out, err = self.aws.run(iid, f"aws s3 cp --only-show-errors {shlex.quote(p)} {shlex.quote(u)} && echo COPIED",
                                        900, "migration-monitor: stage box file to S3 for download")
                if "COPIED" not in out:
                    raise RuntimeError(f"could not copy {p} to S3: {(out + err).strip()[:300]}")
                audit("Stage box file to S3", f"{p} -> {u}", "OK")
            return {u: sizes.get(p, 0) for p, u in targets}

        def staged(sizes, err):
            self.bf_bar.stop()
            self.bf_bar.config(mode="determinate", value=0)
            self.bf_btn.state(["!disabled"])
            if err:
                self.bf_lbl.config(text=f"FAILED: {err}")
                messagebox.showerror("Download", str(err))
                self.status.set(f"Download failed: {err}")
                return
            self._download([u for _p, u in targets], {s3_split(u)[1]: n for u, n in sizes.items()})
            if "disabled" not in self.dl_btn.state():          # folder dialog cancelled
                self.bf_lbl.config(text="Download cancelled.")
        msg = f"Preparing {len(targets)} file(s) for download (copying to S3 if needed)..."
        self.status.set(msg)
        self.bf_lbl.config(text=msg)
        self.bf_btn.state(["disabled"])
        self.bf_bar.config(mode="indeterminate")
        self.bf_bar.start(15)
        self._spawn(stage, staged)

    def _logs_tab(self, nb) -> ttk.Frame:
        """All logs in one tab: pick which one with the buttons at the top (was six separate tabs)."""
        tab = ttk.Frame(nb, padding=8)
        bar = ttk.Frame(tab)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Show").pack(side="left", padx=(0, 8))
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        self.log_choice = tk.StringVar(value="audit")
        frames = {}
        for key, label in (("audit", "Audit (who did what)"), ("sftp-pull", "SFTP download"), ("s3copy", "S3 copy"),
                           ("restore", "Restore"), ("extract", "Extracts"), ("bootstrap", "Box setup")):
            frames[key] = ttk.Frame(body)
            self.log_texts[key] = self._scrolled_text(frames[key])
            ttk.Radiobutton(bar, text=label, value=key, variable=self.log_choice,
                            command=lambda: show(self.log_choice.get())).pack(side="left", padx=4)

        def show(key):
            for k, fr in frames.items():
                fr.pack_forget()
            frames[key].pack(fill="both", expand=True)
        show("audit")
        return tab

    def _text_tab(self, nb, title, readonly=True) -> tk.Text:
        frame = ttk.Frame(nb)
        txt = self._scrolled_text(frame, readonly)
        nb.add(frame, text=title)
        return txt

    @staticmethod
    def _scrolled_text(parent, readonly=True, height=None) -> tk.Text:
        box = ttk.Frame(parent)
        box.pack(fill="both", expand=True)
        txt = tk.Text(box, wrap="none", font=("Consolas", 9), height=height or 10)
        ys = ttk.Scrollbar(box, orient="vertical", command=txt.yview)
        xs = ttk.Scrollbar(box, orient="horizontal", command=txt.xview)
        txt.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        txt.pack(fill="both", expand=True)
        if readonly:
            txt.configure(state="disabled")
        return txt

    def _field(self, parent, key, label, row, width=46, default="", col=0, combo=False) -> ttk.Widget:
        ttk.Label(parent, text=label).grid(row=row, column=col, sticky="w", padx=(0, 6), pady=3)
        var = self.fields.setdefault(key, tk.StringVar(value=default))
        w = (ttk.Combobox if combo else ttk.Entry)(parent, textvariable=var, width=width)
        w.grid(row=row, column=col + 1, sticky="we", pady=3)
        return w

    def _actions_tab(self, nb) -> ttk.Frame:
        self.fields = {}
        tab = ttk.Frame(nb, padding=10)
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)

        sftp = ttk.LabelFrame(tab, text="1 · SFTP download (runs on the box)", padding=10)
        sftp.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 8))
        d = load_sftp_defaults(DEFAULT_SFTP_CONFIG)
        self._field(sftp, "sftp_host", "Host", 0, default=d.get("host", ""))
        self._field(sftp, "sftp_user", "User", 1, default=d.get("user", ""))
        self._field(sftp, "sftp_remote", "Remote file", 2, default=d.get("remote", ""))
        self._field(sftp, "sftp_port", "Port", 3, width=8, default=d.get("port", "22"))
        self._field(sftp, "sftp_out", "Box folder (output)", 4, default="/restore")
        btns = ttk.Frame(sftp)
        btns.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(btns, text="Copy start command", command=self._copy_pull_cmd).pack(side="left")
        ttk.Button(btns, text="Open box shell (browser)", command=self._open_shell).pack(side="left", padx=6)
        ttk.Label(sftp, text="The SFTP password is typed only in the box shell - this app never handles it.",
                  foreground="#5b6b75").grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

        s3 = ttk.LabelFrame(tab, text="2 · Backup copy to S3", padding=10)
        s3.grid(row=0, column=1, sticky="nsew", pady=(0, 8))
        self.copy_src = self._field(s3, "copy_src", "Source (box file)", 0, combo=True)
        self._field(s3, "copy_bucket", "Bucket", 1)
        self._field(s3, "copy_prefix", "Folder (prefix)", 2)
        self.scope_lbl = ttk.Label(s3, text="Box may write to: -", foreground="#5b6b75")
        self.scope_lbl.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.copy_btn = ttk.Button(s3, text="Copy to S3", command=self._copy_to_s3)
        self.copy_btn.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))

        rs = ttk.LabelFrame(tab, text="3 · Restore database", padding=10)
        rs.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        self.restore_src = self._field(rs, "restore_src", "Source (box file or s3://)", 0, combo=True)
        self._field(rs, "restore_db", "Database name", 1)
        self.restore_btn = ttk.Button(rs, text="Restore", command=self._restore)
        self.restore_btn.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(rs, text="Restored READ_ONLY. The .bak is kept on the box after the restore (never deleted).",
                  foreground="#5b6b75").grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        sq = ttk.LabelFrame(tab, text="SQL Server service", padding=10)
        sq.grid(row=1, column=1, sticky="nsew")
        ttk.Button(sq, text="Start SQL Server", command=lambda: self._service("start")).pack(side="left")
        ttk.Button(sq, text="Restart SQL Server", command=lambda: self._service("restart")).pack(side="left", padx=6)

        cl = ttk.LabelFrame(tab, text="4 · Connect from IntelliJ / DBeaver / SSMS (over the VPN)", padding=10)
        cl.grid(row=2, column=0, sticky="nsew", padx=(0, 8), pady=(8, 0))
        self.conn_lbl = ttk.Label(cl, text="Host: -   Port: 1433   User: sa")
        self.conn_lbl.pack(anchor="w")
        cb = ttk.Frame(cl)
        cb.pack(anchor="w", pady=(6, 0))
        ttk.Button(cb, text="Copy connection settings", command=self._copy_conn).pack(side="left")
        ttk.Button(cb, text=f"Copy sa password (clears in {PASSWORD_CLEAR_S} s)", command=self._copy_password).pack(
            side="left", padx=6)
        ttk.Label(cl, text="Connect the Virginia or Mumbai VPN first. The database is READ_ONLY.",
                  foreground="#5b6b75").pack(anchor="w", pady=(6, 0))

        mt = ttk.LabelFrame(tab, text="Maintenance (clean-up after sign-off)", padding=10)
        mt.grid(row=2, column=1, sticky="nsew", pady=(8, 0))
        ttk.Button(mt, text="Check leftovers", command=self._leftovers).pack(side="left")
        ttk.Button(mt, text="Tune-down (delete staging disk + .bak)...",
                   command=lambda: self._deploy_console("tune-down")).pack(side="left", padx=6)
        ttk.Button(mt, text="Teardown (delete whole box)...",
                   command=lambda: self._deploy_console("teardown")).pack(side="left")
        for frame in (sftp, s3, rs):
            frame.columnconfigure(1, weight=1)
        return tab

    def _sql_tab(self, nb) -> ttk.Frame:
        tab = ttk.Frame(nb, padding=10)
        bar = ttk.Frame(tab)
        bar.pack(fill="x")
        ttk.Label(bar, text="Database").pack(side="left")
        self.sql_db = ttk.Combobox(bar, width=30, values=["master"])
        self.sql_db.set("master")
        self.sql_db.pack(side="left", padx=6)
        ttk.Label(bar, text="Row cap").pack(side="left", padx=(10, 0))
        self.row_cap = tk.Spinbox(bar, from_=1, to=5000, width=6)
        self.row_cap.delete(0, "end")
        self.row_cap.insert(0, "200")
        self.row_cap.pack(side="left", padx=6)
        ttk.Label(bar, text="Delimiter").pack(side="left", padx=(10, 0))
        delim = self.fields.setdefault("ex_delim", tk.StringVar(value="|"))
        ttk.Entry(bar, textvariable=delim, width=4).pack(side="left", padx=6)
        ttk.Label(bar, text="(| , ; or \\t)", foreground="#5b6b75").pack(side="left")
        ttk.Button(bar, text="Open .sql file", command=self._open_sql).pack(side="left", padx=6)
        self.run_btn = ttk.Button(bar, text="Run - show results", command=self._run_query)
        self.run_btn.pack(side="left", padx=6)
        lib = ttk.Frame(tab)
        lib.pack(fill="x", pady=(6, 0))
        ttk.Label(lib, text="Query library").pack(side="left")
        self.library = {label: path for label, path in query_library(SQL_DIR)}
        self.lib_box = ttk.Combobox(lib, width=60, state="readonly", values=list(self.library))
        self.lib_box.pack(side="left", padx=6)
        self.lib_box.bind("<<ComboboxSelected>>", lambda _e: self._load_sql(self.library[self.lib_box.get()]))
        ttk.Label(lib, text="Raw = data as stored in PM   Map = crosswalk values   athenaOne = import-format files",
                  foreground="#5b6b75").pack(side="left", padx=6)
        ttk.Label(tab, text="Read-only queries only. Results can contain PHI: they are shown here, never saved or logged.",
                  foreground="#b23a3a").pack(fill="x", pady=(6, 4))

        ex = ttk.LabelFrame(tab, text="Run as extract (all rows, written on the box, optional copy to S3 - not shown here)",
                            padding=8)
        ex.pack(fill="x", pady=8, side="bottom")
        split = ttk.PanedWindow(tab, orient="vertical")       # drag the divider to resize editor vs results
        split.pack(fill="both", expand=True)
        top, bottom = ttk.Frame(split), ttk.Frame(split)
        split.add(top, weight=1)
        split.add(bottom, weight=2)
        self.sql_text = self._scrolled_text(top, readonly=False, height=6)
        self.sql_text.insert("1.0", "SELECT TOP 20 name, create_date FROM sys.tables ORDER BY name;")
        self._field(ex, "ex_dir", "Box folder", 0, width=26, default="/data/extracts")
        self._field(ex, "ex_name", "File name", 0, width=26, default="extract.psv", col=2)
        self._field(ex, "ex_s3", "S3 folder", 1, width=60, col=0)
        self.ex_copy = tk.BooleanVar(value=True)
        ttk.Checkbutton(ex, text="Copy to S3", variable=self.ex_copy).grid(row=1, column=2, sticky="w", padx=6)
        self.ex_btn = ttk.Button(ex, text="Run as extract", command=self._run_extract)
        self.ex_btn.grid(row=1, column=3, columnspan=2, sticky="w")
        self.fields.setdefault("dl_dir", tk.StringVar(value=""))
        self.dl_btn = ttk.Button(ex, text="Download extract to this PC...", command=self._download_dialog)
        self.dl_btn.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.dl_bar = ttk.Progressbar(ex, mode="determinate", maximum=100, length=220)
        self.dl_bar.grid(row=2, column=2, sticky="we", padx=6, pady=(6, 0))
        self.dl_lbl = ttk.Label(ex, text="Downloads from the shared extracts folder. Files hold PHI: "
                                         "save only to an encrypted, non-synced folder.", foreground="#5b6b75")
        self.dl_lbl.grid(row=2, column=3, columnspan=3, sticky="w", pady=(6, 0))

        rbar = ttk.Frame(bottom)
        rbar.pack(fill="x", pady=(4, 0))
        ttk.Label(rbar, text="Results  (drag the bar above to resize)").pack(side="left")
        ttk.Button(rbar, text="Copy this result (with delimiter)", command=self._copy_result).pack(side="right")
        self.res_nb = ttk.Notebook(bottom)
        self.res_nb.pack(fill="both", expand=True)
        self.res_sets: list[tuple[list[str], list[list[str]]]] = []
        self.result_text = self._text_tab(self.res_nb, "Messages")
        return tab

    def _grid_tab(self, cols: list[str], rows: list[list[str]], title: str) -> None:
        frame = ttk.Frame(self.res_nb)
        ids = [f"c{n}" for n in range(len(cols))]
        tree = ttk.Treeview(frame, columns=ids, show="headings")
        ys = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        xs = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        tree.pack(fill="both", expand=True)
        for n, (cid, name) in enumerate(zip(ids, cols)):
            longest = max([len(name)] + [len(r[n]) for r in rows[:200] if n < len(r)])
            tree.heading(cid, text=name or "(no column name)", anchor="w")
            tree.column(cid, width=max(60, min(320, 8 * longest + 16)), anchor="w", stretch=False)
        for r in rows:
            tree.insert("", "end", values=[v.replace("\n", " ") for v in r])
        self.res_nb.insert(len(self.res_sets), frame, text=title)
        self.res_sets.append((cols, rows))

    def _clear_grids(self) -> None:
        for tab_id in self.res_nb.tabs()[:-1]:          # the last tab is Messages
            self.res_nb.forget(tab_id)
        self.res_sets = []

    def _copy_result(self) -> None:
        idx = self.res_nb.index(self.res_nb.select()) if self.res_nb.select() else -1
        if not 0 <= idx < len(self.res_sets):
            messagebox.showinfo("Copy", "Select a result tab first.")
            return
        delim = normalize_delim(self.fields["ex_delim"].get())
        if not delim:
            messagebox.showerror("Copy", "Delimiter must be one character (or \\t for tab).")
            return
        cols, rows = self.res_sets[idx]
        self.clipboard_clear()
        self.clipboard_append(to_delimited(cols, rows, delim))
        self.status.set(f"Copied {len(rows)} rows to the clipboard ({'tab' if delim == chr(9) else delim}-delimited).")

    # ---------- ETL tool (etl/run_etl.py): input -> processing -> output
    ETL_MODES = [("00", "Full run", "Re-reads PM and rebuilds everything (about 3 minutes)"),
                 ("21", "After a crosswalk change", "Reloads the crosswalk files and reprocesses (about 2.5 minutes)"),
                 ("50", "Re-write files only", "Writes the athena files again from the last processed data")]
    XW_LABELS = {"department": "Departments", "provider": "Providers", "appt_type": "Appointment types",
                 "carrier_package": "Insurance carriers -> package ID", "race": "Race", "ethnicity": "Ethnicity",
                 "language": "Language", "referral_source": "Referral sources"}
    ENTITY_LABELS = {"patient": "Patients", "policy": "Insurance policies", "appointment": "Appointments",
                     "encounter": "Encounters", "provider": "Providers", "crn": "Record numbers (Clientrecordnumber)"}
    STEP_LABELS = {"05_rules": "Load rules", "10_src": "Read PM (input)", "20_ref": "Prepare crosswalk tables",
                   "21_ref_load": "Load crosswalk files", "22_ehr_mrn_load": "Load EHR MRN file",
                   "30_xform_patient": "Process patients",
                   "31_xform_policy": "Process insurance", "32_xform_appointment": "Process appointments",
                   "33_xform_encounter": "Process encounters", "34_xform_provider": "Build provider worksheet",
                   "36_xform_crn": "Process EHR MRNs",
                   "35_issues": "Collect issues", "40_dq": "Data-quality checks", "50_out": "Build athena output",
                   "55_export": "Write files (+ S3)", "60_recon": "Reconcile counts"}
    STEP_HELP = {  # plain-English description per step, shown in the Run steps tab
        "05_rules": "Loads the cleaning rules (state, zip, phone, ...) into the working database",
        "10_src": "Points at the restored PM database (read-only views of the tables we use)",
        "20_ref": "Creates the crosswalk tables if they do not exist yet",
        "21_ref_load": "Loads your crosswalk CSVs (departments, providers, appointment types, ...)",
        "22_ehr_mrn_load": "Loads the EHR MRN file (PM PatientId -> EHR chart number) from S3",
        "30_xform_patient": "Cleans patients and decides who is included (with the reason if not)",
        "31_xform_policy": "Cleans insurance policies of the included patients",
        "32_xform_appointment": "Cleans appointments; splits future vs history",
        "33_xform_encounter": "Builds encounter history (visits with diagnoses and procedures)",
        "34_xform_provider": "Builds the provider worksheet with usage counts",
        "35_issues": "Lists every value a rule blanked or a crosswalk could not map",
        "36_xform_crn": "Builds 2 record numbers per patient (Legacy Patient ID, Legacy EHR ID) for the Clientrecordnumber file",
        "40_dq": "Runs the data-quality checks; a blocking failure stops the run here",
        "50_out": "Shapes the athena files: exact athena column names and order",
        "55_export": "Writes the CSV files on the box and copies them to S3 (longest step)",
        "60_recon": "Checks every source row is accounted for (included + excluded = source)"}

    @staticmethod
    def _n(value) -> str:
        try:
            return f"{int(str(value).strip()):,}"
        except ValueError:
            return str(value)

    def _etl_tab(self, nb) -> ttk.Frame:
        tab = ttk.Frame(nb, padding=10)
        top = ttk.Frame(tab)
        top.pack(fill="x")

        run = ttk.LabelFrame(top, text="Run the ETL", padding=10)
        run.pack(side="left", fill="both", expand=True)
        self.etl_mode = tk.StringVar(value="00")
        for i, (num, title, desc) in enumerate(self.ETL_MODES):
            ttk.Radiobutton(run, text=title, value=num, variable=self.etl_mode).grid(row=i, column=0, sticky="w")
            ttk.Label(run, text=desc, style="Muted.TLabel").grid(row=i, column=1, sticky="w", padx=(8, 0))
        opts = ttk.Frame(run)
        opts.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(opts, text="Appointments").pack(side="left", padx=(0, 6))
        self.etl_appts = tk.StringVar(value="all")
        self.etl_date = tk.StringVar(value=date.today().isoformat())
        date_entry = ttk.Entry(opts, textvariable=self.etl_date, width=11, state="disabled")

        def appts_changed():
            date_entry.config(state="normal" if self.etl_appts.get() == "from" else "disabled")
        ttk.Radiobutton(opts, text="All (past + future)", value="all", variable=self.etl_appts,
                        command=appts_changed).pack(side="left")
        ttk.Radiobutton(opts, text="From", value="from", variable=self.etl_appts,
                        command=appts_changed).pack(side="left", padx=(10, 0))
        date_entry.pack(side="left", padx=(4, 14))
        self.etl_export = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Write the athena files (+ copy to S3)", variable=self.etl_export).pack(side="left")
        self.etl_golive = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Go-live check: stop if anything is unmapped", variable=self.etl_golive).pack(side="left", padx=14)
        btns = ttk.Frame(run)
        btns.grid(row=4, column=0, columnspan=2, sticky="we", pady=(10, 0))
        self.etl_btn = ttk.Button(btns, text="▶  Run ETL", style="Accent.TButton", command=self._etl_run)
        self.etl_btn.pack(side="left")
        ttk.Button(btns, text="Download files...", command=self._download_dialog).pack(side="left", padx=8)
        self.etl_bar = ttk.Progressbar(btns, mode="determinate", maximum=100, length=260)
        self.etl_bar.pack(side="left", padx=(16, 8))
        self.etl_lbl = ttk.Label(btns, text="", style="Muted.TLabel")
        self.etl_lbl.pack(side="left")

        last = ttk.LabelFrame(top, text="Last run", padding=10)
        last.pack(side="left", fill="y", padx=(10, 0))
        self.etl_last = ttk.Label(last, text="Not loaded yet", font=("Segoe UI", 11, "bold"))
        self.etl_last.pack(anchor="w")
        self.etl_last_when = ttk.Label(last, text="", style="Muted.TLabel")
        self.etl_last_when.pack(anchor="w")
        self.etl_dq = tk.Label(last, text="", bg="#f4f6f9", font=("Segoe UI", 10), justify="left")
        self.etl_dq.pack(anchor="w", pady=(8, 0))
        ttk.Button(last, text="Refresh", command=self._etl_load).pack(anchor="w", pady=(8, 0))

        cards = ttk.Frame(tab)
        cards.pack(fill="x", pady=(10, 6))
        self.etl_cards_frame = cards
        self.etl_cards = {}
        for i, (entity, label) in enumerate(self.ENTITY_LABELS.items()):
            c = ttk.Frame(cards, style="Card.TFrame", padding=(12, 8))
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 10, 0))
            cards.columnconfigure(i, weight=1)
            head = ttk.Frame(c, style="CardInner.TFrame")
            head.pack(fill="x")
            ttk.Label(head, text=label.upper(), style="Title.Card.TLabel").pack(side="left")
            badge = tk.Label(head, text="", bg="#ffffff", font=("Segoe UI", 9, "bold"))
            badge.pack(side="right")
            big = ttk.Label(c, text="-", style="Big.Card.TLabel")
            big.pack(anchor="w", pady=(4, 0))
            ttk.Label(c, text="records to athena", style="Card.TLabel", foreground=self.MUTED).pack(anchor="w")
            line1 = ttk.Label(c, text="", style="Card.TLabel")
            line1.pack(anchor="w", pady=(6, 0))
            line2 = ttk.Label(c, text="", style="Card.TLabel")
            line2.pack(anchor="w")
            self.etl_cards[entity] = (big, line1, line2, badge)

        self.etl_nb = ttk.Notebook(tab)
        self.etl_nb.pack(fill="both", expand=True, pady=(4, 0))
        self.etl_trees = {}
        self.etl_follow = None          # after() id while the Run steps tab follows a run in progress
        for title, cols, widths in (
                ("Data quality", ("result", "check", "what", "count"), (130, 70, 700, 110)),
                ("What the rules changed", ("area", "field", "what", "records"), (170, 220, 520, 110)),
                ("Run steps", ("step", "what", "status", "rows", "seconds"), (220, 560, 110, 110, 80)),
                ("Run history", ("run", "status", "started", "note"), (70, 120, 170, 500))):
            frame = ttk.Frame(self.etl_nb, padding=4)
            tree = ttk.Treeview(frame, columns=cols, show="headings")
            ys = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=ys.set)
            ys.pack(side="right", fill="y")
            tree.pack(fill="both", expand=True)
            for c_, w in zip(cols, widths):
                tree.heading(c_, text=c_.title(), anchor="w")
                tree.column(c_, width=w, anchor="e" if c_ in ("count", "records", "rows", "seconds") else "w",
                            stretch=c_ in ("what", "note"))
            tree.tag_configure("bad", foreground=self.RED)
            tree.tag_configure("warn", foreground=self.AMBER)
            tree.tag_configure("good", foreground=self.GREEN)
            tree.tag_configure("group", font=("Segoe UI", 10, "bold"))
            self.etl_nb.add(frame, text=title)
            self.etl_trees[title] = tree
        self.etl_nb.insert(0, self._xw_panel(self.etl_nb), text="Crosswalks")
        self.etl_nb.insert(1, self._inspect_panel(self.etl_nb), text="Inspect a record")
        self.etl_nb.select(2)                                  # Data quality first
        self.etl_nb.bind("<<NotebookTabChanged>>", lambda _e: self._etl_cards_toggle())
        self.etl_loaded = False
        nb.bind("<<NotebookTabChanged>>", lambda _e: self._etl_autoload(nb), add="+")
        return tab

    def _etl_cards_toggle(self) -> None:
        """Summary cards are for the result tabs; the editor and inspector get the full height."""
        tab = self.etl_nb.tab(self.etl_nb.select(), "text")
        if tab in ("Crosswalks", "Inspect a record"):
            self.etl_cards_frame.pack_forget()
        elif not self.etl_cards_frame.winfo_ismapped():
            self.etl_cards_frame.pack(fill="x", pady=(10, 6), before=self.etl_nb)

    def _etl_autoload(self, nb) -> None:
        if nb.tab(nb.select(), "text") == "ETL" and not self.etl_loaded and self.snap.instance.get("state") == "running":
            self.etl_loaded = True
            self._etl_load()
            self._xw_load()

    def _etl_runner(self):
        sys.path.insert(0, str(HERE.parent.parent / "etl"))
        import run_etl                                       # noqa: E402 - local module next to the app
        client = self.snap.params.get("ClientCode", "")
        if client not in run_etl.CLIENTS:
            raise RuntimeError(f"no ETL configured for client '{client or '?'}' (etl/run_etl.py CLIENTS)")
        return run_etl, client

    def _etl_run(self) -> None:
        if self.snap.instance.get("state") != "running":
            messagebox.showerror("ETL", "Start the instance first.")
            return
        try:
            run_etl, client = self._etl_runner()
        except RuntimeError as e:
            messagebox.showerror("ETL", str(e))
            return
        from_step = self.etl_mode.get()
        steps = [s for n, s, _f, _d in run_etl.STEPS if n != "00" and n >= from_step
                 and not (s == "55_export" and not self.etl_export.get())]
        all_appts = self.etl_appts.get() == "all"
        appt_from = run_etl.ALL_APPOINTMENTS_FROM if all_appts else self.etl_date.get().strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", appt_from):
            messagebox.showerror("ETL", "The appointments date must be YYYY-MM-DD.")
            return
        mode = next(t for n, t, _d in self.ETL_MODES if n == from_step)
        appt_text = "all appointments (past + future)" if all_appts else f"appointments from {appt_from}"
        if not messagebox.askyesno("Run ETL", f"{mode} for {client} ({len(steps)} steps), {appt_text}?\n\n"
                                   + ("The athena files are written to the box and S3." if self.etl_export.get()
                                      else "No files are written (check only).")):
            return
        tree = self.etl_trees["Run steps"]
        tree.delete(*tree.get_children())
        for s in steps:
            tree.insert("", "end", iid=s, values=(self.STEP_LABELS.get(s, s), self.STEP_HELP.get(s, ""), "○ waiting", "", ""))
        self.etl_nb.select(self.etl_nb.tabs()[[self.etl_nb.tab(t, "text") for t in self.etl_nb.tabs()].index("Run steps")])
        self.etl_btn.state(["disabled"])
        self.etl_bar.config(value=0)
        self.etl_done, self.etl_total = 0, len(steps)

        def on_step(step, status, secs, detail):              # runner thread -> UI thread
            self.results.put((lambda _v, _e: self._etl_step(step, status, secs, detail), None, None))

        def work():
            r = run_etl.Runner(client, appt_from, self.etl_golive.get())
            rc = r.run(from_step, self.etl_export.get(), on_step)
            return rc, r.summary_data()

        def done(value, err):
            self.etl_btn.state(["!disabled"])
            if err:
                self.etl_lbl.config(text=f"ETL could not run: {err}", foreground=self.RED)
                audit("Run ETL", client, "FAILED - " + err)
                return
            rc, data = value
            self._etl_show(data)
            self.etl_lbl.config(text="✓ Finished" if rc == 0 else "✗ Failed - see the step in red",
                                foreground=self.GREEN if rc == 0 else self.RED)
            audit("Run ETL", f"{client} from step {from_step}", "succeeded" if rc == 0 else "FAILED")
        self.etl_lbl.config(text="Running on the box...", foreground=self.MUTED)
        audit("Run ETL", f"{client} from step {from_step}", "started")
        self._spawn(work, done)

    def _etl_step(self, step: str, status: str, secs: float, detail: str) -> None:
        tree = self.etl_trees["Run steps"]
        icon = {"running": "◐ running", "succeeded": "✓ done", "failed": "✗ FAILED"}.get(status, status)
        if tree.exists(step):
            tree.item(step, values=(self.STEP_LABELS.get(step, step), self.STEP_HELP.get(step, ""), icon, "",
                                    f"{secs:.0f}" if secs else ""),
                      tags=("bad",) if status == "failed" else ("good",) if status == "succeeded" else ())
        if status != "running":
            self.etl_done += 1
            self.etl_bar.config(value=100 * self.etl_done / max(1, self.etl_total))
        self.etl_lbl.config(text=f"{self.STEP_LABELS.get(step, step)}: {status}" + (f" - {detail[:100]}" if detail else ""),
                            foreground=self.RED if status == "failed" else self.MUTED)

    def _etl_load(self) -> None:
        try:
            run_etl, client = self._etl_runner()
        except RuntimeError as e:
            self.etl_last.config(text=str(e))
            return

        def work():
            r = run_etl.Runner(client, date.today().isoformat(), False)
            latest = r.latest_run()
            run_id = r.latest_run(finished=True) or latest           # results of the last finished run
            if not run_id:
                return None, {}, False
            r.vars["RUN_ID"] = run_id
            data = r.summary_data()
            live = latest != run_id and "error" not in data          # a run is in progress (started here or elsewhere)
            if live:                                                 # its steps and status replace the finished run's
                r.vars["RUN_ID"] = latest
                now = r.summary_data()
                data["Steps"], data["Runs"] = now.get("Steps", []), now.get("Runs", data.get("Runs", []))
            return run_id, data, live

        def done(value, err):
            if err:
                self.etl_last.config(text="Could not load results")
                self.etl_last_when.config(text=str(err)[:80])
                return
            run_id, data, live = value
            self._etl_show(data, shown_run=run_id)
            if self.etl_follow:
                self.after_cancel(self.etl_follow)
            self.etl_follow = self.after(15000, self._etl_load) if live else None   # follow the running run
        self.etl_last.config(text="Loading...")
        self._spawn(work, done)

    def _etl_show(self, data: dict, shown_run: str | None = None) -> None:
        if not data:
            self.etl_last.config(text="No ETL run yet")
            return
        if "error" in data:
            self.etl_last.config(text="Could not load results")
            self.etl_last_when.config(text=data["error"][:80])
            return
        runs = data.get("Runs", [])
        if runs:
            rid, status, started, note = (runs[0] + ["", "", "", ""])[:4]
            icon, color = {"succeeded": ("✓", self.GREEN), "running": ("◐", self.AMBER)}.get(status, ("✗", self.RED))
            self.etl_last.config(text=f"{icon}  Run {rid} {status}", foreground=color)
            showing = f"  ·  results below: run {shown_run}" if shown_run and shown_run != rid else ""
            self.etl_last_when.config(text=f"{started} UTC · {note}{showing}")
        dq = data.get("Data quality", [])
        passed = sum(r[-1] == "pass" for r in dq)
        warns = sum(r[-1] == "warning" for r in dq)
        fails = sum(r[-1].startswith("FAIL") for r in dq)
        self.etl_dq.config(text=f"Data quality:  ✓ {passed} passed   ⚠ {warns} warnings   ✗ {fails} blocking",
                           fg=self.RED if fails else self.AMBER if warns else self.GREEN)

        unmapped, blanked = {}, {}
        for entity, _field, _rule, outcome, records in (r[:5] for r in data.get("Rule statistics", []) if len(r) >= 5):
            bucket = unmapped if outcome == "unmapped" else blanked if outcome == "blanked" else None
            if bucket is not None:
                bucket[entity] = bucket.get(entity, 0) + int(records or 0)
        for row in data.get("Reconciliation", []):
            entity, src, inc, exc, outp, status = (row + [""] * 6)[:6]
            if entity not in self.etl_cards:
                continue
            big, line1, line2, badge = self.etl_cards[entity]
            big.config(text=self._n(inc))
            line1.config(text=f"of {self._n(src)} in PM  ·  {self._n(exc)} excluded (with reason)")
            u, b = unmapped.get(entity, 0), blanked.get(entity, 0)
            line2.config(text="  ·  ".join(x for x in (f"{self._n(u)} need a crosswalk" if u else "",
                                                      f"{self._n(b)} blanked by rules" if b else "") if x) or "no issues",
                         foreground=self.AMBER if (u or b) else self.GREEN)
            ok = status == "balanced"
            badge.config(text="✓ BALANCED" if ok else "✗ NOT BALANCED", fg=self.GREEN if ok else self.RED)

        t = self.etl_trees["Data quality"]
        t.delete(*t.get_children())
        for check, desc, actual, result in (r[:4] for r in dq if len(r) >= 4):
            label, tag = (("✓ Pass", "good") if result == "pass" else ("✗ Blocking", "bad") if result.startswith("FAIL")
                          else ("⚠ Warning", "warn"))
            t.insert("", "end", values=(label, check, desc, self._n(actual)), tags=(tag,))

        t = self.etl_trees["What the rules changed"]
        t.delete(*t.get_children())
        last_entity = None
        for entity, field, rule, outcome, records in (r[:5] for r in data.get("Rule statistics", []) if len(r) >= 5):
            area = self.ENTITY_LABELS.get(entity, entity)
            if entity != last_entity:
                t.insert("", "end", values=(area, "", "", ""), tags=("group",))
                last_entity = entity
            if field == "(record)":
                what = "Included in the file" if outcome == "included" else f"Excluded: {outcome}"
                fname, tag = "Records", ("good",) if outcome == "included" else ()
            elif outcome == "unmapped":
                what, fname, tag = "Not mapped yet - PM name sent (fill in Crosswalks)", field.replace("_", " "), ("warn",)
            else:
                what, fname, tag = f"Blanked by rule {rule} (value not valid for athena)", field.replace("_", " "), ("warn",)
            t.insert("", "end", values=("", fname, what, self._n(records)), tags=tag)

        if data.get("Steps"):
            t = self.etl_trees["Run steps"]
            t.delete(*t.get_children())
            for step, status, rows, secs in ((r + [""])[:4] for r in data["Steps"] if len(r) >= 3):
                icon = {"succeeded": "✓ done", "failed": "✗ FAILED", "running": "◐ running"}.get(status, status)
                t.insert("", "end", values=(self.STEP_LABELS.get(step, step), self.STEP_HELP.get(step, ""), icon,
                                            self._n(rows) if rows else "", secs),
                         tags=("bad",) if status == "failed" else ("good",) if status == "succeeded" else ())
        t = self.etl_trees["Run history"]
        t.delete(*t.get_children())
        for r in runs:
            t.insert("", "end", values=r[:4], tags=("good",) if r[1] == "succeeded" else ("bad",) if r[1] == "failed" else ())

    # --- crosswalk editor: PM values (with usage) <-> athena values, saved to etl/ref/<client>/<crosswalk>.csv
    def _xw_panel(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=8)
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Label(bar, text="Crosswalk").pack(side="left")
        self.xw_name = ttk.Combobox(bar, width=34, state="readonly", values=list(self.XW_LABELS.values()))
        self.xw_name.current(0)
        self.xw_name.pack(side="left", padx=6)
        self.xw_name.bind("<<ComboboxSelected>>", lambda _e: self._xw_load())
        self.xw_prog = ttk.Progressbar(bar, mode="determinate", maximum=100, length=180)
        self.xw_prog.pack(side="left", padx=(12, 6))
        self.xw_count = ttk.Label(bar, text="", style="Muted.TLabel")
        self.xw_count.pack(side="left")
        ttk.Button(bar, text="Save & re-run ETL", style="Accent.TButton", command=lambda: self._xw_save(rerun=True)).pack(side="right")
        ttk.Button(bar, text="Save", command=self._xw_save).pack(side="right", padx=6)
        self.xw_dirty_lbl = ttk.Label(bar, text="", foreground=self.AMBER)
        self.xw_dirty_lbl.pack(side="right", padx=6)

        flt = ttk.Frame(f)
        flt.pack(fill="x", pady=(8, 0))
        ttk.Label(flt, text="Search").pack(side="left")
        self.xw_filter = tk.StringVar()
        ttk.Entry(flt, textvariable=self.xw_filter, width=28).pack(side="left", padx=6)
        self.xw_filter.trace_add("write", lambda *_: self._xw_render())
        self.xw_unmapped = tk.BooleanVar(value=False)
        ttk.Checkbutton(flt, text="Show unmapped only", variable=self.xw_unmapped, command=self._xw_render).pack(side="left", padx=8)
        ttk.Button(flt, text="Reload values", command=self._xw_load).pack(side="left")

        body = ttk.Frame(f)
        body.pack(fill="both", expand=True, pady=(8, 0))
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        self.xw_tree = ttk.Treeview(left, columns=("pm", "used", "athena", "notes"), show="headings", selectmode="browse")
        for c, t, w in (("pm", "PM value", 340), ("used", "Records", 80), ("athena", "athena value", 280), ("notes", "Notes", 180)):
            self.xw_tree.heading(c, text=t, anchor="w")
            self.xw_tree.column(c, width=w, anchor="e" if c == "used" else "w")
        ys = ttk.Scrollbar(left, orient="vertical", command=self.xw_tree.yview)
        self.xw_tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.xw_tree.pack(fill="both", expand=True)
        self.xw_tree.tag_configure("unmapped", foreground=self.RED)
        self.xw_tree.tag_configure("mapped", foreground=self.GREEN)
        self.xw_tree.bind("<<TreeviewSelect>>", lambda _e: self._xw_pick())

        edit = ttk.LabelFrame(body, text="Map the selected value", padding=10)
        edit.pack(side="left", fill="y", padx=(10, 0))
        ttk.Label(edit, text="PM value").pack(anchor="w")
        self.xw_sel = ttk.Label(edit, text="(select a row)", wraplength=260, font=("Segoe UI", 10, "bold"))
        self.xw_sel.pack(anchor="w", pady=(0, 10))
        ttk.Label(edit, text="athena value").pack(anchor="w")
        self.xw_val = tk.StringVar()
        e1 = ttk.Entry(edit, textvariable=self.xw_val, width=34)
        e1.pack(anchor="w", pady=(0, 8))
        ttk.Label(edit, text="Notes (optional)").pack(anchor="w")
        self.xw_note = tk.StringVar()
        e2 = ttk.Entry(edit, textvariable=self.xw_note, width=34)
        e2.pack(anchor="w", pady=(0, 10))
        for e in (e1, e2):
            e.bind("<Return>", lambda _e: self._xw_apply())
        self.xw_next = tk.BooleanVar(value=True)
        ttk.Checkbutton(edit, text="Then go to the next unmapped value", variable=self.xw_next).pack(anchor="w")
        ttk.Button(edit, text="Apply  (Enter)", style="Accent.TButton", command=self._xw_apply).pack(anchor="w", pady=(10, 4))
        ttk.Button(edit, text="Clear mapping", command=lambda: (self.xw_val.set(""), self._xw_apply())).pack(anchor="w")
        ttk.Label(edit, text="Kept until you press Save. No patient data.", style="Muted.TLabel",
                  justify="left", wraplength=250).pack(anchor="w", pady=(14, 0))
        self.xw_entry = e1
        self.xw_rows: dict[str, dict] = {}
        self.xw_dirty = False
        return f

    def _xw_key(self) -> str:
        label = self.xw_name.get()
        return next(k for k, v in self.XW_LABELS.items() if v == label)

    def _xw_csv(self, client: str, xw: str) -> Path:
        return HERE.parent.parent / "etl" / "ref" / client / f"{xw}.csv"

    def _xw_load(self) -> None:
        if self.xw_dirty and not messagebox.askyesno("Crosswalk", "You have unsaved mappings. Discard them?"):
            return
        try:
            run_etl, client = self._etl_runner()
        except RuntimeError as e:
            self.xw_count.config(text=str(e))
            return
        xw = self._xw_key()
        path = self._xw_csv(client, xw)
        saved = {}
        if path.exists():
            import csv
            with path.open(encoding="utf-8-sig") as fh:
                saved = {r["pm_value"].strip(): r for r in csv.DictReader(fh) if (r.get("pm_value") or "").strip()}

        def got(values, err):
            if err:
                self.xw_count.config(text=f"Could not load values: {err}")
                return
            rows = {pm: {"pm": pm, "used": n, "athena": (saved.get(pm) or {}).get("athena_value", "") or "",
                         "notes": (saved.get(pm) or {}).get("notes", "") or ""} for pm, n in values}
            for pm, r in saved.items():                      # keep saved rows even if no longer used
                rows.setdefault(pm, {"pm": pm, "used": 0, "athena": r.get("athena_value", "") or "",
                                     "notes": r.get("notes", "") or ""})
            self.xw_rows, self.xw_loaded, self.xw_dirty = rows, (client, xw), False
            self.xw_dirty_lbl.config(text="")
            self._xw_render()
        self.xw_count.config(text="Loading values from the last ETL run...")
        self.xw_tree.delete(*self.xw_tree.get_children())
        self._spawn(lambda: run_etl.Runner(client, date.today().isoformat(), False).crosswalk_values(xw), got)

    def _xw_render(self) -> None:
        sel = self.xw_tree.selection()
        self.xw_tree.delete(*self.xw_tree.get_children())
        flt = self.xw_filter.get().strip().lower()
        shown = 0
        for r in sorted(self.xw_rows.values(), key=lambda r: -r["used"]):
            if (flt and flt not in r["pm"].lower() and flt not in r["athena"].lower()) or \
                    (self.xw_unmapped.get() and r["athena"].strip()):
                continue
            shown += 1
            self.xw_tree.insert("", "end", iid=r["pm"], values=(r["pm"], self._n(r["used"]), r["athena"] or "— not mapped —",
                                                                r["notes"]), tags=("mapped",) if r["athena"].strip() else ("unmapped",))
        total = len(self.xw_rows)
        mapped = sum(bool(r["athena"].strip()) for r in self.xw_rows.values())
        self.xw_prog.config(value=100 * mapped / total if total else 0)
        self.xw_count.config(text=f"{mapped} of {total} mapped" + (f"  ·  showing {shown}" if shown != total else ""))
        if sel and self.xw_tree.exists(sel[0]):
            self.xw_tree.selection_set(sel[0])
            self.xw_tree.see(sel[0])

    def _xw_pick(self) -> None:
        sel = self.xw_tree.selection()
        if not sel or sel[0] not in self.xw_rows:
            return
        r = self.xw_rows[sel[0]]
        self.xw_sel.config(text=r["pm"])
        self.xw_val.set(r["athena"])
        self.xw_note.set(r["notes"])
        self.xw_entry.focus_set()
        self.xw_entry.icursor("end")

    def _xw_apply(self) -> None:
        sel = self.xw_tree.selection()
        if not sel or sel[0] not in self.xw_rows:
            return
        r = self.xw_rows[sel[0]]
        r["athena"], r["notes"] = self.xw_val.get().strip(), self.xw_note.get().strip()
        self.xw_dirty = True
        self.xw_dirty_lbl.config(text="● unsaved changes")
        current = sel[0]
        self._xw_render()
        if self.xw_next.get():                               # jump to the next unmapped value below the current one
            items = self.xw_tree.get_children()
            start = items.index(current) + 1 if current in items else 0
            nxt = next((i for i in list(items[start:]) + list(items[:start])
                        if not self.xw_rows[i]["athena"].strip() and i != current), None)
            if nxt:
                self.xw_tree.selection_set(nxt)
                self.xw_tree.see(nxt)

    def _xw_save(self, rerun: bool = False) -> None:
        if not getattr(self, "xw_loaded", None):
            messagebox.showinfo("Crosswalk", "Load a crosswalk first.")
            return
        import csv
        client, xw = self.xw_loaded
        path = self._xw_csv(client, xw)
        rows = sorted(self.xw_rows.values(), key=lambda r: r["pm"].lower())
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["pm_value", "athena_value", "notes"])
            for r in rows:
                if r["athena"] or r["notes"]:               # only decided rows are stored; unmapped ones are re-listed on load
                    w.writerow([r["pm"], r["athena"], r["notes"]])
        mapped = sum(bool(r["athena"]) for r in rows)
        audit("Save crosswalk", f"etl/ref/{client}/{xw}.csv", f"{mapped} mapped of {len(rows)} PM values")
        self.xw_dirty = False
        self.xw_dirty_lbl.config(text=f"✓ saved ({mapped} mapped)", foreground=self.GREEN)
        if rerun:
            self.etl_mode.set("21")                          # after a crosswalk change
            self._etl_run()

    # --- record inspector: one processed record, source value next to output value, plus its issues
    def _inspect_panel(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=8)
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Label(bar, text="Look up a").pack(side="left")
        self.ins_entity = ttk.Combobox(bar, width=12, state="readonly", values=["patient", "policy", "appointment", "encounter"])
        self.ins_entity.current(0)
        self.ins_entity.pack(side="left", padx=6)
        self.ins_key_lbl = ttk.Label(bar, text="by PM PatientId")
        self.ins_key_lbl.pack(side="left", padx=(4, 4))
        self.ins_entity.bind("<<ComboboxSelected>>", lambda _e: self.ins_key_lbl.config(text="by " + {
            "patient": "PM PatientId", "policy": "PM PatientInsuranceId", "appointment": "PM AppointmentsId",
            "encounter": "PM PatientVisitId"}[self.ins_entity.get()]))
        self.ins_key = tk.StringVar()
        ke = ttk.Entry(bar, textvariable=self.ins_key, width=16)
        ke.pack(side="left")
        ke.bind("<Return>", lambda _e: self._inspect())
        ttk.Button(bar, text="Inspect", style="Accent.TButton", command=self._inspect).pack(side="left", padx=8)
        self.ins_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Only changed or problem fields", variable=self.ins_only,
                        command=lambda: self._ins_render()).pack(side="left", padx=8)
        self.ins_tree = ttk.Treeview(f, columns=("field", "source", "output", "issue"), show="headings")
        for c, t, w in (("field", "Field", 240), ("source", "In PM (source)", 300), ("output", "Sent to athena", 300),
                        ("issue", "Rule / issue", 260)):
            self.ins_tree.heading(c, text=t, anchor="w")
            self.ins_tree.column(c, width=w, anchor="w")
        ys = ttk.Scrollbar(f, orient="vertical", command=self.ins_tree.yview)
        self.ins_tree.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.ins_tree.pack(fill="both", expand=True, pady=(8, 0))
        self.ins_tree.tag_configure("issue", foreground=self.RED)
        self.ins_tree.tag_configure("changed", foreground=self.AMBER)
        self.ins_status = ttk.Label(f, text="Shows why a value looks the way it does. Red = blanked or unmapped, amber = changed "
                                            "by a rule. Contains PHI: shown here only, never saved.", foreground=self.RED)
        self.ins_status.pack(anchor="w", pady=(6, 0))
        self.ins_rows = []
        return f

    def _ins_render(self) -> None:
        self.ins_tree.delete(*self.ins_tree.get_children())
        for values, tag in self.ins_rows:
            if self.ins_only.get() and not tag:
                continue
            self.ins_tree.insert("", "end", values=values, tags=tag)

    def _inspect(self) -> None:
        try:
            run_etl, client = self._etl_runner()
        except RuntimeError as e:
            messagebox.showerror("Inspect", str(e))
            return
        entity, key = self.ins_entity.get(), self.ins_key.get().strip()
        if not key:
            return

        def got(value, err):
            if err:
                self.ins_status.config(text=f"Inspect failed: {err}")
                return
            cols, issues = value
            self.ins_rows = []
            if not cols:
                self._ins_render()
                self.ins_status.config(text=f"No {entity} with that key in the last ETL run.")
                return
            vals = dict(cols)
            by_field = {f: f"{rule} {outcome}" for f, rule, outcome in issues}
            for name, out_val in cols:
                if name.endswith("_src") or name.endswith("_mapped"):
                    continue
                src = vals.get(f"{name}_src", vals.get(name.replace("athena_insurance_package_id", "carrier_package") + "_src"))
                issue = by_field.get(name, "")
                if name == "include_flag":
                    issue = "included in the file" if out_val == "1" else f"excluded: {vals.get('exclude_reason', '')}"
                tag = ("issue",) if issue and not issue.startswith("included") else \
                      ("changed",) if src is not None and src != out_val else ()
                self.ins_rows.append(((name.replace("_", " "), "" if src is None else src, out_val, issue), tag))
            self._ins_render()
            self.ins_status.config(text=f"{entity} {key}: {len(issues)} issue(s). Red = blanked/unmapped, amber = changed "
                                        "by a rule. PHI: shown here only.")
            audit("Inspect ETL record", f"{entity} (key sha256 {hashlib.sha256(key.encode()).hexdigest()[:12]})", "shown in app")
        self.ins_status.config(text="Loading...")
        self._spawn(lambda: run_etl.Runner(client, date.today().isoformat(), False).inspect(entity, key), got)

    def _apply_settings(self) -> None:
        saved = self.settings.get(self.stack_var.get(), {})
        for k, v in saved.items():
            if k in self.fields and v:
                self.fields[k].set(v)

    # ---------- background work: UI never blocks on AWS
    def _spawn(self, fn, on_done, *args) -> None:
        def work():
            try:
                self.results.put((on_done, fn(*args), None))
            except Exception as e:
                self.results.put((on_done, None, f"{type(e).__name__}: {e}"))
        threading.Thread(target=work, daemon=True).start()

    BRAND, BRAND_DARK, GREEN, AMBER, RED, MUTED = "#315C98", "#244677", "#2f7d4f", "#a86200", "#b23a3a", "#5b6b75"

    def _style(self) -> None:
        """One consistent, roomier look: larger text and rows, padded tabs, brand-blue primary buttons."""
        import tkinter.font as tkfont
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=10)
        s = ttk.Style(self)
        s.theme_use("clam")
        bg = "#f4f6f9"
        self.configure(bg=bg)
        s.configure(".", background=bg, font=("Segoe UI", 10))
        s.configure("TFrame", background=bg)
        s.configure("TLabel", background=bg)
        s.configure("TCheckbutton", background=bg)
        s.configure("TRadiobutton", background=bg)
        s.configure("TLabelframe", background=bg, bordercolor="#d5dbe3")
        s.configure("TLabelframe.Label", background=bg, foreground=self.BRAND_DARK, font=("Segoe UI", 10, "bold"))
        line = "#d5dbe3"
        # flat tabs: same height selected or not (clam's default 'expand' makes the selected tab jump), no bevels
        s.configure("TNotebook", background=bg, borderwidth=0, bordercolor=line, lightcolor=bg, darkcolor=bg,
                    tabmargins=(0, 0, 0, 0))
        s.configure("TNotebook.Tab", padding=(18, 7), font=("Segoe UI", 10), borderwidth=0, background="#e6ebf1",
                    foreground="#45535d", bordercolor=line, lightcolor="#e6ebf1", darkcolor="#e6ebf1")
        s.map("TNotebook.Tab", background=[("selected", "#ffffff"), ("active", "#eef2f7")],
              lightcolor=[("selected", "#ffffff"), ("active", "#eef2f7")],
              darkcolor=[("selected", "#ffffff"), ("active", "#eef2f7")],
              foreground=[("selected", self.BRAND_DARK)], expand=[("selected", (0, 0, 0, 0))])
        # flat inputs
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            s.configure(w, fieldbackground="#ffffff", bordercolor=line, lightcolor="#ffffff", darkcolor="#ffffff",
                        padding=(6, 3))
            s.map(w, bordercolor=[("focus", self.BRAND)], lightcolor=[("focus", "#ffffff")])
        s.map("TCombobox", fieldbackground=[("readonly", "#ffffff")], selectbackground=[("readonly", "#ffffff")],
              selectforeground=[("readonly", "#1d2b36")])
        s.configure("TCheckbutton", indicatorbackground="#ffffff", indicatorforeground=self.BRAND, focuscolor=bg)
        s.configure("TRadiobutton", indicatorbackground="#ffffff", indicatorforeground=self.BRAND, focuscolor=bg)
        s.configure("Treeview", rowheight=26, font=("Segoe UI", 10), fieldbackground="#ffffff", background="#ffffff")
        s.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), background="#e3e8ef", padding=(6, 4))
        s.map("Treeview", background=[("selected", "#cfe0f5")], foreground=[("selected", "#1d2b36")])
        # flat buttons: white with a thin border (secondary), solid brand blue (primary); no gradient bevel
        s.configure("TButton", padding=(12, 5), background="#ffffff", foreground="#1d2b36", bordercolor="#c3ccd7",
                    lightcolor="#ffffff", darkcolor="#ffffff", focuscolor="#ffffff", focusthickness=0, relief="solid",
                    borderwidth=1)
        s.map("TButton", background=[("disabled", "#f1f3f6"), ("pressed", "#dfe7f2"), ("active", "#eef3fa")],
              lightcolor=[("pressed", "#dfe7f2"), ("active", "#eef3fa")], darkcolor=[("pressed", "#dfe7f2"), ("active", "#eef3fa")],
              bordercolor=[("active", self.BRAND)], foreground=[("disabled", "#9aa5ae")])
        s.configure("Accent.TButton", background=self.BRAND, foreground="#ffffff", padding=(16, 6),
                    font=("Segoe UI", 10, "bold"), bordercolor=self.BRAND, lightcolor=self.BRAND, darkcolor=self.BRAND,
                    focuscolor=self.BRAND, relief="solid", borderwidth=1)
        s.map("Accent.TButton", background=[("disabled", "#9fb3cf"), ("pressed", "#1c3860"), ("active", self.BRAND_DARK)],
              lightcolor=[("disabled", "#9fb3cf"), ("pressed", "#1c3860"), ("active", self.BRAND_DARK)],
              darkcolor=[("disabled", "#9fb3cf"), ("pressed", "#1c3860"), ("active", self.BRAND_DARK)],
              bordercolor=[("disabled", "#9fb3cf"), ("active", self.BRAND_DARK)], foreground=[("disabled", "#eef2f7")])
        self._rounded_elements(s, bg)
        s.configure("Card.TFrame", background="#ffffff", relief="solid", borderwidth=1)
        s.configure("CardInner.TFrame", background="#ffffff", borderwidth=0)
        s.configure("Card.TLabel", background="#ffffff")
        s.configure("Big.Card.TLabel", background="#ffffff", font=("Segoe UI", 17, "bold"), foreground=self.BRAND_DARK)
        s.configure("Title.Card.TLabel", background="#ffffff", font=("Segoe UI", 10, "bold"), foreground=self.MUTED)
        s.configure("Muted.TLabel", foreground=self.MUTED)
        s.configure("Horizontal.TProgressbar", background=self.BRAND, troughcolor="#e3e8ef")

    def _rounded_elements(self, s: ttk.Style, bg: str) -> None:
        """Rounded buttons and underlined tabs. ttk cannot round corners itself, so the shapes are drawn as anti-aliased
        images (Pillow) and used as 9-slice element backgrounds; text and padding still come from the style."""
        try:
            from PIL import Image, ImageDraw, ImageTk
        except ImportError:                                  # without Pillow the flat style above still applies
            return
        self._ui_images = []

        def shape(w, h, r, fill, outline=None, underline=None, thick=3, k=4):
            img = Image.new("RGBA", (w * k, h * k), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            if fill or outline:
                d.rounded_rectangle([0, 0, w * k - 1, h * k - 1], radius=r * k, fill=fill, outline=outline,
                                    width=k if outline else 0)
            if underline:                                    # tab indicator on the shared baseline
                d.rectangle([0, (h - thick) * k, w * k - 1, h * k - 1], fill=underline)
            tk_img = ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS))
            self._ui_images.append(tk_img)                   # keep a reference or Tk drops the image
            return tk_img

        # buttons: (normal, hover, pressed, disabled) as (fill, outline)
        for name, states in (("Round", (("#ffffff", "#c3ccd7"), ("#eef3fa", self.BRAND), ("#dfe7f2", self.BRAND),
                                        ("#f1f3f6", "#dde3ea"))),
                             ("AccentRound", ((self.BRAND, self.BRAND), (self.BRAND_DARK, self.BRAND_DARK),
                                              ("#1c3860", "#1c3860"), ("#9fb3cf", "#9fb3cf")))):
            normal, hover, pressed, disabled = (shape(20, 20, 6, f, o) for f, o in states)
            s.element_create(f"{name}.border", "image", normal, ("disabled", disabled), ("pressed", pressed),
                             ("active", hover), border=7, sticky="nsew")
        inner = [("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]
        s.layout("TButton", [("Round.border", {"sticky": "nsew", "children": inner})])
        s.layout("Accent.TButton", [("AccentRound.border", {"sticky": "nsew", "children": inner})])
        s.configure("TButton", background=bg, padding=(8, 1))
        s.configure("Accent.TButton", background=bg, padding=(12, 2))

        # underline tabs: every tab sits on one grey baseline; the active tab gets a 3 px brand-blue bar on it.
        # Same image size in every state, so nothing shifts when you switch or hover.
        line = "#d5dbe3"
        tab_off = shape(24, 36, 0, None, underline=line, thick=1)
        tab_hover = shape(24, 36, 0, None, underline="#9fb3cf", thick=2)
        tab_on = shape(24, 36, 0, None, underline=self.BRAND, thick=3)
        s.element_create("Line.tab", "image", tab_off, ("selected", tab_on), ("active", tab_hover),
                         border=(4, 4, 4, 4), sticky="nsew")
        s.layout("TNotebook.Tab", [("Line.tab", {"sticky": "nsew", "children": [
            ("Notebook.padding", {"side": "top", "sticky": "nsew", "children": [
                ("Notebook.label", {"side": "top", "sticky": ""})]})]})])
        s.configure("TNotebook.Tab", padding=(16, 7, 16, 9), foreground="#5b6b75", background=bg)
        s.map("TNotebook.Tab", foreground=[("selected", self.BRAND), ("active", "#1d2b36")],
              background=[("selected", bg), ("active", bg)], expand=[("selected", (0, 0, 0, 0))])
        # checkboxes: rounded square, ticked = brand blue with a white check mark (clam's 'X' reads as "no")
        def box(fill, outline, tick=False, k=4, n=18):
            img = Image.new("RGBA", (n * k, n * k), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle([k, k, (n - 1) * k, (n - 1) * k], radius=4 * k, fill=fill, outline=outline, width=k + k // 2)
            if tick:
                d.line([(0.27 * n * k, 0.52 * n * k), (0.43 * n * k, 0.68 * n * k), (0.74 * n * k, 0.33 * n * k)],
                       fill="#ffffff", width=int(2.2 * k), joint="curve")
            out = ImageTk.PhotoImage(img.resize((n, n), Image.LANCZOS))
            self._ui_images.append(out)
            return out

        def radio(on, outline, k=4, n=18):
            img = Image.new("RGBA", (n * k, n * k), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse([k, k, (n - 1) * k, (n - 1) * k], fill="#ffffff", outline=outline, width=k + k // 2)
            if on:
                d.ellipse([5 * k, 5 * k, (n - 5) * k, (n - 5) * k], fill=self.BRAND)
            out = ImageTk.PhotoImage(img.resize((n, n), Image.LANCZOS))
            self._ui_images.append(out)
            return out

        s.element_create("Box.indicator", "image", box("#ffffff", "#9aa8b6"),
                         ("disabled", "selected", box("#b8c5d6", "#b8c5d6", tick=True)), ("disabled", box("#f1f3f6", "#d5dbe3")),
                         ("selected", "active", box(self.BRAND_DARK, self.BRAND_DARK, tick=True)),
                         ("selected", box(self.BRAND, self.BRAND, tick=True)), ("active", box("#ffffff", self.BRAND)),
                         sticky="")
        s.element_create("Dot.indicator", "image", radio(False, "#9aa8b6"),
                         ("disabled", radio(False, "#d5dbe3")), ("selected", radio(True, self.BRAND)),
                         ("active", radio(False, self.BRAND)), sticky="")
        for widget, ind in (("TCheckbutton", "Box.indicator"), ("TRadiobutton", "Dot.indicator")):
            base = widget[1:]                                # Checkbutton / Radiobutton element names
            s.layout(widget, [(f"{base}.padding", {"sticky": "nswe", "children": [
                (ind, {"side": "left", "sticky": ""}),
                (f"{base}.focus", {"side": "left", "sticky": "w", "children": [(f"{base}.label", {"sticky": "nswe"})]})]})])
            s.configure(widget, padding=(2, 2, 6, 2))
        s.configure("TCheckbutton", focuscolor=bg)
        s.configure("TRadiobutton", focuscolor=bg)
        s.configure("Checkbutton.label", padding=(6, 0, 0, 0))

        # content area: open at the top (the tab baseline is the separator), light border elsewhere
        s.configure("TNotebook", tabmargins=(0, 0, 0, 0), borderwidth=1, bordercolor=line, lightcolor=bg, darkcolor=bg)

    def _set_icon(self) -> None:
        """Window/taskbar icon from assets/ (rebuild with make_icon.py). A missing file just keeps the default icon."""
        try:
            import ctypes                                   # own taskbar identity, so Windows shows this icon, not Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except (AttributeError, OSError):
            pass
        try:
            self.iconbitmap(default=str(HERE / "assets" / "app-icon.ico"))
            self.icon_img = tk.PhotoImage(file=str(HERE / "assets" / "app-icon.png"))
            self.iconphoto(True, self.icon_img)
        except (tk.TclError, OSError):
            pass

    def report_callback_exception(self, exc, val, tb) -> None:   # Tk: errors raised from button clicks etc.
        log_error(val)
        self.status.set(f"Internal error ({exc.__name__}: {val}) - logged to {ERROR_LOG.name}")

    def _drain(self) -> None:
        """Deliver background results on the UI thread. One failing handler must never stop the loop: the error is
        written to monitor-errors.log (no PHI - tracebacks only) and shown in the status bar."""
        try:
            while True:
                on_done, value, err = self.results.get_nowait()
                try:
                    on_done(value, err)
                except Exception as e:
                    self.busy = False                       # never leave refresh locked by a crashed handler
                    log_error(e)
                    self.status.set(f"Internal error ({type(e).__name__}: {e}) - logged to {ERROR_LOG.name}")
        except queue.Empty:
            pass
        finally:
            self.after(300, self._drain)

    def _load_stacks(self) -> None:
        self._spawn(self.aws.migration_stacks, self._on_stacks)

    def _on_stacks(self, stacks, err) -> None:
        if err:                                         # e.g. no network yet: try again, else the box name stays empty
            self.status.set(f"Error listing client boxes: {err} - retrying in 15 s")
            self.after(15000, self._load_stacks)
            return
        self.stack_box["values"] = stacks or []
        if stacks:
            self.stack_var.set(stacks[0])
            self._apply_settings()
            self.refresh()
        else:
            self.status.set("No slh-migration client stacks found.")

    def _select_stack(self, name: str) -> None:
        """Reload the client box list and switch to `name` (e.g. right after creating it)."""
        def got(stacks, err):
            if err:
                self.status.set(f"Error listing client boxes: {err}")
                return
            self.stack_box["values"] = stacks or []
            if name in (stacks or []):
                self.stack_var.set(name)
                self._apply_settings()
                self.refresh()
        self._spawn(self.aws.migration_stacks, got)

    def refresh(self) -> None:
        if not self.stack_var.get():
            return
        if self.busy:                                   # a refresh is in flight: run another right after it
            self.refresh_pending = True
            return
        self.busy, self.refresh_pending = True, False
        self.status.set(f"Refreshing {self.stack_var.get()} (box probe, ~10 s)...")
        self._spawn(collect, self._on_snap, self.aws, self.stack_var.get())

    def _iid(self) -> str | None:
        return self.snap.instance.get("id")

    def _box_action(self, label, script, wait_s, audit_action, audit_target) -> None:
        iid = self._iid()
        if not iid:
            return
        self.status.set(f"{label}...")

        def done(value, err):
            out, errout = value if value else ("", "")
            result = "FAILED - " + err if err else (out.strip().splitlines() or ["OK"])[-1][:160]
            audit(audit_action, audit_target, result)
            self.status.set(f"{label}: {result}")
            if errout.strip():
                messagebox.showwarning(label, errout.strip()[:1500])
            self.after(1500, self.refresh)
        self._spawn(self.aws.run, done, iid, script, wait_s, f"migration-monitor: {audit_action}")

    # ---------- actions
    def _power(self, start: bool) -> None:
        iid = self._iid()
        if not iid:
            return
        verb = "start" if start else "stop"
        if not start and not messagebox.askyesno(          # starting is harmless; stopping interrupts work
                "Confirm", f"Stop instance {iid}?\n\nA running download, copy, restore or query is interrupted.\n"
                           "Database, disks and the .bak are kept."):
            return
        self._show_overlay("transition", iid)

        def done(_v, err):
            audit(f"{verb.title()} instance", iid, "FAILED - " + err if err else "requested")
            self.status.set(err or f"{verb.title()} requested for {iid}.")
            if err:
                self.ov_mode = "stale"                       # next refresh re-renders the overlay from the real state
            self.after(5000, self.refresh)
        self._spawn(self.aws.set_power, done, iid, start)

    def _copy_pull_cmd(self) -> None:
        f = {k: self.fields[k].get().strip() for k in ("sftp_host", "sftp_user", "sftp_remote", "sftp_port", "sftp_out")}
        if not all(f.values()):
            messagebox.showerror("SFTP", "Fill in host, user, remote file, port and box folder.")
            return
        if not f["sftp_out"].startswith(("/restore", "/data")):
            messagebox.showerror("SFTP", "Box folder must be under /restore or /data.")
            return
        cmd = f"sudo {BOX_DIR}/pull-sftp.sh " + " ".join(shlex.quote(f[k]) for k in
                                                         ("sftp_host", "sftp_user", "sftp_remote", "sftp_port", "sftp_out"))
        self.clipboard_clear()
        self.clipboard_append(cmd)
        self._save_settings()
        self.status.set("Start command copied - paste it in the box shell and type the SFTP password at the prompt.")

    def _open_shell(self) -> None:
        iid = self._iid()
        if iid:
            webbrowser.open(f"https://{REGION}.console.aws.amazon.com/systems-manager/session-manager/{iid}?region={REGION}")

    def _copy_to_s3(self) -> None:
        src = self.fields["copy_src"].get().strip()
        bucket = self.fields["copy_bucket"].get().strip()
        prefix = self.fields["copy_prefix"].get().strip().lstrip("/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        if not src.startswith("/restore/") or not bucket:
            messagebox.showerror("Copy to S3", "Choose a source file under /restore and a bucket.")
            return
        dst = f"s3://{bucket}/{prefix}{Path(src).name}"
        if not within_scope(dst, self._allowed_scope()):
            messagebox.showerror("Copy to S3", f"{dst}\n\nis outside what the box may write to:\n{self._allowed_scope()}")
            return
        if not messagebox.askyesno("Confirm copy", f"Copy\n  {src}\nto\n  {dst}\n\nAn existing object there is overwritten."):
            return
        self._save_settings()
        self._box_action("Copy to S3", f"sudo {BOX_DIR}/copy-to-s3.sh {shlex.quote(src)} {shlex.quote(dst)}", 60,
                         "Start S3 backup copy", f"{src} -> {dst}")

    def _restore(self) -> None:
        src = self.fields["restore_src"].get().strip()
        db = self.fields["restore_db"].get().strip()
        if not (src.startswith("/restore/") or src.startswith("s3://")) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", db):
            messagebox.showerror("Restore", "Source must be a /restore/... file or s3:// path; database name letters/digits/_.")
            return
        warn = "" if "S3_COPY_DONE" in self.snap.box.get("markers", "") or src.startswith("s3://") else \
            "\n\nNo S3 backup copy is recorded yet."
        if not messagebox.askyesno("Confirm restore", f"Restore\n  {src}\ninto database [{db}] (READ_ONLY)?{warn}"):
            return
        self._save_settings()
        script = ("systemctl is-active --quiet slh-migration-restore && echo 'restore already running' || "
                  f"systemd-run --unit=slh-migration-restore --collect {BOX_DIR}/restore-pm.sh "
                  f"{shlex.quote(src)} {shlex.quote(db)} && echo 'restore started'")
        self._box_action("Restore", script, 60, "Start restore", f"{src} -> [{db}]")

    # ---------- client access + maintenance
    def _sql_host(self) -> str:
        return self.snap.instance.get("ip", "") if self.snap.instance.get("ip", "-") != "-" else ""

    def _copy_conn(self) -> None:
        host, db = self._sql_host(), self.snap.params.get("DatabaseName", "") or "master"
        if not host:
            messagebox.showerror("Connection", "Pick a client box first (and wait for the first refresh).")
            return
        self.clipboard_clear()
        self.clipboard_append(connection_settings(host, db))
        self.status.set(f"Connection settings for {host}:1433 copied (no password).")

    def _copy_password(self) -> None:
        arn = self.snap.stack.get("SaPasswordSecretArn")
        if not arn:
            messagebox.showerror("Password", "No password secret found for this box.")
            return

        def got(pw, err):
            if err:
                self.status.set(f"Could not read the password: {err}")
                audit("Copy sa password to clipboard", arn.rsplit(":", 1)[-1], "FAILED - " + err)
                return
            self.clipboard_clear()
            self.clipboard_append(pw)
            audit("Copy sa password to clipboard", arn.rsplit(":", 1)[-1], f"OK (not shown, cleared after {PASSWORD_CLEAR_S} s)")
            self.status.set(f"sa password copied - paste it now; the clipboard is cleared in {PASSWORD_CLEAR_S} s.")
            self.after(PASSWORD_CLEAR_S * 1000, lambda: self._clear_clipboard_if(pw))
        self._spawn(self.aws.secret, got, arn)

    def _clear_clipboard_if(self, value: str) -> None:
        try:
            if self.clipboard_get() == value:            # only wipe it if the user has not copied something else since
                self.clipboard_clear()
                self.clipboard_append("")
                self.status.set("Clipboard cleared (sa password removed).")
        except tk.TclError:
            pass

    def _leftovers(self) -> None:
        project = project_tag(self.snap.params)
        if not project:
            messagebox.showerror("Leftovers", "Pick a client box first.")
            return

        def got(arns, err):
            if err:
                self.status.set(f"Leftovers check failed: {err}")
                return
            text = "\n".join(arns) if arns else "Nothing tagged with this project remains."
            messagebox.showinfo(f"Resources tagged Project={project}", f"{len(arns)} found\n\n{text}")
        self._spawn(self.aws.leftovers, got, project)

    def _deploy_console(self, action: str) -> None:
        """Destructive clean-up: confirm here, then run deploy.ps1 in a visible console where it asks for its own
        typed confirmation (DELETE-STAGING / the stack name). Nothing is deleted without both."""
        client = self.snap.params.get("ClientCode", "")
        if not client:
            messagebox.showerror(action, "Pick a client box first.")
            return
        what = {"tune-down": "the /restore staging disk INCLUDING the kept Neurology.bak copy (the S3 copy stays)",
                "teardown": "the WHOLE box: instance, database disk (restored PHI database), staging disk, "
                            "security group, IAM role and sa secret (S3 files are not touched)"}[action]
        if not messagebox.askyesno(f"Confirm {action}", f"This permanently deletes {what}.\n\nIt cannot be undone.\n\n"
                                   "A console window opens next and asks you to type a confirmation. Continue?",
                                   icon="warning", default="no"):
            return
        audit(f"Opened deploy.ps1 -Action {action} console", client, "launched - deletion only after typed confirmation")
        subprocess.Popen(["powershell.exe", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(DEPLOY_PS1),
                          "-Action", action, "-Client", client], cwd=str(DEPLOY_PS1.parent),
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))

    def _service(self, verb: str) -> None:
        if verb == "restart" and not messagebox.askyesno("Confirm", "Restart SQL Server? Running queries and a running "
                                                                    "restore are interrupted."):
            return
        script = (f"timeout 120 systemctl {verb} mssql-server; echo \"mssql-server: $(systemctl is-active mssql-server)\"")
        self._box_action(f"{verb.title()} SQL Server", script, 150, f"{verb.title()} SQL Server", "mssql-server")

    # ---------- SQL
    def _open_sql(self) -> None:
        path = filedialog.askopenfilename(title="Open SQL file", filetypes=[("SQL", "*.sql"), ("All files", "*.*")],
                                          initialdir=str(SQL_DIR))
        if path:
            self._load_sql(Path(path))

    def _load_sql(self, path: Path) -> None:
        self.sql_text.delete("1.0", "end")
        self.sql_text.insert("1.0", path.read_text(encoding="utf-8-sig"))
        self.fields["ex_name"].set(path.stem + ".psv")
        self.status.set(f"Loaded {path.name}")

    def _sql_checked(self) -> str | None:
        sql = self.sql_text.get("1.0", "end").strip()
        ok, why = read_only_sql(sql)
        if not ok:
            messagebox.showerror("Query blocked", why)
            return None
        return sql

    def _show_result(self, text: str, sets=(), truncated: bool = False) -> None:
        """Result sets become grid tabs (first one selected); everything else goes to Messages."""
        self._clear_grids()
        for n, (cols, rows) in enumerate(sets, 1):
            cut = " - TRUNCATED" if truncated and n == len(sets) else ""
            self._grid_tab(cols, rows, f"Result {n} ({len(rows)} rows{cut})")
        self.res_nb.select(0 if sets else self.res_nb.tabs()[-1])
        self.result_text.configure(state="normal")
        self.result_text.delete("1.0", "end")
        self.result_text.insert("1.0", text)
        self.result_text.configure(state="disabled")

    def _run_query(self) -> None:
        sql, iid, db = self._sql_checked(), self._iid(), self.sql_db.get().strip() or "master"
        if not sql or not iid:
            return
        try:
            cap = max(1, min(5000, int(self.row_cap.get())))
        except ValueError:                      # blank = the on-screen maximum
            cap = 5000
        # unit-separator columns so values containing | , ; never split a column; printf works in dash and bash.
        # Output is gzip+base64: SSM returns only ~24k characters, compression fits roughly 5-10x more rows.
        script = (sql_upload(f"SET NOCOUNT ON; SET ROWCOUNT {cap};\n{sql}") + SA_ENV + "; " +
                  f"{{ {SQLCMD} -b -W -s \"$(printf '\\037')\" -f o:65001 -d {shlex.quote(db)} -i \"$Q\" 2>&1; }} "
                  "| gzip -9 | base64 -w0; rm -f \"$Q\"; unset SQLCMDPASSWORD")
        self.run_btn.state(["disabled"])
        self.status.set(f"Running query on [{db}]...")
        digest = hashlib.sha256(sql.encode()).hexdigest()[:12]

        def done(value, err):
            self.run_btn.state(["!disabled"])
            text, cut = ("", False) if err else decode_payload(value[0])
            sets, msgs = ([], [err]) if err else parse_sqlcmd(text + value[1])
            note = (f"Only the first {sum(len(r) for _, r in sets)} rows fit (AWS returns ~24k characters per command). "
                    "For all rows use 'Run as extract' + Download, or select fewer columns.") if cut else ""
            if note:
                msgs.insert(0, note)
            self._show_result("\n".join(msgs) or "(no messages)", sets, truncated=cut)
            audit("Ad-hoc read-only query", f"db [{db}], query sha256 {digest}, row cap {cap}",
                  "FAILED - " + err if err else "OK (results shown in app only)")
            rows = sum(len(r) for _, r in sets)
            self.status.set(f"[{db}]: {rows} rows" + (" - TRUNCATED, see note" if cut else
                                                      f" (row cap {cap})" if rows >= cap else ""))
            if note:
                messagebox.showwarning("Results truncated", note)
        self._spawn(self.aws.run, done, iid, script, QUERY_WAIT_S, "migration-monitor: read-only query")

    def _run_extract(self) -> None:
        sql, iid, db = self._sql_checked(), self._iid(), self.sql_db.get().strip()
        if not sql or not iid:
            return
        f = {k: self.fields[k].get().strip() for k in ("ex_dir", "ex_name", "ex_s3")}
        f["ex_delim"] = normalize_delim(self.fields["ex_delim"].get())
        if not f["ex_delim"]:
            messagebox.showerror("Extract", "Delimiter must be one character (or \\t for tab).")
            return
        s3 = ""
        if self.ex_copy.get():
            s3 = f["ex_s3"] if f["ex_s3"].endswith("/") else f["ex_s3"] + "/"
            scopes = [x for x in (self._extract_scope(), self._allowed_scope()) if x]
            if not any(within_scope(s3, x) for x in scopes):
                messagebox.showerror("Extract", f"{s3}\n\nis outside what the box may write to:\n" + "\n".join(scopes))
                return
        if not db or db == "master":
            messagebox.showerror("Extract", "Choose the restored database first.")
            return
        if not messagebox.askyesno("Confirm extract", f"Run the query on [{db}] and write\n  {f['ex_dir']}/{f['ex_name']}"
                                                      + (f"\nthen copy to\n  {s3}{f['ex_name']}" if s3 else "") + "?"):
            return
        self._save_settings()
        script = (sql_upload(sql) + f"sudo {BOX_DIR}/run-extract.sh {shlex.quote(db)} \"$Q\" {shlex.quote(f['ex_dir'])} "
                  f"{shlex.quote(f['ex_name'])} {shlex.quote(f['ex_delim'])} {shlex.quote(s3)}; rm -f \"$Q\"")
        self.ex_btn.state(["disabled"])
        self.status.set(f"Running extract on [{db}] (up to {EXTRACT_WAIT_S // 60} min)...")

        def done(value, err):
            self.ex_btn.state(["!disabled"])
            out = err or (value[0] + value[1])
            result_line = next((l for l in out.splitlines() if l.startswith("RESULT ")), "")
            self._show_result(out[-4000:])
            audit("Run extract", f"db [{db}] -> {f['ex_dir']}/{f['ex_name']}" + (f" + {s3}" if s3 else ""),
                  result_line or ("FAILED - " + (err or out.strip().splitlines()[-1] if out.strip() else "no output")))
            self.status.set(result_line or "Extract finished with errors - see Results.")
            self.after(1500, self.refresh)
            m = re.search(r"\bs3=(s3://\S+)", result_line)
            if m and within_scope(m.group(1), self._extract_scope()) and \
                    messagebox.askyesno("Extract done", f"{result_line}\n\nDownload this file to this PC now?"):
                self._download([m.group(1)])
        self._spawn(self.aws.run, done, iid, script, EXTRACT_WAIT_S, "migration-monitor: extract")

    def _allowed_scope(self) -> str:
        b, p = self.snap.params.get("BackupCopyBucket", ""), self.snap.params.get("BackupCopyPrefix", "")
        return f"s3://{b}/{p}" if b else ""

    def _extract_scope(self) -> str:
        """Shared-bucket extracts folder: the box may write here and this app's key may read it (for downloads)."""
        client = self.snap.params.get("ClientCode", "")
        return client_box.data_root(client) + "extracts/" if client in client_box.CLIENT_FOLDERS else ""

    # ---------- download extracts to this PC
    def _download_dialog(self) -> None:
        scope = self._extract_scope()
        if not scope:
            messagebox.showerror("Download", "Pick a client box first.")
            return
        self.status.set(f"Listing {scope} ...")

        def listed(files, err):
            if err:
                self.status.set(f"Listing failed: {err}")
                return
            if not files:
                messagebox.showinfo("Download", f"No extracts in\n{scope}\nyet. Run an extract with 'Copy to S3' first.")
                return
            win = tk.Toplevel(self)
            win.title("Download extract to this PC")
            win.geometry("720x360")
            ttk.Label(win, text=f"Files in {scope}", padding=8).pack(anchor="w")
            tree = ttk.Treeview(win, columns=("file", "size", "modified"), show="headings", selectmode="extended")
            for c, w in (("file", 420), ("size", 110), ("modified", 150)):
                tree.heading(c, text=c.title(), anchor="w")
                tree.column(c, width=w, anchor="w")
            for key, size, mod in files:
                tree.insert("", "end", iid=key, values=(key[len(s3_split(scope)[1]):], human(size), mod))
            tree.pack(fill="both", expand=True, padx=8)

            def go():
                keys = list(tree.selection())
                if keys:
                    win.destroy()
                    self._download([f"s3://{s3_split(scope)[0]}/{k}" for k in keys], dict((k, s) for k, s, _ in files))
            ttk.Button(win, text="Download selected", command=go).pack(anchor="e", padx=8, pady=8)
        self._spawn(self.aws.list_files, listed, scope)

    def _download(self, uris: list[str], sizes: dict | None = None) -> None:
        folder = filedialog.askdirectory(title="Save extracts to (local folder)",
                                         initialdir=self.fields["dl_dir"].get() or str(Path.home() / "Downloads"))
        if not folder:
            return
        self.fields["dl_dir"].set(folder)
        self._save_settings()
        sizes = sizes or {}
        total = sum(sizes.get(s3_split(u)[1], 0) for u in uris) or None
        self.dl_done, self.dl_total, self.dl_t0 = 0, total, time.time()
        self.dl_btn.state(["disabled"])
        self.bf_btn.state(["disabled"])
        for bar in (self.dl_bar, self.bf_bar):
            bar.config(mode="determinate" if total else "indeterminate", value=0)
            if not total:
                bar.start(15)

        def tick(n):                       # called from the download thread: only touches plain numbers
            self.dl_done += n

        def work():
            got = []
            for u in uris:
                dest = local_target(folder, s3_split(u)[1])
                got.append((u, dest, self.aws.download(u, dest, tick)))
            return got

        def done(got, err):
            self.dl_btn.state(["!disabled"])
            self.bf_btn.state(["!disabled"])
            for bar in (self.dl_bar, self.bf_bar):
                bar.stop()
                bar.config(mode="determinate", value=100 if not err else 0)
            for u, dest, size in got or []:
                audit("Download extract to local PC", f"{u} -> {dest}", f"OK ({human(size)})")
            if err:
                audit("Download extract to local PC", ", ".join(uris), "FAILED - " + err)
            text = f"FAILED: {err}" if err else f"Done - saved {len(got)} file(s) to {folder}"
            for lbl in (self.dl_lbl, self.bf_lbl):
                lbl.config(text=text)
            self.status.set(text)
        self._spawn(work, done)
        self._dl_progress()

    def _dl_progress(self) -> None:
        if "disabled" not in self.dl_btn.state():
            return
        el = max(time.time() - self.dl_t0, 0.001)
        rate = self.dl_done / el
        if self.dl_total:
            pct = min(100.0, 100 * self.dl_done / self.dl_total)
            left = (self.dl_total - self.dl_done) / rate if rate else 0
            text = f"{pct:.0f}%  {human(self.dl_done)} of {human(self.dl_total)}  {human(rate)}/s  ~{int(left)} s left"
            for bar in (self.dl_bar, self.bf_bar):
                bar.config(value=pct)
        else:
            text = f"{human(self.dl_done)}  {human(rate)}/s"
        for lbl in (self.dl_lbl, self.bf_lbl):            # SQL-tab extract bar and the Box files tab bar
            lbl.config(text="Downloading: " + text)
        self.status.set("Downloading: " + text)
        self.after(500, self._dl_progress)

    # ---------- rendering
    def _on_snap(self, s: Snapshot, err) -> None:
        self.busy = False
        if err or s is None:
            self.status.set(f"Error: {err} - retrying in 15 s")
            if self.after_id:
                self.after_cancel(self.after_id)
            self.after_id = self.after(15000, self.refresh)  # keep the loop alive after a failed refresh
            return
        self.snap = s
        if s.error:
            self.status.set(f"{s.taken}  Error: {s.error}")
        inst, box = s.instance, s.box
        running = inst.get("state") == "running"
        self.start_btn.state(["!disabled"] if inst.get("state") == "stopped" else ["disabled"])
        self.stop_btn.state(["!disabled"] if running else ["disabled"])

        stages = stage_states(box, s.dbs)
        moving = {"SFTP download": (box.get("pull_bytes"), box.get("pull_total")),
                  "S3 backup copy": (box.get("s3copy_read"), box.get("s3copy_total"))}
        self._show_overlay(overlay_mode(inst.get("state", "")), inst.get("id", ""))
        for (frame, title, state, detail, bar, speed), (name, st, det, fr) in zip(self.stage_labels, stages):
            title.config(text=name)
            badge, show_bar = card_view(st, fr)
            state.config(text=badge, fg=COLORS[st])
            detail.config(text=det)
            frame.config(highlightbackground=COLORS[st], highlightthickness=2)
            if not show_bar:                            # finished / waiting: health badge only, no bar
                bar.stop()
                bar.pack_forget()
            else:
                if not bar.winfo_ismapped():
                    show_bar_widget(bar, detail)
                if fr is None:
                    if str(bar.cget("mode")) != "indeterminate":
                        bar.config(mode="indeterminate")
                        bar.start(15)                   # animates continuously between refreshes
                else:
                    bar.stop()
                    bar.config(mode="determinate", value=fr * 100)
            speed.config(text=self._speed(name, st, *moving.get(name, (None, None))))
            if speed.cget("text"):                      # speed line only while something is moving
                if not speed.winfo_ismapped():
                    speed.pack(fill="x")
            else:
                speed.pack_forget()

        scope = self._allowed_scope()
        self.scope_lbl.config(text=f"Box may write to: {scope}*" if scope else "Box may write to: (no backup bucket set)")
        if scope:
            bucket, _, prefix = scope[5:].partition("/")
            if not self.fields["copy_bucket"].get():
                self.fields["copy_bucket"].set(bucket)
            if not self.fields["copy_prefix"].get():
                self.fields["copy_prefix"].set(prefix)
        if self._extract_scope() and not self.fields["ex_s3"].get():
            self.fields["ex_s3"].set(self._extract_scope())
        if not self.fields["restore_db"].get():
            self.fields["restore_db"].set(s.params.get("DatabaseName", ""))
        self.conn_lbl.config(text=f"Host: {self._sql_host() or '-'}   Port: 1433   User: sa   "
                                  f"Database: {s.params.get('DatabaseName', '') or '-'}"
                                  + ("" if running else "   (box is stopped)"))
        baks = [f["path"] for f in s.files if f["path"].startswith("/restore/")]
        self.copy_src["values"] = baks
        self.restore_src["values"] = baks
        for key in ("copy_src", "restore_src"):
            if not self.fields[key].get() and baks:
                self.fields[key].set(baks[0])
        self.sql_db["values"] = ["master"] + [d["name"] for d in s.dbs]
        if s.dbs and self.sql_db.get() == "master":
            self.sql_db.set(s.dbs[0]["name"])
        markers = box.get("markers", "")
        self.copy_btn.state(["!disabled"] if "SFTP_PULL_DONE" in markers else ["disabled"])
        self.restore_btn.state(["!disabled"] if running and box.get("mssql") == "active" else ["disabled"])

        uptime = int(box["uptime"]) if box.get("uptime") else None
        rows = [("Stack", f"{self.stack_var.get()}  [{s.stack.get('Status', '-')}]"),
                ("Instance", f"{inst.get('id', '-')}  {inst.get('type', '')}  {inst.get('state', '-').upper()}"),
                ("SQL endpoint (over VPN)", s.stack.get("SqlEndpoint", "-")),
                ("Availability zone", inst.get("az", "-")),
                ("Uptime", f"{uptime // 3600} h {uptime % 3600 // 60} min" if uptime is not None else "-"),
                ("SQL Server", f"{box.get('mssql', '-')}   {box.get('sqlver', '')}"),
                ("SFTP download (lftp)", f"{box.get('lftp', '-')}   {human(box.get('pull_bytes'))} written   "
                                         f"{box.get('pull_target', '')}"),
                ("S3 copy / restore services", f"{box.get('s3copy_unit', '-') or '-'} / {box.get('restore_unit', '-') or '-'}"),
                ("Backup copy scope", scope or "-"),
                ("Markers", markers or "-"),
                ("Owner / ExpiresOn tags", f"{inst.get('owner', '-')} / {inst.get('expires', '-')}")]
        for m in ("/data", "/restore"):
            v = box.get(f"disk_{m}")
            if v:
                size, used, avail = v.split(",")
                rows.append((f"Disk {m}", f"{human(used)} used of {human(size)}  ({human(avail)} free)"))
        self._fill(self.overview, rows)
        self._fill(self.db_tree, [(d["name"], d["state"], d["mode"], f"{d['size_mb']} MB") for d in s.dbs]
                   or ([("(no user databases yet)", "", "", "")] if running else []))
        self._fill(self.file_tree, [(f["path"], human(f["size"]), f.get("modified", "")) for f in s.files])

        logs = dict(s.logs)
        try:
            logs["audit"] = AUDIT_LOG.read_text(encoding="utf-8-sig")
        except OSError as e:
            logs["audit"] = f"Cannot read {AUDIT_LOG}: {e}"
        for key, txt in self.log_texts.items():
            txt.configure(state="normal")
            txt.delete("1.0", "end")
            txt.insert("1.0", logs.get(key) or "(empty / not started)")
            txt.see("end")
            txt.configure(state="disabled")

        if not s.error:
            self.status.set(f"Updated {s.taken}  |  profile {PROFILE}  |  views read-only, actions audited")
        if self.after_id:
            self.after_cancel(self.after_id)
        if self.refresh_pending:                        # someone asked for a refresh while this one was running
            self.after_id = self.after(1000, self.refresh)
        elif self.ov_mode == "transition":              # starting / stopping: poll regardless of the auto-refresh box
            self.after_id = self.after(10000, self.refresh)
        elif self.auto_var.get():
            busy = any(st == "now" for _n, st, _d, _f in stages)
            self.after_id = self.after((15 if busy else AUTO_REFRESH_S) * 1000, self.refresh)

    def _speed(self, name: str, state: str, done, total) -> str:
        """Speed and time left from the previous sample of the same stage (bytes are cumulative)."""
        if state != "now" or done in (None, ""):
            self.samples.pop(name, None)
            return ""
        now, cur = time.time(), float(done)
        prev = self.samples.get(name)
        self.samples[name] = (now, cur)
        if not prev or now <= prev[0] or cur < prev[1]:
            return "measuring speed..."
        rate = (cur - prev[1]) / (now - prev[0])
        if rate <= 0:
            return "no progress since last check"
        eta = ""
        if total not in (None, ""):
            left = max(0.0, float(total) - cur) / rate
            eta = f"  ~{int(left // 60)} min {int(left % 60)} s left"
        return f"{human(rate)}/s{eta}"

    @staticmethod
    def _fill(tree: ttk.Treeview, rows) -> None:
        tree.delete(*tree.get_children())
        for r in rows:
            tree.insert("", "end", values=r)


class NewClientDialog(tk.Toplevel):
    """'+ New client box': fill the form -> Preview (change set, nothing launched) -> Create (live progress).
    Names come from client_box.standard_names, so every client follows the same convention."""

    def __init__(self, app: "MonitorApp") -> None:
        super().__init__(app)
        self.app, self.preview_arn, self.spec = app, None, None
        self.title("New client box")
        self.geometry("1040x700")
        self.transient(app)
        self.v: dict[str, tk.Variable] = {}
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        left, right = ttk.Frame(body), ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        right.pack(side="left", fill="both", padx=(12, 0))

        c = self._section(left, "1 · Client")
        self._row(c, 0, "client_code", "Client code", "", hint="2-10 lowercase, e.g. acme")
        self._row(c, 1, "client_name", "Client name", "", hint="shown in the Client tag")
        self._row(c, 2, "source_system", "Source system", "athenapm", values=client_box.SOURCE_SYSTEMS,
                  hint="short code, max 8: athenapm = athenaPractice PM")
        self._row(c, 3, "target_system", "Target system", "athenaone", values=client_box.TARGET_SYSTEMS,
                  hint="short code, max 9")
        self._row(c, 4, "owner", "Owner", "slh-data-migration-team", hint="accountable for clean-up")
        self._row(c, 5, "expires_on", "Expires on", f"{date.today().year + 1}-{date.today():%m}-28", hint="YYYY-MM-DD")

        s = self._section(left, "2 · Size and storage")
        self._row(s, 0, "instance_type", "Instance type", "r6i.large", values=client_box.INSTANCE_TYPES,
                  readonly=True, hint="r6i.large = 2 vCPU / 16 GB")
        self._row(s, 1, "data_gb", "Database disk GB", "500", hint="~3-4x the .bak size")
        self.v["staging"] = tk.BooleanVar(value=True)
        ttk.Checkbutton(s, text="Staging disk for the .bak (delete later with Tune-down)", variable=self.v["staging"],
                        command=self._refresh).grid(row=2, column=0, columnspan=3, sticky="w", pady=2)
        self._row(s, 3, "staging_gb", "Staging disk GB", "200", hint="> .bak size; must differ from database disk")
        self._row(s, 4, "database", "Database name", "", hint="empty = <source>_<client>")
        self._row(s, 5, "backup_object", "Backup in S3 (optional)", "", hint="inside the client folder, e.g. incoming/PM.bak")

        n = self._section(left, "3 · Network and access")
        self._row(n, 0, "vpc_id", "VPC", client_box.DEFAULT_VPC, hint="SLH-All-vpc")
        self._row(n, 1, "subnet_id", "Private subnet", client_box.DEFAULT_SUBNET, hint="SLH-Prod-1b-private")
        self._row(n, 2, "vpn_cidr", "Mumbai VPN range", client_box.DEFAULT_VPN_CIDR)
        self._row(n, 3, "vpn_server_sg", "Virginia VPN server SG", client_box.DEFAULT_VPN_SERVER_SG, hint="empty = off")

        ttk.Label(right, text="4 · Review - names that will be created", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.names = ttk.Treeview(right, columns=("what", "name"), show="headings", height=9)
        self.names.heading("what", text="What", anchor="w")
        self.names.heading("name", text="Standard name", anchor="w")
        self.names.column("what", width=130)
        self.names.column("name", width=360)
        self.names.pack(fill="x", pady=(4, 8))
        self.cost = ttk.Label(right, justify="left")
        self.cost.pack(anchor="w")
        self.errors = tk.Label(right, fg="#b23a3a", justify="left", anchor="w", wraplength=480)
        self.errors.pack(fill="x", pady=(8, 4))
        self.changes = tk.Text(right, height=9, width=60, font=("Consolas", 9), state="disabled")
        self.changes.pack(fill="both", expand=True)
        self.bar = ttk.Progressbar(right, mode="determinate", maximum=100)
        self.bar.pack(fill="x", pady=(8, 2))
        self.progress = ttk.Label(right, text="")
        self.progress.pack(anchor="w")

        btns = ttk.Frame(self, padding=(12, 0, 12, 12))
        btns.pack(fill="x")
        ttk.Button(btns, text="Close", command=self._close).pack(side="right")
        self.create_btn = ttk.Button(btns, text="Create box", command=self._create, state="disabled")
        self.create_btn.pack(side="right", padx=6)
        self.preview_btn = ttk.Button(btns, text="Preview (nothing is created)", command=self._preview)
        self.preview_btn.pack(side="right")
        self.protocol("WM_DELETE_WINDOW", self._close)
        for var in self.v.values():
            var.trace_add("write", lambda *_: self._refresh())
        self._refresh()

    # --- form helpers
    @staticmethod
    def _section(parent, title) -> ttk.LabelFrame:
        f = ttk.LabelFrame(parent, text=title, padding=8)
        f.pack(fill="x", pady=(0, 8))
        f.columnconfigure(1, weight=1)
        return f

    def _row(self, parent, row, key, label, default, values=None, readonly=False, hint="") -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 6), pady=2)
        self.v[key] = tk.StringVar(value=default)
        w = ttk.Combobox(parent, textvariable=self.v[key], values=values, state="readonly" if readonly else "normal",
                         width=30) if values else ttk.Entry(parent, textvariable=self.v[key], width=32)
        w.grid(row=row, column=1, sticky="we", pady=2)
        if hint:
            ttk.Label(parent, text=hint, foreground="#5b6b75").grid(row=row, column=2, sticky="w", padx=6)

    def _read(self) -> client_box.ClientSpec:
        g = {k: v.get() for k, v in self.v.items()}

        def num(k, d):
            try:
                return int(str(g[k]).strip())
            except ValueError:
                return d
        return client_box.ClientSpec(
            client_code=g["client_code"].strip(), client_name=g["client_name"], source_system=g["source_system"].strip(),
            target_system=g["target_system"].strip(), owner=g["owner"], expires_on=g["expires_on"].strip(),
            instance_type=g["instance_type"], data_gb=num("data_gb", 0), staging=bool(g["staging"]),
            staging_gb=num("staging_gb", 0), database=g["database"].strip(), vpc_id=g["vpc_id"].strip(),
            subnet_id=g["subnet_id"].strip(), vpn_cidr=g["vpn_cidr"].strip(), vpn_server_sg=g["vpn_server_sg"].strip(),
            backup_object=g["backup_object"].strip())

    def _refresh(self) -> None:
        """Live preview of names, cost and problems; any edit invalidates an earlier preview."""
        for key in ("client_code", "source_system", "target_system"):     # tidy codes as they are typed
            raw = self.v[key].get()
            if client_box.normalize_code(raw) != raw:
                self.v[key].set(client_box.normalize_code(raw))            # re-enters _refresh with the clean value
                return
        spec = self._read()
        self.names.delete(*self.names.get_children())
        for k, val in client_box.standard_names(spec).items():
            self.names.insert("", "end", values=(k, val))
        c = client_box.monthly_cost(spec.instance_type, spec.data_gb, spec.staging_gb, spec.staging)
        self.cost.config(text=f"Estimated cost: ~${c['total']:,.0f}/month running 24x7 "
                              f"(compute ${c['compute']:,.0f} + disks ${c['disks']:,.0f}); "
                              f"~${c['stopped']:,.0f}/month while stopped.")
        errs = client_box.validate(spec)
        self.errors.config(text="\n".join("• " + e for e in errs))
        self.preview_btn.state(["disabled"] if errs else ["!disabled"])
        if self.preview_arn and spec != self.spec:
            self._discard()

    def _show_changes(self, text: str) -> None:
        self.changes.configure(state="normal")
        self.changes.delete("1.0", "end")
        self.changes.insert("1.0", text)
        self.changes.configure(state="disabled")

    # --- preview / create
    def _preview(self) -> None:
        spec = self._read()
        if client_box.validate(spec):
            return
        name = client_box.standard_names(spec)["Stack"]
        self.preview_btn.state(["disabled"])
        self.progress.config(text=f"Checking {name} ...")
        self.bar.config(mode="indeterminate")
        self.bar.start(12)

        def work():
            if self.app.aws.stack_exists(name):
                raise RuntimeError(f"{name} already exists - pick it in the Client box list instead")
            return self.app.aws.preview_create(spec)

        def done(value, err):
            self.bar.stop()
            self.bar.config(mode="determinate", value=0)
            self.preview_btn.state(["!disabled"])
            if err:
                self.progress.config(text=f"Preview failed: {err}")
                audit("New client box - preview", name, "FAILED - " + err)
                return
            self.preview_arn, changes = value
            self.spec, self.total = spec, max(1, len(changes))
            lines = [f"{c['ResourceChange']['Action']:<6} {c['ResourceChange']['ResourceType']:<32} "
                     f"{c['ResourceChange']['LogicalResourceId']}" for c in changes]
            self._show_changes(f"{len(changes)} resources will be created:\n" + "\n".join(lines))
            self.progress.config(text="Preview ready - nothing created yet. Review, then 'Create box'.")
            self.create_btn.state(["!disabled"])
            audit("New client box - preview", name, f"OK ({len(changes)} resources, nothing created)")
        self.app._spawn(work, done)

    def _create(self) -> None:
        spec, name = self.spec, client_box.standard_names(self.spec)["Stack"]
        c = client_box.monthly_cost(spec.instance_type, spec.data_gb, spec.staging_gb, spec.staging)
        if not messagebox.askyesno("Create client box", f"Create {name}?\n\n{spec.instance_type}, {spec.data_gb} GB "
                                   f"database disk" + (f" + {spec.staging_gb} GB staging" if spec.staging else "") +
                                   f"\n~${c['total']:,.0f}/month while running.\n\nSQL Server installs itself in ~10 "
                                   "minutes after the box starts.", parent=self):
            return
        arn, self.preview_arn = self.preview_arn, None
        self.create_btn.state(["disabled"])
        self.preview_btn.state(["disabled"])

        def done(_v, err):
            if err:
                self.progress.config(text=f"Create failed to start: {err}")
                audit("New client box - create", name, "FAILED - " + err)
                return
            audit("New client box - create", name, "started")
            self._poll(name)
        self.app._spawn(self.app.aws.execute, done, arn)

    def _poll(self, name: str) -> None:
        def done(value, err):
            if not self.winfo_exists():
                return
            if err:
                self.progress.config(text=f"Status check failed: {err} - retrying")
                self.after(10000, lambda: self._poll(name))
                return
            status, created, fail = value
            self.bar.config(value=100 * min(created, self.total) / self.total)
            self.progress.config(text=f"{status}: {created} of {self.total} resources" + (f" - {fail}" if fail else ""))
            if status == "CREATE_COMPLETE":
                self.bar.config(value=100)
                self.progress.config(text=f"{name} created. SQL Server is installing itself (~10 min) - "
                                          "follow it on the main screen.")
                audit("New client box - create", name, "CREATE_COMPLETE")
                self.app.after(500, lambda: self.app._select_stack(name))
            elif status.endswith(("FAILED", "ROLLBACK_COMPLETE", "ROLLBACK_IN_PROGRESS")):
                audit("New client box - create", name, f"{status} - {fail}")
                messagebox.showerror("Create failed", f"{status}\n\n{fail}\n\nCloudFormation rolls back automatically; "
                                     "nothing is left running.", parent=self)
            else:
                self.after(10000, lambda: self._poll(name))
        self.app._spawn(self.app.aws.create_progress, done, name)

    def _discard(self) -> None:
        if not self.preview_arn:
            return
        arn, stack, self.preview_arn = self.preview_arn, client_box.standard_names(self.spec)["Stack"], None
        self.create_btn.state(["disabled"])
        self._show_changes("")
        self.progress.config(text="Preview discarded (the form changed) - preview again.")
        self.app._spawn(self.app.aws.discard_preview, lambda _v, _e: None, stack, arn)

    def _close(self) -> None:
        self._discard()
        self.destroy()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--selftest", action="store_true", help="fetch once, print a summary, exit")
    args = ap.parse_args()
    aws = AwsFacade()
    if args.selftest:
        stacks = aws.migration_stacks()
        print("stacks:", stacks)
        if stacks:
            s = collect(aws, stacks[0])
            print("error:", s.error or "-")
            print("instance:", json.dumps(s.instance))
            print("params:", {k: s.params.get(k) for k in ("BackupCopyBucket", "BackupCopyPrefix", "DatabaseName")})
            print("box:", json.dumps(s.box))
            print("files:", s.files)
            print("dbs:", s.dbs)
            print("stages:", [(n, st, d, None if f is None else round(f, 3))
                              for n, st, d, f in stage_states(s.box, s.dbs)])
            print("logs:", {k: len(v.splitlines()) for k, v in s.logs.items()}, "lines")
        return
    MonitorApp(aws).mainloop()


if __name__ == "__main__":
    main()
