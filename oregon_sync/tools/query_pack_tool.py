"""Our side of the signed query packs: make the key, build + sign a pack from the repo's SQL folders, publish it to S3, and
run one report through the agent (send a run_report command, wait for the result, save the CSV).

    py -m oregon_sync.tools.query_pack_tool make-key                       # once; then type the key into the box secrets
    py -m oregon_sync.tools.query_pack_tool build --version 20261127.1 --daytime A0,A1,A4
    py -m oregon_sync.tools.query_pack_tool publish --version 20261127.1 [--profile admin]
    py -m oregon_sync.tools.query_pack_tool run --report Q5 [--pack 20261127.1] [--profile admin]
    py -m oregon_sync.tools.query_pack_tool health [--deep] [--profile admin]   # is the agent running? (ping)

Pack contents: every statement of sql/oregon_migration_queries/4_ehr_audit/EHR_Axx_*.sql (id Axx, or AxxA, AxxB... when a
file holds several) and 5_ehr_reports/<ID>_*.sql (id = the prefix). Each must pass query_pack.check_read_only. Queries run
only inside the agent's window unless named in --daytime (a file code such as A0 covers A0A, A0B, ...). A pack version is immutable: build and publish refuse an existing
one. The key (32 random bytes, hex) lives in a file in your profile and in the box's secrets file; it is never printed,
logged or passed on the command line."""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import secrets
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from ehr_bridge import clinical_extract
from oregon_sync.common import keys
from oregon_sync.common import query_pack as qp
from oregon_sync.common.protocol import Command, ProtocolError, Result, decode_result, encode

APP = Path(__file__).resolve().parents[2]
DEFAULT_QUERIES = APP / "sql" / "oregon_migration_queries"
DEFAULT_OUT = APP / "dist" / "query_packs"
DEFAULT_RESULTS = APP.parents[2] / "query_results"
DEFAULT_KEY_FILE = Path.home() / ".oregon_sync" / "query_pack.key"
ACCOUNT, REGION = "366218099789", "us-east-1"
DEFAULTS = {"client": "migration/Oregon", "region": REGION, "bucket": "slh-rpa-intg",
            "command_queue_url": f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/slh-migration-oregano-sync-commands",
            "result_queue_url": f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/slh-migration-oregano-sync-results"}
AUDIT_DIR, REPORTS_DIR = "4_ehr_audit", "5_ehr_reports"
RUN_ID = "reports"
HEALTH_RUN_ID = "checks"
POLL_S = 20


class ToolError(RuntimeError):
    """A refusal with a plain message for the operator (never SQL text, key or data)."""


@dataclass(frozen=True)
class Collected:
    id: str
    origin: str
    sql: str


# ---------- key ----------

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


def collect(root: Path) -> list[Collected]:
    found: list[Collected] = []
    sources = [(f, f.name.split("_")[1]) for f in sorted((root / AUDIT_DIR).glob("EHR_A*_*.sql"))]
    sources += [(f, f.stem.split("_")[0]) for f in sorted((root / REPORTS_DIR).glob("*.sql"))]
    for path, base in sources:
        stmts = _statements(path)
        for n, sql in enumerate(stmts, start=1):
            qid = base if len(stmts) == 1 else base + "ABCDEFGHIJ"[n - 1]
            qp.check_read_only(sql)
            found.append(Collected(qid, f"{path.parent.name}/{path.name}#{n}", sql))
    ids = [c.id for c in found]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes or not all(qp.is_report_id(i) for i in ids):
        raise ToolError(f"query ids must be unique and simple: {', '.join(dupes) or 'bad file name'}")
    return found


def build(root: Path, out_dir: Path, version: str, key: bytes, daytime: set[str] | frozenset = frozenset(),
          now: str | None = None) -> Path:
    if not qp.is_pack_version(version):
        raise ToolError("version must look like YYYYMMDD.N, e.g. 20261127.1")
    folder = out_dir / version
    if folder.exists():
        raise ToolError(f"pack {version} exists - pack versions are immutable, use the next number")
    found = collect(root)
    covers = {d: [c.id for c in found if c.id == d or (c.id[:-1] == d and c.id[-1].isupper())] for d in daytime}
    unknown = sorted(d for d, ids in covers.items() if not ids)
    if unknown:
        raise ToolError(f"unknown ids for --daytime: {', '.join(unknown)}")
    daytime = {i for ids in covers.values() for i in ids}
    part = out_dir / f"{version}.part"
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    try:
        entries = []
        for c in found:
            data = c.sql.encode("utf-8")
            (part / f"{c.id}.sql").write_bytes(data)
            entries.append({"id": c.id, "source": "ehr", "file": f"{c.id}.sql", "sha256": hashlib.sha256(data).hexdigest(),
                            "after_hours": c.id not in daytime, "max_rows": qp.DEFAULT_MAX_ROWS, "origin": c.origin})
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


def run_report(sqs: Any, s3: Any, bucket: str, command_url: str, result_url: str, pack: str, report: str, out_dir: Path,
               wait_s: int = 3600, clock: Callable[[], float] = time.monotonic, stamp: str | None = None) -> Path:
    if not qp.is_pack_version(pack) or not qp.is_report_id(report):
        raise ToolError("pack must look like YYYYMMDD.N and report like Q5 / A12C")
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    command = Command(f"rpt-{report}-{stamp}", RUN_ID, "run_report", {"pack": pack, "report": report}, _issued())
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
    lines = [f"agent RUNNING (version {c.get('agent_version', '?')}, up {up // 60}h{up % 60:02d}m)",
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
    for name in ("publish", "run", "health"):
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
            folder = build(a.queries, a.out, a.version, read_key(a.key_file), daytime)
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
        else:
            pack = a.pack or (previous_pack(a.out, "99999999.999") or Path("none")).name
            s3, sqs = _session(a.profile, a.region)
            print(f"sent {a.report} (pack {pack}); waiting up to {a.wait}s ...")
            path = run_report(sqs, s3, a.bucket, a.command_queue_url, a.result_queue_url, pack, a.report, a.results,
                              wait_s=a.wait)
            print(f"saved {path}")
    except (ToolError, qp.PackError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
