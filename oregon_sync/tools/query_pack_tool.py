"""Our side of the signed query packs: make the key, build + sign a pack from the repo's SQL folders, publish it to S3, and
run one report through the agent (send a run_report command, wait for the result, save the CSV).

    py -m oregon_sync.tools.query_pack_tool make-key                       # once; then type the key into the box secrets
    py -m oregon_sync.tools.query_pack_tool build --version 20261127.1 --daytime A0,A1,A4
    py -m oregon_sync.tools.query_pack_tool publish --version 20261127.1 [--profile admin]
    py -m oregon_sync.tools.query_pack_tool run --report Q5 [--pack 20261127.1] [--profile admin]
    py -m oregon_sync.tools.query_pack_tool health [--deep] [--profile admin]   # is the agent running? (ping)
    py -m oregon_sync.tools.query_pack_tool extract --report PM_E01 --out-dir <folder outside the repo>   # agent 3.0.0

Pack contents: every statement of sql/oregon_migration_queries/4_ehr_audit/EHR_Axx_*.sql (id Axx, or AxxA, AxxB... when a
file holds several) and 5_ehr_reports/<ID>_*.sql (id = the prefix). Each must pass query_pack.check_read_only. Queries run
only inside the agent's window unless named in --daytime (a file code such as A0 covers A0A, A0B, ...). A pack version is immutable: build and publish refuse an existing
one. Extracts (agent 3.0.0): the athena import queries named in EXTRACTS (1_pm_extract/PM_E01..E03, E05) are rendered to one
plain SELECT (DECLAREd values inlined, session SETs dropped), signed as kind "extract" and run only by run_extract; their
file is patient data and is saved only outside the repo. Patient-level reports (agent 3.7.0): 8_ehr_patient_level/L<n>_*.sql
may return MRNs / document ids (example charts for a call); signed patient_level with the agent's
1,000,000-row ceiling (the 5,000 cap went 12/18: the CRN file), uploaded under
sync/extracts/ and saved only under oregon_work (--phi-results). Every other report keeps the identifier guard.
The key (32 random bytes, hex) lives in a file in your profile and in the box's secrets file; it is never printed,
logged or passed on the command line."""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import re
import secrets
import shutil
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from ehr_bridge import clinical_extract
from oregon_sync.common import keys
from oregon_sync.common import query_pack as qp
from oregon_sync.common.protocol import (
    Command,
    ProtocolError,
    Result,
    decode_result,
    encode,
)

APP = Path(__file__).resolve().parents[2]
DEFAULT_QUERIES = APP / "sql" / "oregon_migration_queries"
DEFAULT_OUT = APP / "dist" / "query_packs"
DEFAULT_RESULTS = APP.parents[2] / "query_results"
DEFAULT_PHI_RESULTS = Path.home() / "oregon_work" / "query_results"     # patient-level report files only (agent 3.7.0)
DEFAULT_KEY_FILE = Path.home() / ".oregon_sync" / "query_pack.key"
ACCOUNT, REGION = "366218099789", "us-east-1"
DEFAULTS = {"client": "migration/Oregon", "region": REGION, "bucket": "slh-rpa-intg",
            "command_queue_url": f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/slh-migration-oregano-sync-commands",
            "result_queue_url": f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/slh-migration-oregano-sync-results"}
AUDIT_DIR, REPORTS_DIR, PM_REPORTS_DIR, EXTRACT_DIR = "4_ehr_audit", "5_ehr_reports", "7_pm_reports", "1_pm_extract"
PATIENT_LEVEL_DIR = "8_ehr_patient_level"   # reports that may return patient identifiers (MRNs, document ids): agent 3.7.0
PM_PATIENT_LEVEL_DIR = "9_pm_patient_level"  # the same for PM (M<n>_*.sql; agent PmSource.report has patient_level since 3.7.0)
PATIENT_LEVEL_DIRS = (PATIENT_LEVEL_DIR, PM_PATIENT_LEVEL_DIR)
EXTRACTS = ("PM_E01", "PM_E02", "PM_E03",   # demographicsmatch, patientinsurance, future appointments (athena import files)
            "PM_E05")                       # all appointments (review list, 12/15) - nothing else
RUN_ID, EXTRACT_RUN_ID = "reports", "extracts"
HEALTH_RUN_ID = "checks"
POLL_S = 20


class ToolError(RuntimeError):
    """A refusal with a plain message for the operator (never SQL text, key or data)."""


@dataclass(frozen=True)
class Collected:
    id: str
    origin: str
    sql: str
    source: str = "ehr"                      # "pm": 7_pm_reports, run on the PM database (agent 2.4.0 and later)
    kind: str = "report"                     # "extract": 1_pm_extract athena file, run_extract only (agent 3.0.0)
    patient_level: bool = False              # 8_ehr_patient_level: identifiers allowed, uploaded with the patient data


# ---------- key ----------

# full passes over DOCUMENT / MEDICATE / PROBLEM / OBS / DOCDATA
DEFAULT_HEAVY = ("A2", "A3", "A5", "A7", "A8", "A10", "A11", "Q5", "Q12", "Q13", "Q14", "Q30")


def default_heavy_ids(present: Iterable[str]) -> set[str]:
    """The DEFAULT_HEAVY file codes that are in the pack (a code such as A8 covers A8A, A8B, ...): the heavy list of every
    build, from the command line or the console."""
    ids = set(present)
    return {d for d in DEFAULT_HEAVY if any(i == d or (i[:-1] == d and i[-1].isupper()) for i in ids)}


def make_key(path: Path) -> None:
    if path.exists():
        raise ToolError(f"{path} exists - a pack key is made once; delete it only to replace the key on the box too")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secrets.token_hex(qp.KEY_BYTES), encoding="ascii")


def read_key(path: Path) -> bytes:
    try:
        return qp.parse_key(path.read_text(encoding="ascii").strip())
    except OSError:
        raise ToolError(f"no pack key at {path} - run make-key first") from None
    except (qp.PackError, UnicodeDecodeError):
        raise ToolError(f"{path} does not hold a valid pack key") from None


# ---------- build ----------

def _statements(path: Path) -> list[str]:
    return clinical_extract.st.statements(path.read_text(encoding="utf-8"))


_DECLARE = re.compile(r"^\s*DECLARE\s+@(\w+)\s+([\w() ,]+?)\s*=\s*('(?:[^']|'')*'|-?\d+(?:\.\d+)?)\s*;[^\n]*$", re.IGNORECASE | re.MULTILINE)
_SESSION_SET = re.compile(r"^\s*SET\s+(NOCOUNT|TRANSACTION\s+ISOLATION\s+LEVEL)\b[^;]*;[^\n]*$", re.IGNORECASE | re.MULTILINE)
_VARIABLE = re.compile(r"@(\w+)")


def render_extract(text: str) -> str:
    """An athena import query written for SSMS (SET NOCOUNT / isolation, DECLARE @x type = literal; then one SELECT) as the
    single read-only SELECT the agent accepts: each @x outside string literals becomes CAST(literal AS type), the DECLARE and
    session SET lines go (the agent's PM session sets its own). An @x without a DECLARE is refused."""
    values = {m.group(1).lower(): f"CAST({m.group(3)} AS {m.group(2).strip()})" for m in _DECLARE.finditer(text)}
    body = _SESSION_SET.sub("", _DECLARE.sub("", text))
    out, i = [], 0
    for m in re.finditer(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", body, re.DOTALL):      # literals and comments kept as they are
        out.append(_swap(body[i:m.start()], values)); out.append(m.group(0)); i = m.end()
    out.append(_swap(body[i:], values))
    sql = "".join(out)
    qp.check_read_only(sql)
    return sql.strip() + "\n"


def _swap(code: str, values: dict[str, str]) -> str:
    def one(m: re.Match[str]) -> str:
        name = m.group(1).lower()
        if name not in values:
            raise ToolError(f"undeclared variable @{m.group(1)} in an extract query")
        return values[name]
    return _VARIABLE.sub(one, code)


def collect(root: Path) -> list[Collected]:
    found: list[Collected] = []
    sources = [(f, f.name.split("_")[1], "ehr") for f in sorted((root / AUDIT_DIR).glob("EHR_A*_*.sql"))]
    sources += [(f, f.stem.split("_")[0], "ehr") for f in sorted((root / REPORTS_DIR).glob("*.sql"))]
    sources += [(f, f.stem.split("_")[0], "pm") for f in sorted((root / PM_REPORTS_DIR).glob("P*_*.sql"))]
    sources += [(f, f.stem.split("_")[0], "ehr") for f in sorted((root / PATIENT_LEVEL_DIR).glob("L*_*.sql"))]
    sources += [(f, f.stem.split("_")[0], "pm") for f in sorted((root / PM_PATIENT_LEVEL_DIR).glob("M*_*.sql"))]
    for code in EXTRACTS:
        files = sorted((root / EXTRACT_DIR).glob(f"{code}_*.sql"))
        if len(files) == 1:
            sql = render_extract(files[0].read_text(encoding="utf-8"))
            found.append(Collected(code, f"{EXTRACT_DIR}/{files[0].name}#1", sql, "pm", "extract"))
    for path, base, source in sources:
        stmts = _statements(path)
        for n, sql in enumerate(stmts, start=1):
            qid = base if len(stmts) == 1 else base + "ABCDEFGHIJ"[n - 1]
            qp.check_read_only(sql)
            found.append(Collected(qid, f"{path.parent.name}/{path.name}#{n}", sql, source,
                                   patient_level=path.parent.name in PATIENT_LEVEL_DIRS))
    ids = [c.id for c in found]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes or not all(qp.is_report_id(i) for i in ids):
        raise ToolError(f"query ids must be unique and simple: {', '.join(dupes) or 'bad file name'}")
    return found


def _expand(found: list, codes: set[str] | frozenset, option: str) -> set[str]:
    """Query ids named by --daytime / --heavy: a file code such as A12 covers A12A, A12B, ...; an unknown code is refused."""
    covers = {d: [c.id for c in found if c.id == d or (c.id[:-1] == d and c.id[-1].isupper())] for d in codes}
    unknown = sorted(d for d, ids in covers.items() if not ids)
    if unknown:
        raise ToolError(f"unknown ids for {option}: {', '.join(unknown)}")
    return {i for ids in covers.values() for i in ids}


def build(root: Path, out_dir: Path, version: str, key: bytes, daytime: set[str] | frozenset = frozenset(),
          now: str | None = None, heavy: set[str] | frozenset = frozenset()) -> Path:
    if not qp.is_pack_version(version):
        raise ToolError("version must look like YYYYMMDD.N, e.g. 20261127.1")
    folder = out_dir / version
    if folder.exists():
        raise ToolError(f"pack {version} exists - pack versions are immutable, use the next number")
    found = collect(root)
    daytime, heavy = _expand(found, daytime, "--daytime"), _expand(found, heavy, "--heavy")
    part = out_dir / f"{version}.part"
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    try:
        entries = []
        for c in found:
            data = c.sql.encode("utf-8")
            (part / f"{c.id}.sql").write_bytes(data)
            entry = {"id": c.id, "source": c.source, "file": f"{c.id}.sql", "sha256": hashlib.sha256(data).hexdigest(),
                     "after_hours": c.id not in daytime, "origin": c.origin,
                     "max_rows": qp.MAX_ROWS_LIMIT if c.kind == "extract" else qp.DEFAULT_MAX_ROWS}
            if c.kind == "extract":
                entry["kind"] = "extract"       # only for extracts: an agent before 3.0.0 refuses a pack holding one
            if c.patient_level:
                # only when true (3.7.0); no 5,000 cap since 12/18 (the CRN file is ~98k rows)
                entry["patient_level"], entry["max_rows"] = True, qp.MAX_ROWS_LIMIT
            if c.id in heavy:
                entry["heavy"] = True           # only when true: an agent older than the time limits reads the rest
            entries.append(entry)
        manifest = qp.manifest_bytes({"format": qp.FORMAT, "pack": version, "queries": entries,
                                      "created_at": now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
        qp.parse_manifest(manifest)                                    # the agent's own rules
        (part / qp.SIGNATURE).write_text(qp.sign(key, manifest), encoding="ascii")
        (part / qp.MANIFEST).write_bytes(manifest)
        part.rename(folder)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    return folder


def _version_order(version: str) -> tuple[int, int]:
    day, n = version.split(".")
    return int(day), int(n)


def previous_pack(out_dir: Path, version: str) -> Path | None:
    older = [p for p in out_dir.glob("*") if qp.is_pack_version(p.name) and (p / qp.MANIFEST).is_file()
             and _version_order(p.name) < _version_order(version)]
    return max(older, key=lambda p: _version_order(p.name)) if older else None


def changes(old: Path, new: Path) -> list[str]:
    def index(folder: Path) -> dict[str, qp.Query]:
        return {q.id: q for q in qp.parse_manifest((folder / qp.MANIFEST).read_bytes()).queries}
    a, b = index(old), index(new)
    def line(kind: str, q: qp.Query) -> str:
        return f"{kind:<7} {q.id:<3} {q.origin}"
    return ([line("added", b[i]) for i in sorted(b.keys() - a.keys())]
            + [line("changed", b[i]) for i in sorted(a.keys() & b.keys()) if a[i].sha256 != b[i].sha256]
            + [line("removed", a[i]) for i in sorted(a.keys() - b.keys())])


# ---------- publish ----------

def _exists(s3: Any, bucket: str, key: str) -> bool:
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code")) in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def publish(s3: Any, bucket: str, client: str, pack_dir: Path) -> list[str]:
    """Uploads the SQL files, then the signature, then the manifest (whose presence makes the pack visible to the agent)."""
    version = pack_dir.name
    manifest = qp.parse_manifest((pack_dir / qp.MANIFEST).read_bytes())
    if manifest.pack != version or not keys.is_folder(client):
        raise ToolError("pack folder and manifest do not match")
    prefix = f"{client}/query-packs/{version}/"
    if _exists(s3, bucket, prefix + qp.MANIFEST):
        raise ToolError(f"pack {version} is already published - versions are immutable, build the next number")
    uploaded = []
    for name in [q.file for q in manifest.queries] + [qp.SIGNATURE, qp.MANIFEST]:
        data = (pack_dir / name).read_bytes()
        checksum = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
        s3.put_object(Bucket=bucket, Key=prefix + name, Body=data, ChecksumSHA256=checksum)
        uploaded.append(prefix + name)
    return uploaded


# ---------- run one report ----------

def _send_and_wait(sqs: Any, command_url: str, result_url: str, command: Command, wait_s: int,
                   clock: Callable[[], float]) -> Result:
    """Send one command and wait for its result on the results queue; other results are released untouched."""
    sqs.send_message(QueueUrl=command_url, MessageBody=encode(command))
    deadline = clock() + wait_s
    while clock() < deadline:
        messages = sqs.receive_message(QueueUrl=result_url, MaxNumberOfMessages=10, WaitTimeSeconds=POLL_S).get("Messages", [])
        for message in messages:
            try:
                result = decode_result(message["Body"])
            except ProtocolError:
                result = None
            if result is None or result.command_id != command.command_id:
                sqs.change_message_visibility(QueueUrl=result_url, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=0)
                continue
            sqs.delete_message(QueueUrl=result_url, ReceiptHandle=message["ReceiptHandle"])
            return result
    raise ToolError(f"no result for {command.command_id} within {wait_s}s - the agent may be stopped, outside its window, or "
                    "still running; the command stays queued")


def _issued() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _patient_data_folder(phi_dir: Path | None) -> Path:
    if phi_dir is None or phi_dir.resolve().is_relative_to(APP.parents[2]):
        raise ToolError("this report holds patient data: save it under oregon_work (--phi-results), never in the repo or "
                        "the project folder")
    return phi_dir


def run_report(sqs: Any, s3: Any, bucket: str, command_url: str, result_url: str, pack: str, report: str, out_dir: Path,
               wait_s: int = 3600, clock: Callable[[], float] = time.monotonic, stamp: str | None = None,
               phi_dir: Path | None = None) -> Path:
    """Send run_report and save the CSV in out_dir - or, for a patient-level report (its file comes back under
    sync/extracts/, agent 3.7.0), in phi_dir, which must be outside the project folder; nothing is saved otherwise."""
    if not qp.is_pack_version(pack) or not qp.is_report_id(report):
        raise ToolError("pack must look like YYYYMMDD.N and report like Q5 / A12C")
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    command = Command(f"rpt-{report}-{stamp}", RUN_ID, "run_report", {"pack": pack, "report": report}, _issued())
    result = _send_and_wait(sqs, command_url, result_url, command, wait_s, clock)
    if result.status == "failed" or not result.artifacts:
        raise ToolError(f"{report} failed on the agent: {result.error_code or 'no file'}")
    s3_key = result.artifacts[0].s3_key
    if "/sync/extracts/" in s3_key:
        out_dir = _patient_data_folder(phi_dir)
    data = gzip.decompress(s3.get_object(Bucket=bucket, Key=s3_key)["Body"].read())
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{report}_{stamp}.csv"
    path.write_bytes(data)
    return path


def run_extract(sqs: Any, s3: Any, bucket: str, command_url: str, result_url: str, pack: str, report: str, out_dir: Path,
                wait_s: int = 3600, clock: Callable[[], float] = time.monotonic, stamp: str | None = None) -> Path:
    """Send run_extract for one signed extract query and save its file (patient data) in out_dir, which must be outside
    the repo. Only the path and the row count are printed by the caller - never values."""
    if not qp.is_pack_version(pack) or not qp.is_report_id(report):
        raise ToolError("pack must look like YYYYMMDD.N and report like PM_E01")
    if out_dir.resolve().is_relative_to(APP.parents[2]):
        raise ToolError("extract files hold patient data: save them outside the repo (e.g. C:\\Users\\<you>\\oregon_work)")
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    command = Command(f"ext-{report}-{stamp}", EXTRACT_RUN_ID, "run_extract", {"pack": pack, "report": report}, _issued())
    result = _send_and_wait(sqs, command_url, result_url, command, wait_s, clock)
    if result.status == "failed" or not result.artifacts:
        raise ToolError(f"{report} failed on the agent: {result.error_code or 'no file'}")
    data = gzip.decompress(s3.get_object(Bucket=bucket, Key=result.artifacts[0].s3_key)["Body"].read())
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{report}_{stamp}.csv"
    path.write_bytes(data)
    return path


def health(sqs: Any, command_url: str, result_url: str, deep: bool = False, wait_s: int = 90,
           clock: Callable[[], float] = time.monotonic, stamp: str | None = None) -> Result:
    """Ping the agent (deep=True also checks its EHR and PM connections). No answer within wait_s -> ToolError."""
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    command = Command(f"health-{stamp}", HEALTH_RUN_ID, "ping", {"deep": True} if deep else {}, _issued())
    return _send_and_wait(sqs, command_url, result_url, command, wait_s, clock)


def health_lines(result: Result) -> list[str]:
    c, d = result.counts, result.data
    up = c.get("uptime_min", 0)
    version = d.get("agent_version") or c.get("agent_version", "?")    # 2.0.0+: semantic string in data; before: int count
    folder = f" (release folder: {d['release']})" if "release" in d else ""    # "root" or versions/<release>
    lines = [f"agent RUNNING (up {up // 60}h{up % 60:02d}m)",
             f"agent {version}{folder}",
             f"free disk: {c.get('free_gb', '?')} GB",
             f"inside the night window: {'yes' if c.get('in_window') else 'no'}",
             f"query pack key: {'set' if c.get('pack_key') else 'NOT set'}"]
    for name, key in (("EHR", "ehr"), ("PM", "pm")):
        if f"{key}_ok" in c:
            lines.append(f"{name}: ok" if c[f"{key}_ok"] else f"{name}: FAILED {d.get(f'{key}_error', '')}".rstrip())
    return lines


# ---------- command line ----------

def _session(profile: str | None, region: str) -> Any:
    import boto3
    from botocore.config import Config
    session = boto3.session.Session(profile_name=profile, region_name=region)
    config = Config(connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 3})
    return session.client("s3", config=config), session.client("sqs", config=config)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    mk = sub.add_parser("make-key")
    mk.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    b = sub.add_parser("build")
    b.add_argument("--version", required=True)
    b.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    b.add_argument("--out", type=Path, default=DEFAULT_OUT)
    b.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    b.add_argument("--daytime", default="", help="ids that may run in clinic hours, e.g. A0,A1,A4")
    b.add_argument("--heavy", default=None,
                   help="ids given the long time limits on the agent (30 min per call), '' for none; default: "
                        "DEFAULT_HEAVY (those in the pack)")
    for name in ("publish", "run", "health", "extract"):
        p = sub.add_parser(name)
        p.add_argument("--out", type=Path, default=DEFAULT_OUT)
        p.add_argument("--profile", default=None, help="AWS profile (default: the normal AWS credential chain)")
        for setting, value in DEFAULTS.items():
            p.add_argument(f"--{setting.replace('_', '-')}", default=value)
    sub.choices["publish"].add_argument("--version", required=True)
    run = sub.choices["run"]
    run.add_argument("--report", required=True)
    run.add_argument("--pack", default=None, help="default: the newest pack in --out")
    run.add_argument("--wait", type=int, default=3600, help="seconds to wait for the result")
    run.add_argument("--results", type=Path, default=DEFAULT_RESULTS / datetime.now().strftime("%Y%m%d"))
    run.add_argument("--phi-results", type=Path, default=DEFAULT_PHI_RESULTS / datetime.now().strftime("%Y%m%d"),
                     help="where a patient-level report (8_ehr / 9_pm_patient_level) is saved - outside the project folder")
    ex = sub.choices["extract"]
    ex.add_argument("--report", required=True, help="an extract id: " + ", ".join(EXTRACTS))
    ex.add_argument("--pack", default=None, help="default: the newest pack in --out")
    ex.add_argument("--wait", type=int, default=3600, help="seconds to wait for the result")
    ex.add_argument("--out-dir", type=Path, required=True, help="a folder OUTSIDE the repo (the file is patient data)")
    hc = sub.choices["health"]
    hc.add_argument("--deep", action="store_true", help="also check the agent's EHR and PM connections")
    hc.add_argument("--wait", type=int, default=90, help="seconds to wait for the answer")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "make-key":
            make_key(a.key_file)
            print(f"Pack key written to {a.key_file}. Put the same value on ONA0067 as QUERY_PACK_KEY in "
                  r"%LOCALAPPDATA%\oregon_sync\.env.config (type it in the RDP session; do not email it).")
        elif a.cmd == "build":
            daytime = {x.strip() for x in a.daytime.split(",") if x.strip()}
            if a.heavy is None:                                    # the agreed list, limited to the queries in this pack
                heavy = default_heavy_ids(c.id for c in collect(a.queries))
            else:
                heavy = {x.strip() for x in a.heavy.split(",") if x.strip()}
            folder = build(a.queries, a.out, a.version, read_key(a.key_file), daytime, heavy=heavy)
            count = len(qp.parse_manifest((folder / qp.MANIFEST).read_bytes()).queries)
            print(f"pack {a.version}: {count} queries -> {folder}")
            prev = previous_pack(a.out, a.version)
            lines = changes(prev, folder) if prev else []
            print(f"changes since {prev.name}:" if prev else "first pack", *lines, sep="\n  ")
        elif a.cmd == "publish":
            s3, _ = _session(a.profile, a.region)
            done = publish(s3, a.bucket, a.client, a.out / a.version)
            print(f"published {len(done)} files to s3://{a.bucket}/{a.client}/query-packs/{a.version}/")
        elif a.cmd == "health":
            _, sqs = _session(a.profile, a.region)
            print(f"pinging the agent{' (deep)' if a.deep else ''}; waiting up to {a.wait}s ...")
            try:
                result = health(sqs, a.command_queue_url, a.result_queue_url, a.deep, a.wait)
            except ToolError:
                print(f"agent NOT ANSWERING within {a.wait}s - stopped, signed out, or the machine restarted")
                return 1
            print(*health_lines(result), sep="\n")
            return 0 if result.status == "ok" else 1
        elif a.cmd == "extract":
            pack = a.pack or (previous_pack(a.out, "99999999.999") or Path("none")).name
            s3, sqs = _session(a.profile, a.region)
            print(f"sent extract {a.report} (pack {pack}); waiting up to {a.wait}s ...")
            path = run_extract(sqs, s3, a.bucket, a.command_queue_url, a.result_queue_url, pack, a.report, a.out_dir,
                               wait_s=a.wait)
            with path.open("rb") as fh:
                rows = max(sum(1 for _ in fh) - 1, 0)
            print(f"saved {path} ({rows} data lines)")
        else:
            pack = a.pack or (previous_pack(a.out, "99999999.999") or Path("none")).name
            s3, sqs = _session(a.profile, a.region)
            print(f"sent {a.report} (pack {pack}); waiting up to {a.wait}s ...")
            path = run_report(sqs, s3, a.bucket, a.command_queue_url, a.result_queue_url, pack, a.report, a.results,
                              wait_s=a.wait, phi_dir=a.phi_results)
            print(f"saved {path}")
    except (ToolError, qp.PackError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
