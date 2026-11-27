"""Command handlers of the sync agent: one per protocol kind (REGISTRY), each turning a Command into a small Result.
Data goes to S3 as files (gzip CSV / documents); the result carries only counts, reason codes, S3 keys and hashes.

    ctx = AgentContext(client, pm, ehr, attachments_root, manifest_file, uploader, work_dir, window, now)
    result = REGISTRY[command.kind](command, ctx)     # used by loop.run_forever(queue, journal, ctx, REGISTRY, stop)

Every handler (Template Method in _handler): params are validated first (wrong / missing / oversized -> failed BAD_PARAMS,
nothing read); work happens in a fresh folder <work_dir>/<command_id>, removed afterwards whatever happens; a typed source
error becomes failed QUERY_FAILED, or TransientFailure (the loop keeps the message) when its cause is transient. The
migration extracts (extract_pm / extract_ehr / extract_attachments) run only inside ctx.window (local time) unless
params["phase"] == "delta"; outside it they fail with OUTSIDE_WINDOW. Anything else propagates to the loop, which reports
the exception class name. Nothing here logs or returns row values, file paths or manifest name/DOB columns."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import logging
import shutil
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

from ehr_bridge import clinical_extract
from oregon_sync.agent.loop import Handler, TransientFailure, log_ids
from oregon_sync.agent.query_packs import PackUnavailable
from oregon_sync.agent.sources import attachments, ehr
from oregon_sync.agent.sources.pm import PmSourceError
from oregon_sync.agent.uploader import UploadError, is_transient, sha256_file
from oregon_sync.common import keys, query_pack
from oregon_sync.common.protocol import REASONS, Artifact, Command, Item, ProtocolError, Result, encode

log = logging.getLogger(__name__)

AGENT_VERSION = 1
MAX_BATCH_IDS = 500
MAX_INLINE_IDS = 5000
MAX_ITEMS = 1000
MAX_REF_CHARS = 64
RUN_BATCH = "run"  # batch component of run-level control files
SOURCE_ERRORS = (PmSourceError, ehr.EhrSourceError)
METADATA_EXTRA = ("s3_key", "sha256", "status", "reason")


@dataclass
class AgentContext:
    client: str
    pm: Any                    # PmSource
    ehr: Any                   # EhrSource
    attachments_root: Path | None
    manifest_file: Path | None
    uploader: Any              # Uploader
    work_dir: Path
    window: tuple[time, time]
    now: Callable[[], datetime]
    packs: Any = None          # PackStore, or None when no QUERY_PACK_KEY is configured (run_report refused)
    started: datetime | None = None   # when the agent started (ping reports uptime)


class Refused(Exception):
    """Ends a handler with a failed result carrying this protocol reason code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Outcome:
    counts: dict[str, int]
    artifacts: list[Artifact] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    data: dict = field(default_factory=dict)
    partial: bool = False


# ---------- pure helpers (unit tested) ----------

def in_window(now: time, window: tuple[time, time]) -> bool:
    """[start, end) in local time; a window whose end is before its start spans midnight (19:00-06:00)."""
    start, end = window
    return start <= now < end if start < end else now >= start or now < end



def _check_keys(params: dict, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> None:
    if not set(required) <= params.keys() <= set(required) | set(optional):
        raise Refused("BAD_PARAMS")


def _batch_id(params: dict) -> str:
    if not keys.is_id(params["batch_id"]):
        raise Refused("BAD_PARAMS")
    return params["batch_id"]


def _id_list(value: object, kind: type) -> list:
    """1..MAX_BATCH_IDS values of exactly `kind` (no bools for int)."""
    if not isinstance(value, list) or not 0 < len(value) <= MAX_BATCH_IDS:
        raise Refused("BAD_PARAMS")
    if not all(type(v) is kind and (kind is not str or v) for v in value):
        raise Refused("BAD_PARAMS")
    return value


def _flag(params: dict, name: str) -> bool:
    value = params.get(name, False)
    if not isinstance(value, bool):
        raise Refused("BAD_PARAMS")
    return value


def _require_window(params: dict, ctx: AgentContext) -> None:
    phase = params.get("phase")
    if phase is not None and not isinstance(phase, str):
        raise Refused("BAD_PARAMS")
    if phase != "delta" and not in_window(ctx.now().time(), ctx.window):
        raise Refused("OUTSIDE_WINDOW")


def _source_transient(exc: BaseException) -> bool:
    cause = exc.__cause__
    return cause is not None and (is_transient(cause) or isinstance(cause, clinical_extract.Transient))


def _ref(document_id: str, row: int) -> str:
    """Item ref sent to AWS: the manifest DOCUMENT_ID only when it is a plain id (keys.is_id, at most MAX_REF_CHARS), so a
    free-text cell (a name, a file name) never leaves the machine; otherwise the manifest row number."""
    return document_id if keys.is_id(document_id) and len(document_id) <= MAX_REF_CHARS else f"row-{row}"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- I/O helpers ----------

@contextmanager
def _work_dir(path: Path) -> Iterator[Path]:
    """A fresh empty folder (left-overs of an earlier attempt removed first), removed again however the handler ends."""
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            log.warning("work_dir_not_removed")


def _write_csv_gz(path: Path, header: Sequence[str], rows: Iterable[Sequence[Any]]) -> int:
    written = 0
    with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
            io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
        out = csv.writer(text, lineterminator="\n")
        out.writerow(header)
        for row in rows:
            out.writerow(row)
            written += 1
    return written


def _upload(ctx: AgentContext, path: Path, key: str, rows: int) -> Artifact:
    sha, size = sha256_file(path)
    ctx.uploader.put(path, key, sha)
    log.info("uploaded key=%s rows=%d bytes=%d", key, rows, size)        # the key is built from ids only (keys.py)
    return Artifact(key, sha, size, rows)


def _upload_tables(ctx: AgentContext, counts: dict[str, int], folder: Path, file_name: Callable[[str], str],
                   key: Callable[[str], str]) -> list[Artifact]:
    return [_upload(ctx, folder / file_name(table), key(table), rows) for table, rows in counts.items()]


# ---------- the handler template ----------

def _handler(body: Callable[[Command, AgentContext, Path], Outcome]) -> Handler:
    def run(command: Command, ctx: AgentContext) -> Result:
        try:
            if not keys.is_id(command.command_id) or not keys.is_id(command.run_id):
                raise Refused("BAD_PARAMS")
            with _work_dir(ctx.work_dir / command.command_id) as work:
                outcome = body(command, ctx, work)
        except Refused as exc:
            log.info("command %s kind=%s status=failed code=%s", log_ids(command.command_id, command.run_id), command.kind,
                     exc.code)
            return Result(command.command_id, command.run_id, command.kind, "failed", {}, error_code=exc.code,
                          finished_at=_now())
        except SOURCE_ERRORS as exc:
            if _source_transient(exc):
                raise TransientFailure(type(exc).__name__) from exc
            log.warning("command %s kind=%s status=failed code=QUERY_FAILED source_code=%s",
                        log_ids(command.command_id, command.run_id), command.kind, exc.code)
            return Result(command.command_id, command.run_id, command.kind, "failed", {}, error_code="QUERY_FAILED",
                          finished_at=_now())
        status = "partial" if outcome.partial else "ok"
        log.info("command %s kind=%s status=%s artifacts=%d", log_ids(command.command_id, command.run_id), command.kind,
                 status, len(outcome.artifacts))
        return _fit(Result(command.command_id, command.run_id, command.kind, status, outcome.counts,
                           tuple(outcome.artifacts), tuple(outcome.items), outcome.data, finished_at=_now()))
    return run


def _encodes(result: Result) -> bool:
    try:
        encode(result)
    except ProtocolError as exc:
        if exc.code != "TOO_LARGE":
            raise
        return False
    return True


def _fit(result: Result) -> Result:
    """The result unchanged when it fits the message size limit; else its first MAX_ITEMS items, halved until it encodes,
    with counts["items_truncated"] = the number dropped. Still too large without items -> ProtocolError (TOO_LARGE)."""
    if _encodes(result):
        return result
    keep = min(len(result.items), MAX_ITEMS)
    while True:
        counts = {**result.counts, "items_truncated": len(result.items) - keep}
        fitted = Result(result.command_id, result.run_id, result.kind, result.status, counts, result.artifacts,
                        result.items[:keep], result.data, result.error_code, result.finished_at)
        if keep == 0 or _encodes(fitted):
            encode(fitted)  # keep == 0 and still too large: raise TOO_LARGE
            return fitted
        keep //= 2


# ---------- handlers ----------

def _probe(check: Callable[[], Any]) -> str | None:
    """None when the check passes, else a code: our typed error's code or the exception class name (never its text)."""
    try:
        check()
    except Exception as exc:  # noqa: BLE001 - a health probe reports, it never fails the ping
        code = getattr(exc, "code", None)
        return code if isinstance(code, str) and keys.is_id(code) else type(exc).__name__
    return None


def _ping(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """Health check. Plain: version, free disk, uptime, inside the window, pack key set - no database touched.
    deep=true also checks the EHR (server time) and PM (read-only check): partial with error codes when one fails."""
    _check_keys(command.params, (), ("deep",))
    deep = _flag(command.params, "deep")
    now = ctx.now()
    counts = {"agent_version": AGENT_VERSION, "free_gb": shutil.disk_usage(work).free // 1024**3,
              "uptime_min": int((now - ctx.started).total_seconds() // 60) if ctx.started else 0,
              "in_window": int(in_window(now.time(), ctx.window)), "pack_key": int(ctx.packs is not None)}
    if not deep:
        return Outcome(counts)
    errors = {"ehr_error": _probe(ctx.ehr.server_time), "pm_error": _probe(ctx.pm.assert_read_only)}
    counts.update(ehr_ok=int(errors["ehr_error"] is None), pm_ok=int(errors["pm_error"] is None))
    data = {k: v for k, v in errors.items() if v is not None}
    return Outcome(counts, data=data, partial=bool(data))


def _list_patients(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    _check_keys(command.params, ())
    refs = ctx.pm.list_patients()
    path = work / "patients.csv.gz"
    rows = _write_csv_gz(path, ("patient_profile_id", "patient_id", "included"),
                         ((r.patient_profile_id, r.patient_id or "", int(r.included)) for r in refs))
    key = keys.part_key(ctx.client, command.run_id, RUN_BATCH, "control", "patients.csv.gz")
    return Outcome({"patients": rows, "included": sum(r.included for r in refs)}, [_upload(ctx, path, key, rows)])


def _snapshot_pm(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    _check_keys(command.params, ())
    counts = ctx.pm.snapshot(work)
    artifacts = _upload_tables(ctx, counts, work, lambda t: f"{t}.snapshot.csv.gz",
                               lambda t: keys.snapshot_key(ctx.client, command.run_id, t))
    return Outcome(dict(counts), artifacts)


def _snapshot_ehr_mark(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    _check_keys(command.params, ())
    return Outcome({}, data={"ehr_watermark": ctx.ehr.server_time()})


def _changed_ehr(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    _check_keys(command.params, ("since",))
    if not ehr.is_timestamp(command.params["since"]):
        raise Refused("BAD_PARAMS")
    watermark = ctx.ehr.server_time()  # read BEFORE the change query, so a change made meanwhile is caught next time
    ids = ctx.ehr.changed_patients(command.params["since"])
    counts = {"pm_patient_ids": len(ids)}
    if len(ids) <= MAX_INLINE_IDS:
        return Outcome(counts, data={"pm_patient_ids": ids, "ehr_watermark": watermark})
    path = work / "changed_ehr_ids.csv.gz"
    rows = _write_csv_gz(path, ("pm_patient_id",), ((i,) for i in ids))
    key = keys.part_key(ctx.client, command.run_id, RUN_BATCH, "control", "changed_ehr_ids.csv.gz")
    return Outcome(counts, [_upload(ctx, path, key, rows)],
                   data={"ehr_watermark": watermark, "pm_patient_ids_artifact": True})


def _extract_pm(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    params = command.params
    _check_keys(params, ("batch_id", "patient_profile_ids"), ("include_reference", "phase"))
    batch_id, ids = _batch_id(params), _id_list(params["patient_profile_ids"], int)
    include_reference = _flag(params, "include_reference")
    _require_window(params, ctx)

    def key(name: str) -> str:
        return keys.part_key(ctx.client, command.run_id, batch_id, "pm", name)

    counts = ctx.pm.extract(ids, work / "pm")
    artifacts = _upload_tables(ctx, counts, work / "pm", lambda t: f"{t}.csv.gz", lambda t: key(f"{t}.csv.gz"))
    if include_reference:
        ref = ctx.pm.extract_reference(work / "ref")
        artifacts += _upload_tables(ctx, ref, work / "ref", lambda t: f"{t}.csv.gz", lambda t: key(f"ref_{t}.csv.gz"))
        counts = {**counts, **{f"ref_{t}": n for t, n in ref.items()}}
    return Outcome(dict(counts), artifacts)


def _extract_ehr(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    params = command.params
    _check_keys(params, ("batch_id", "pm_patient_ids"), ("segments", "phase"))
    batch_id, ids = _batch_id(params), _id_list(params["pm_patient_ids"], str)
    segments = _id_list(params.get("segments", list(ehr.RUNNER_SEGMENTS)), str)  # strings first: set() needs hashables
    if not set(segments) <= set(ehr.RUNNER_SEGMENTS):
        raise Refused("BAD_PARAMS")  # S10 is not extracted by the agent
    try:
        ehr.validated_ids(ids)
    except ehr.EhrSourceError:
        raise Refused("BAD_PARAMS") from None
    _require_window(params, ctx)
    out = work / "ehr"  # must not exist yet: EhrSource.extract wants a fresh folder
    counts = ctx.ehr.extract(ids, out, segments)
    artifacts = _upload_tables(ctx, counts, out, lambda q: f"{q}.csv.gz",
                               lambda q: keys.part_key(ctx.client, command.run_id, batch_id, "ehr", f"{q}.csv.gz"))
    return Outcome(dict(counts), artifacts)


@dataclass(frozen=True)
class _DocResult:
    status: str  # uploaded | rejected | failed
    reason: str = ""
    s3_key: str = ""
    sha256: str = ""


def _upload_document(ctx: AgentContext, doc: attachments.DocRow) -> _DocResult:
    """One document: an unreadable file or a permanent upload error fails this row only; a transient upload error is raised
    (the whole command is retried; documents are content-addressed, so re-uploading is idempotent)."""
    try:
        sha, _ = sha256_file(doc.path)
    except OSError:  # PermissionError: locked by another program
        return _DocResult("failed", "FILE_LOCKED")
    try:
        key = keys.document_key(ctx.client, sha, doc.path.suffix)
    except ValueError:
        return _DocResult("rejected", "NAME_PATH_MISMATCH")
    try:
        ctx.uploader.put(doc.path, key, sha)
    except UploadError as exc:
        if exc.transient:
            raise
        return _DocResult("failed", "UPLOAD_FAILED")
    except OSError:
        return _DocResult("failed", "FILE_LOCKED")
    return _DocResult("uploaded", s3_key=key, sha256=sha)


def _manifest_cells(path: Path, sha256: str) -> list[dict[str, str]]:
    """The manifest's rows with all 15 columns, parsed by the same reader read_manifest uses so row numbers line up; the file
    must still be the one read_manifest hashed."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise Refused("MANIFEST_CHANGED")
    return attachments._read_cells(raw)  # same parser as read_manifest, keeps row numbers aligned


def _read_manifest(ctx: AgentContext, expected_sha256: str) -> tuple[attachments.Manifest, list[dict[str, str]]]:
    if ctx.manifest_file is None or ctx.attachments_root is None:
        raise Refused("BAD_PARAMS")
    try:
        manifest = attachments.read_manifest(ctx.manifest_file, ctx.attachments_root)
    except attachments.ManifestError as exc:
        raise Refused(exc.code if exc.code in REASONS else "BAD_PARAMS") from None
    if manifest.sha256 != expected_sha256:
        raise Refused("MANIFEST_CHANGED")
    return manifest, _manifest_cells(ctx.manifest_file, manifest.sha256)


def _extract_attachments(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    params = command.params
    _check_keys(params, ("batch_id", "pm_patient_ids", "manifest_sha256"), ("phase",))
    batch_id, wanted = _batch_id(params), set(_id_list(params["pm_patient_ids"], str))
    if not isinstance(params["manifest_sha256"], str):
        raise Refused("BAD_PARAMS")
    _require_window(params, ctx)
    manifest, cells = _read_manifest(ctx, params["manifest_sha256"])

    docs = attachments.rows_for(manifest, wanted)
    outcomes = {doc.row: _upload_document(ctx, doc) for doc in docs}
    rejected = {r.row: _DocResult("rejected", r.reason) for r in manifest.rejects}
    batch_rows = ((cell, outcomes.get(n) or rejected[n]) for n, cell in enumerate(cells, start=1)
                  if cell["PM_PATIENT_ID"] in wanted and (n in outcomes or n in rejected))
    path = work / "attachments.csv.gz"
    rows = _write_csv_gz(path, attachments.COLUMNS + METADATA_EXTRA,
                         ([cell[c] for c in attachments.COLUMNS] + [r.s3_key, r.sha256, r.status, r.reason]
                          for cell, r in batch_rows))

    key = keys.part_key(ctx.client, command.run_id, batch_id, "attachments", "attachments.csv.gz")
    artifact = _upload(ctx, path, key, rows)  # uploaded documents are listed there, not in the (240 KB) result

    # a manifest Reject has no patient id, so every reject is reported on every attachments command
    items = [Item(_ref(r.document_id, r.row), "rejected", r.reason) for r in manifest.rejects]
    items += [Item(_ref(doc.document_id, doc.row), r.status, r.reason)
              for doc in docs if (r := outcomes[doc.row]).status != "uploaded"]
    counts = {status: sum(1 for i in items if i.status == status) for status in ("rejected", "failed")}
    counts = {"uploaded": sum(1 for r in outcomes.values() if r.status == "uploaded"), **counts}
    return Outcome(counts, [artifact], items, partial=bool(items))


REPORT_GUARDS = ("REPORT_TOO_MANY_ROWS", "REPORT_IDENTIFIES_PATIENTS")


def _run_report(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """One query of a signed query pack (query_packs.PackStore): verified, run read-only on the EHR, CSV uploaded under
    sync/reports/. Shareable aggregates only: an output column that identifies a patient or more than max_rows rows stops
    the report and nothing is uploaded. after_hours queries run only inside ctx.window."""
    params = command.params
    _check_keys(params, ("pack", "report"))
    pack, report = params["pack"], params["report"]
    if not query_pack.is_pack_version(pack) or not query_pack.is_report_id(report):
        raise Refused("BAD_PARAMS")
    if ctx.packs is None:
        raise Refused("PACK_NOT_CONFIGURED")
    try:
        sql, query = ctx.packs.query(pack, report)
    except query_pack.PackError as exc:
        raise Refused(exc.code) from None
    except PackUnavailable as exc:
        raise TransientFailure(type(exc).__name__) from exc
    if query.after_hours and not in_window(ctx.now().time(), ctx.window):
        raise Refused("OUTSIDE_WINDOW")
    path = work / "report.csv.gz"
    try:
        rows = ctx.ehr.report(sql, path, query.max_rows)
    except ehr.EhrSourceError as exc:
        if exc.code in REPORT_GUARDS:
            raise Refused(exc.code) from None
        raise
    artifact = _upload(ctx, path, keys.report_key(ctx.client, pack, report, command.command_id), rows)
    return Outcome({"rows": rows}, [artifact], data={"pack": pack, "report": report, "query_sha256": query.sha256})


REGISTRY: dict[str, Handler] = {
    "ping": _handler(_ping),
    "list_patients": _handler(_list_patients),
    "snapshot_pm": _handler(_snapshot_pm),
    "snapshot_ehr_mark": _handler(_snapshot_ehr_mark),
    "changed_ehr": _handler(_changed_ehr),
    "extract_pm": _handler(_extract_pm),
    "extract_ehr": _handler(_extract_ehr),
    "extract_attachments": _handler(_extract_attachments),
    "run_report": _handler(_run_report),
}
