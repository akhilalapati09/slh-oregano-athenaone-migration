"""Logic behind the query console window (query_console.py): list and check the SQL files, see what changed since the last
pack, pick the next pack version, save / create query files, list results, keep a local command history, and a small AWS
facade over query_pack_tool. No Tk here, so all of it is unit-tested.

Nothing in this module reads or shows report data: results are listed by file name, size and row count only."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from oregon_sync.common import agent_release as ar
from oregon_sync.common import query_pack as qp
from oregon_sync.tools import agent_release_tool as release_tool
from oregon_sync.tools import query_pack_tool as tool

CONSOLE_DIR = Path.home() / ".oregon_sync"
SETTINGS_FILE = CONSOLE_DIR / "query_console.json"
HISTORY_FILE = CONSOLE_DIR / "query_console_history.jsonl"
DEFAULT_PROFILE = "slh-oregano-agent"
BUCKETS = ("slh-rpa-intg", "slh-rpa")
DEFAULT_SETTINGS = {"profile": DEFAULT_PROFILE, "bucket": tool.DEFAULTS["bucket"], "wait_min": 60}
FOLDERS = (tool.AUDIT_DIR, tool.REPORTS_DIR)
_AUDIT_NAME = re.compile(r"EHR_(A\d+)_[A-Za-z0-9_]+\.sql")
_REPORT_NAME = re.compile(r"([A-Z]+\d+)_[A-Za-z0-9_]+\.sql")
_REPORT_ID = re.compile(r"[A-Z]+\d+")
LETTERS = "ABCDEFGHIJ"
REPORT_TEMPLATE = """-- {id}: {title}
-- One SELECT (or WITH ... SELECT) only. Counts and codes, never patient identifiers: the agent refuses output columns such as
-- PID, SDID, MRN, names, birth date, phone or address. Runs at night unless it is ticked as daytime in the pack.
SELECT COUNT(*) AS n
FROM ML.PERSON
"""


class ConsoleError(RuntimeError):
    """A refusal with a plain message for the operator."""


@dataclass(frozen=True)
class QueryCheck:
    id: str
    ok: bool
    message: str


@dataclass(frozen=True)
class QueryFile:
    folder: str
    path: Path
    ids: tuple[str, ...]
    error: str


@dataclass(frozen=True)
class PackInfo:
    version: str
    created_at: str
    queries: tuple[qp.Query, ...]

    @property
    def count(self) -> int:
        return len(self.queries)

    @property
    def daytime(self) -> tuple[str, ...]:
        return tuple(q.id for q in self.queries if not q.after_hours)


@dataclass(frozen=True)
class ResultFile:
    path: Path
    day: str
    size: int
    modified: datetime


# ---------- query files ----------

def base_id(name: str) -> str | None:
    """The id a file name gives its queries (EHR_A12_x.sql -> A12, Q5_x.sql -> Q5), or None for a name the pack skips."""
    m = _AUDIT_NAME.fullmatch(name) or _REPORT_NAME.fullmatch(name)
    return m.group(1) if m else None


def _ids(base: str, count: int) -> list[str]:
    return [base] if count == 1 else [base + LETTERS[n] for n in range(count)]


def check_text(name: str, text: str) -> list[QueryCheck]:
    """The checks the build applies, per statement: a known file name, one to ten statements, each read-only."""
    base = base_id(name)
    if base is None:
        return [QueryCheck("?", False, "file name must look like EHR_A13_topic.sql or Q6_topic.sql")]
    stmts = tool.clinical_extract.st.statements(text)
    if not stmts:
        return [QueryCheck(base, False, "EMPTY - no SQL statement in the file")]
    if len(stmts) > len(LETTERS):
        return [QueryCheck(base, False, f"TOO_MANY - at most {len(LETTERS)} statements per file")]
    checks = []
    for qid, sql in zip(_ids(base, len(stmts)), stmts, strict=True):
        try:
            qp.check_read_only(sql)
            checks.append(QueryCheck(qid, True, "ok - one read-only SELECT"))
        except qp.PackError as exc:
            checks.append(QueryCheck(qid, False, f"{exc.code} - only one SELECT / WITH; no writes, PL/SQL, @links or :binds"))
    return checks


def query_files(root: Path) -> list[QueryFile]:
    found = []
    for folder in FOLDERS:
        for path in sorted((root / folder).glob("*.sql"), key=lambda p: _natural(p.name)):
            try:
                checks = check_text(path.name, path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                found.append(QueryFile(folder, path, (), f"cannot read: {type(exc).__name__}"))
                continue
            bad = [c.message for c in checks if not c.ok]
            found.append(QueryFile(folder, path, tuple(c.id for c in checks if c.id != "?"), bad[0] if bad else ""))
    return found


def _natural(name: str) -> list[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def _current_digests(root: Path) -> dict[str, str]:
    """id -> sha256 of the statement exactly as build() writes it; unreadable / failing files are left out."""
    out = {}
    for f in query_files(root):
        if f.error:
            continue
        for qid, sql in zip(f.ids, tool.clinical_extract.st.statements(f.path.read_text(encoding="utf-8")), strict=True):
            out[qid] = hashlib.sha256(sql.encode("utf-8")).hexdigest()
    return out


def pending_changes(root: Path, out_dir: Path) -> dict[str, str]:
    """id -> added / changed / removed, comparing the SQL folders with the newest pack built on this machine."""
    packs = local_packs(out_dir)
    built = {q.id: q.sha256 for q in packs[0].queries} if packs else {}
    now = _current_digests(root)
    diff = {i: "added" for i in now.keys() - built.keys()}
    diff.update({i: "changed" for i in now.keys() & built.keys() if now[i] != built[i]})
    diff.update({i: "removed" for i in built.keys() - now.keys()})
    return diff


def save_query(root: Path, path: Path, text: str) -> None:
    """Write a .sql file, only inside the two query folders; written to a temp file first so a crash never half-saves."""
    target = path.resolve()
    allowed = {(root / f).resolve() for f in FOLDERS}
    if target.suffix != ".sql" or target.parent not in allowed:
        raise ConsoleError(f"refused: queries are saved only in {' or '.join(FOLDERS)}")
    tmp = target.with_suffix(".sql.tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, target)


def next_report_id(root: Path, letter: str = "Q") -> str:
    used = [int(m.group(1)) for f in (root / tool.REPORTS_DIR).glob(f"{letter}*_*.sql")
            if (m := re.fullmatch(rf"{letter}(\d+)", f.name.split("_")[0]))]
    return f"{letter}{max(used, default=0) + 1}"


def new_report(root: Path, report_id: str, title: str) -> Path:
    if not _REPORT_ID.fullmatch(report_id):
        raise ConsoleError("report id must be capital letters then a number, e.g. Q6")
    if list((root / tool.REPORTS_DIR).glob(f"{report_id}_*.sql")):
        raise ConsoleError(f"{report_id} already exists - pick the next free id")
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_") or "report"
    path = root / tool.REPORTS_DIR / f"{report_id}_{slug}.sql"
    save_query(root, path, REPORT_TEMPLATE.format(id=report_id, title=title.strip() or slug))
    return path


# ---------- packs ----------

def next_version(existing: Iterable[str], today: date) -> str:
    day = today.strftime("%Y%m%d")
    taken = [int(v.split(".")[1]) for v in existing if qp.is_pack_version(v) and v.startswith(day + ".")]
    return f"{day}.{max(taken, default=0) + 1}"


def local_packs(out_dir: Path) -> list[PackInfo]:
    packs = []
    for folder in out_dir.glob("*") if out_dir.is_dir() else []:
        if not qp.is_pack_version(folder.name) or not (folder / qp.MANIFEST).is_file():
            continue
        try:
            manifest = qp.parse_manifest((folder / qp.MANIFEST).read_bytes())
        except qp.PackError:
            continue
        packs.append(PackInfo(manifest.pack, manifest.created_at, manifest.queries))
    return sorted(packs, key=lambda p: tool._version_order(p.version), reverse=True)


def published_versions(s3: Any, bucket: str, client: str) -> set[str] | None:
    """Pack versions whose manifest is in S3 (a pack is live only once its manifest is there); None when S3 says no."""
    prefix = f"{client}/query-packs/"
    try:
        tops, token = [], None
        while True:
            kw = {"ContinuationToken": token} if token else {}
            page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, Delimiter="/", **kw)
            tops += [p["Prefix"][len(prefix):].rstrip("/") for p in page.get("CommonPrefixes", [])]
            if not page.get("IsTruncated"):
                break
            token = page["NextContinuationToken"]
        return {v for v in tops if qp.is_pack_version(v) and tool._exists(s3, bucket, f"{prefix}{v}/{qp.MANIFEST}")}
    except (ClientError, BotoCoreError):
        return None


# ---------- results ----------

def result_files(results_root: Path) -> list[ResultFile]:
    files = []
    for path in results_root.glob("*/*.csv") if results_root.is_dir() else []:
        st = path.stat()
        files.append(ResultFile(path, path.parent.name, st.st_size, datetime.fromtimestamp(st.st_mtime)))
    return sorted(files, key=lambda f: f.modified, reverse=True)


def data_rows(path: Path) -> int:
    """Lines after the header (a count only; the content is never read into the window)."""
    with path.open("rb") as fh:
        return max(sum(1 for _ in fh) - 1, 0)


# ---------- history and settings ----------

class History:
    """Local, append-only log of what the console sent: kind, target (pack / report id), status, file name. No data."""

    def __init__(self, path: Path = HISTORY_FILE):
        self.path = path

    def add(self, *, kind: str, target: str, status: str, detail: str = "") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        row = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "target": target, "status": status,
               "detail": detail}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def read(self, limit: int = 500) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        rows = []
        for line in reversed(lines[-limit:]):
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return rows


def load_settings(path: Path = SETTINGS_FILE) -> dict:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    return {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}


def save_settings(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({k: settings[k] for k in DEFAULT_SETTINGS if k in settings}, indent=2), encoding="utf-8")


def latest_release(s3: Any, bucket: str, client: str) -> str | None:
    """The highest agent release whose release.json is in S3 (agent_release_tool publish uploads it last, so its presence
    means the release is complete); None when there is none or S3 says no."""
    prefix = f"{client}/{ar.PARENT}/{ar.FOLDER}/"
    try:
        tops, token = [], None
        while True:
            kw = {"ContinuationToken": token} if token else {}
            page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, Delimiter="/", **kw)
            tops += [p["Prefix"][len(prefix):].rstrip("/") for p in page.get("CommonPrefixes", [])]
            if not page.get("IsTruncated"):
                break
            token = page["NextContinuationToken"]
        live = [v for v in tops if ar.is_release_version(v) and tool._exists(s3, bucket, f"{prefix}{v}/{ar.RELEASE}")]
    except (ClientError, BotoCoreError):
        return None
    return max(live, key=ar.version_key, default=None)


def newest_built_release(folder: Path) -> str | None:
    """The highest agent release built on this PC (agent_release_tool build: <folder>/<version>/release.json)."""
    if not folder.is_dir():
        return None
    built = [d.name for d in folder.iterdir() if ar.is_release_version(d.name) and (d / ar.RELEASE).is_file()]
    return max(built, key=ar.version_key, default=None)


# ---------- AWS facade ----------

class ConsoleAws:
    """Facade over query_pack_tool for the window: one S3 + SQS client pair, the bucket chosen in the console."""

    def __init__(self, s3: Any, sqs: Any, bucket: str, client: str = tool.DEFAULTS["client"],
                 clock: Callable[[], float] | None = None, phi_results: Path = tool.DEFAULT_PHI_RESULTS):
        self.s3, self.sqs, self.bucket, self.client = s3, sqs, bucket, client
        self.clock = clock
        self.phi_results = phi_results   # patient-level reports (L*) are saved only here, under oregon_work/<date>
        self.command_url, self.result_url = tool.DEFAULTS["command_queue_url"], tool.DEFAULTS["result_queue_url"]

    @classmethod
    def from_profile(cls, profile: str, bucket: str) -> ConsoleAws:
        s3, sqs = tool._session(profile or None, tool.REGION)
        return cls(s3, sqs, bucket)

    def _clock(self) -> dict:
        return {"clock": self.clock} if self.clock else {}

    def published(self) -> set[str] | None:
        return published_versions(self.s3, self.bucket, self.client)

    def publish(self, pack_dir: Path) -> list[str]:
        return tool.publish(self.s3, self.bucket, self.client, pack_dir)

    def run_report(self, pack: str, report: str, out_dir: Path, wait_s: int) -> Path:
        """Normal reports go to out_dir; a patient-level one (agent returns it under sync/extracts/) only to
        phi_results/<today> - the tool refuses any folder inside the project."""
        return tool.run_report(self.sqs, self.s3, self.bucket, self.command_url, self.result_url, pack, report, out_dir,
                               wait_s=wait_s, phi_dir=self.phi_results / datetime.now().strftime("%Y%m%d"), **self._clock())

    def health(self, deep: bool, wait_s: int = 90) -> list[str]:
        result = tool.health(self.sqs, self.command_url, self.result_url, deep, wait_s, **self._clock())
        return tool.health_lines(result)

    def agent_versions(self, wait_s: int = 90) -> tuple[str, str | None]:
        """(the version the agent runs - from a ping, the latest published release or None)."""
        result = tool.health(self.sqs, self.command_url, self.result_url, False, wait_s, **self._clock())
        running = str(result.data.get("agent_version") or result.counts.get("agent_version", "?"))
        return running, latest_release(self.s3, self.bucket, self.client)

    def publish_release(self, release_dir: Path) -> list[str]:
        """Publish an agent release built on this PC (agent_release_tool publish: zip, signature, then release.json)."""
        uploaded = release_tool.publish(self.s3, self.bucket, self.client, release_dir)
        return [f"published {release_dir.name} ({len(uploaded)} files)"]

    def update_agent(self, version: str, wait_s: int = release_tool.UPDATE_WAIT_S) -> list[str]:
        """Restart the agent on a published release (agent_release_tool update: the agent installs it, answers, stops and its
        launcher starts the new version), then ping until it reports that version."""
        result = release_tool.update(self.sqs, self.command_url, self.result_url, version, wait_s, **self._clock())
        lines = release_tool.update_lines(result)
        if result.status != "ok":
            return lines
        back = release_tool.wait_for_release(self.sqs, self.command_url, self.result_url, version, **self._clock())
        return lines + [f"agent restarted: running {back.data.get('agent_version', version)}"]
