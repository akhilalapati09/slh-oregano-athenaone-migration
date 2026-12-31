"""Command handlers of the sync agent: one per protocol kind (REGISTRY), each turning a Command into a small Result.
Data goes to S3 as files (gzip CSV / documents); the result carries only counts, reason codes, S3 keys and hashes.

    ctx = AgentContext(client, pm, ehr, attachments_root, manifest_file, uploader, work_dir, window, now)
    result = REGISTRY[command.kind](command, ctx)     # used by loop.run_forever(queue, journal, ctx, REGISTRY, stop)

Every handler (Template Method in _handler): params are validated first (wrong / missing / oversized -> failed BAD_PARAMS,
nothing read); work happens in a fresh folder <work_dir>/<command_id>, removed afterwards whatever happens; a typed source
error becomes failed QUERY_FAILED, or TransientFailure (the loop keeps the message) when its cause is transient. The
migration extracts (extract_pm / extract_ehr / extract_attachments / extract_documents) run only inside ctx.window (local
time) unless params["phase"] == "delta"; outside it they fail with OUTSIDE_WINDOW. Anything else propagates to the loop,
which reports the exception class name. Nothing here logs or returns row values, file paths or manifest name/DOB columns."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import logging
import ntpath
import shutil
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

from ehr_bridge import clinical_extract
from oregon_sync.agent import encounter_job, note_pdf
from oregon_sync.agent.cda_text import CdaUnreadable, cda_rtf
from oregon_sync.agent.encounter_job import JobError
from oregon_sync.agent.loop import Handler, TransientFailure, log_ids
from oregon_sync.agent.note_page import Location, page_of
from oregon_sync.agent.query_packs import PackUnavailable
from oregon_sync.agent.sources import attachments, document_files, ehr
from oregon_sync.agent.sources import pm as pm_source
from oregon_sync.agent.sources.pm import PmSourceError
from oregon_sync.agent.updater import ReleaseUnavailable
from oregon_sync.agent.uploader import UploadError, is_transient, sha256_file
from oregon_sync.agent.version import AGENT_VERSION
from oregon_sync.common import agent_release, keys, query_pack
from oregon_sync.common.protocol import (
    REASONS,
    Artifact,
    Command,
    Item,
    ProtocolError,
    Result,
    encode,
)

log = logging.getLogger(__name__)

MAX_BATCH_IDS = 500
MAX_INLINE_IDS = 5000
MAX_ITEMS = 1000
MAX_REF_CHARS = 64
RUN_BATCH = "run"  # batch component of run-level control files
SOURCE_ERRORS = (PmSourceError, ehr.EhrSourceError)


@dataclass(frozen=True)
class Limits:
    """EHR time limits for one command: call timeout per database round trip, attempts for transient faults, total budget."""
    call_timeout_ms: int
    max_attempts: int
    total_s: int


EXTRACT_LIMITS = Limits(300_000, 2, 1800)       # a 500-patient batch takes ~20 s
REPORT_LIMITS = Limits(300_000, 2, 600)         # light reports and the change / watermark queries
HEAVY_LIMITS = Limits(1_800_000, 1, 2700)       # reports marked heavy in the pack (full passes over DOCUMENT, ...)
PING_LIMITS = Limits(60_000, 1, 120)
DOCUMENT_LIMITS = Limits(300_000, 2, 1800)      # the S11 query of a batch; each file copy has its own limit (document_files)
# update_agent has no Limits entry: it never touches a database. Its download, pip and self-check carry their own time limits
# (updater.DOWNLOAD_S / PIP_S / SELFCHECK_S).


def _limits(ctx: AgentContext, limits: Limits):
    return ctx.ehr.limits(limits.call_timeout_ms, limits.max_attempts, limits.total_s)


def _failure(exc: BaseException) -> tuple[str, dict]:
    """Error code and data for a failed source call: COMMAND_TIMEOUT when a time limit stopped it, else QUERY_FAILED;
    the failed query keys when the extract runner named them (ids only) and their database error codes (ORA_00904 - code
    only, never the message)."""
    cause = exc.__cause__
    timed_out = isinstance(cause, clinical_extract.CommandTimeout) or getattr(cause, "timed_out", False) is True
    data = {}
    if isinstance(cause, clinical_extract.QueriesFailed):
        data = {"failed_queries": list(cause.keys)}
        if cause.codes:
            data["error_codes"] = [cause.codes.get(k, "") for k in cause.keys]
    return ("COMMAND_TIMEOUT" if timed_out else "QUERY_FAILED"), data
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
    updater: Any = None        # updater.Updater, or None when no QUERY_PACK_KEY is configured (update_agent refused)
    release: str | None = None        # folder the agent runs from: "root" (bundle installed by hand) or the release
    restart_requested: bool = False   # set by update_agent: the loop stops after answering, the launcher starts the new one
    document_roots: tuple[str, ...] = ()   # file share roots extract_documents may read (empty = command refused)
    root_probe: Any = field(default_factory=lambda: document_files.RootProbe())   # share reachability, remembered 15 min
    job: Any = None            # encounter_job.EncounterJob, the saved encounter run (encounter_run refused without it)
    free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free     # work drive free space (DISK_LOW)
    config_bucket: str = ""            # the configured bucket (parts, packs, updates)
    uploader_for: Any = None           # bucket name -> Uploader, for the documents_bucket option (3.8.0)
    document_uploader: Any = None      # where document FILES go in this command; None = uploader


# documents_bucket (3.8.0, user 12/28): the bucket for the document FILES of a command - INTG for tests, PROD for athena
# loads (athena Identity Name = bucket name). Parts / packs / updates stay in the configured bucket.
DOCUMENT_BUCKETS = keys.DOCUMENT_BUCKETS
DOCUMENT_KINDS = {"extract_documents", "extract_pm_files", "extract_ehr_images", "extract_note_text"}


def _with_documents_bucket(command: Command, ctx: AgentContext) -> tuple[Command, AgentContext]:
    """Takes documents_bucket out of the params (the handlers check their own keys) and points the document uploads at it."""
    if "documents_bucket" not in command.params:
        return command, ctx
    if command.kind not in DOCUMENT_KINDS:
        raise Refused("BAD_PARAMS")
    params = dict(command.params)
    name = params.pop("documents_bucket")
    command = replace(command, params=params)
    if name == ctx.config_bucket:
        return command, ctx
    if name not in DOCUMENT_BUCKETS or ctx.uploader_for is None:
        raise Refused("BUCKET_NOT_ALLOWED")
    return command, replace(ctx, document_uploader=ctx.uploader_for(name))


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
            run_command, run_ctx = _with_documents_bucket(command, ctx)       # before any source is read
            with _work_dir(ctx.work_dir / command.command_id) as work:
                outcome = body(run_command, run_ctx, work)
        except Refused as exc:
            log.info("command %s kind=%s status=failed code=%s", log_ids(command.command_id, command.run_id), command.kind,
                     exc.code)
            return Result(command.command_id, command.run_id, command.kind, "failed", {}, error_code=exc.code,
                          finished_at=_now())
        except SOURCE_ERRORS as exc:
            if _source_transient(exc):
                raise TransientFailure(type(exc).__name__) from exc
            code, data = _failure(exc)
            log.warning("command %s kind=%s status=failed code=%s source_code=%s",
                        log_ids(command.command_id, command.run_id), command.kind, code, exc.code)
            return Result(command.command_id, command.run_id, command.kind, "failed", {}, data=data, error_code=code,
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
    """Health check. Plain: free disk, uptime, inside the window, pack key set (counts) and data.agent_version (the
    semantic version string; counts hold integers only) + data.release (the folder: "root" or the release) - no database.
    deep=true also checks the EHR (server time) and PM (read-only check): partial with error codes when one fails."""
    _check_keys(command.params, (), ("deep",))
    deep = _flag(command.params, "deep")
    now = ctx.now()
    counts = {"free_gb": shutil.disk_usage(work).free // 1024**3,
              "uptime_min": int((now - ctx.started).total_seconds() // 60) if ctx.started else 0,
              "in_window": int(in_window(now.time(), ctx.window)), "pack_key": int(ctx.packs is not None)}
    version = {"agent_version": AGENT_VERSION, **({"release": ctx.release} if ctx.release else {})}
    if not deep:
        return Outcome(counts, data=version)
    with _limits(ctx, PING_LIMITS):
        ehr_error = _probe(ctx.ehr.server_time)
    errors = {"ehr_error": ehr_error, "pm_error": _probe(ctx.pm.assert_read_only)}
    counts.update(ehr_ok=int(errors["ehr_error"] is None), pm_ok=int(errors["pm_error"] is None))
    data = {k: v for k, v in errors.items() if v is not None}
    return Outcome(counts, data={**version, **data}, partial=bool(data))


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
    with _limits(ctx, REPORT_LIMITS):
        return Outcome({}, data={"ehr_watermark": ctx.ehr.server_time()})


def _changed_ehr(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    _check_keys(command.params, ("since",))
    if not ehr.is_timestamp(command.params["since"]):
        raise Refused("BAD_PARAMS")
    with _limits(ctx, REPORT_LIMITS):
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
    with _limits(ctx, EXTRACT_LIMITS):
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


def _upload_document(ctx: AgentContext, path: Path, key_for: Callable[[str], str], ref: str = "") -> _DocResult:
    """One document file to key_for(sha256): an unreadable file or a permanent upload error fails this row only; a transient
    upload error is raised (the whole command is retried; the same inputs give the same key, so re-uploading is
    idempotent). ref (ids only) is what a refused upload logs instead of the key."""
    try:
        sha, _ = sha256_file(path)
    except OSError:  # PermissionError: locked by another program
        return _DocResult("failed", "FILE_LOCKED")
    try:
        key = key_for(sha)
    except ValueError:
        return _DocResult("rejected", "NAME_PATH_MISMATCH")
    try:
        (ctx.document_uploader or ctx.uploader).put(path, key, sha, ref=ref)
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
    outcomes = {doc.row: _upload_document(ctx, doc.path, lambda sha, p=doc.path: keys.document_key(ctx.client, sha, p.suffix))
                for doc in docs}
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


# ---------- extract_documents (EHR_S11 attached files) ----------

DOCUMENT_QUERY = "EHR_S11_attached_files"
DOCUMENT_COLUMNS = ("src_document_id", "src_extref_id", "src_file_ref", "include_flag")   # the S11 columns read here
METADATA_DOC_EXTRA = ("s3_key", "sha256", "size", "pages", "status", "reason")
RETRY_LATER = ("FILE_LOCKED", "FILE_READ_TIMEOUT")    # failed (worth a re-run), not rejected (athena would refuse it)
MIN_FREE_BYTES = 2 * 1024**3                          # below this on the work drive no file is copied (DISK_LOW, retry)


@dataclass(frozen=True)
class _FileResult:
    status: str  # uploaded | excluded | rejected | failed
    reason: str = ""
    s3_key: str = ""
    sha256: str = ""
    size: str = ""
    pages: str = ""


def _doc_ref(row: dict[str, str], n: int) -> str:
    """Item ref sent to AWS: '<SDID>:<EXTREFID>' when both are plain ids, else the S11 row number."""
    doc, ext = row.get("src_document_id", ""), row.get("src_extref_id", "")
    ref = f"{doc}:{ext}"
    return ref if keys.is_id(doc) and keys.is_id(ext) and len(ref) <= MAX_REF_CHARS else f"row-{n}"


def _text(value: int | None) -> str:
    return "" if value is None else str(value)


def _document_file(ctx: AgentContext, row: dict[str, str], files: Path, n: int, key: str) -> _FileResult:
    """One S11 row: checked (document_files.check_file: share, format, size, pages), copied locally, uploaded to key
    (keys.patient_document_key; "" = no usable key -> DOCUMENT_KEY_INVALID), local copy removed. A file rejected only for
    athena's limits (document_files.ATHENA_LIMITS) is uploaded too and stays rejected with its key. Rows the S11 scope
    rules leave out (include_flag not Y: not owned / signed by a Neurology user, ...) are never opened or uploaded (user
    2026-12-03: owner / signer rule kept - they may belong to another practice on the shared EHR)."""
    if row["include_flag"] != "Y":
        return _FileResult("excluded")
    path, _ = document_files.locate(row["src_file_ref"], ctx.document_roots)
    root = document_files.root_of(path, ctx.document_roots) if path else None
    if root is not None and not ctx.root_probe.reachable(root):
        return _FileResult("failed", "ROOT_UNAVAILABLE")                 # this share is down: its files only; retry later
    if path is not None and ctx.free_bytes(files) < MIN_FREE_BYTES:
        return _FileResult("failed", "DISK_LOW")                         # the work drive is nearly full: retry later
    check = document_files.check_file(row["src_file_ref"], ctx.document_roots, files / f"f{n:07d}")
    status = "failed" if check.reason in RETRY_LATER else "rejected" if check.reason else "uploaded"
    if check.path is None:
        return _FileResult(status, check.reason or "", size=_text(check.size), pages=_text(check.pages))
    try:
        if not key:
            return _FileResult("rejected", "DOCUMENT_KEY_INVALID")
        up = _upload_document(ctx, check.path, lambda _sha: key, ref=_doc_ref(row, n))
    finally:
        check.path.unlink(missing_ok=True)
    if up.status != "uploaded":
        return _FileResult(up.status, up.reason)
    return _FileResult(status, check.reason or "", up.s3_key, up.sha256, _text(check.size), _text(check.pages))


def _document_key(client: str, row: dict[str, str], path: str, used: dict[str, str]) -> str:
    """keys.patient_document_key for the row's file ("" when an id is unusable in a key). A second, different file with
    the same name in the same document gets the attachment id added; `used` maps each key given out to its file path."""
    try:
        args = (client, row["Client Record Number 1"].strip(), row["src_document_id"].strip(), ntpath.basename(path))
        key = keys.patient_document_key(*args)
        if used.setdefault(key, path.casefold()) != path.casefold():
            key = keys.patient_document_key(*args, attachment_id=row["src_extref_id"].strip())
            used.setdefault(key, path.casefold())
    except ValueError:
        return ""
    return key


@contextmanager
def _s11_reader(path: Path) -> Iterator[csv.DictReader]:
    """The S11 extract, streamed row by row (never all in memory); a missing file or column -> QUERY_FAILED."""
    if not path.is_file():
        raise Refused("QUERY_FAILED")
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not set(DOCUMENT_COLUMNS) <= set(reader.fieldnames or ()):
            raise Refused("QUERY_FAILED")
        yield reader


def _extract_documents(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """Attached files (EHR_S11) of a batch of patients: every accepted file - and every file rejected only for athena's
    limits - uploaded as it is (no conversion) to keys.patient_document_key (<patient id>/<document id>_<original name>); one metadata part per batch (all S11 columns + METADATA_DOC_EXTRA - PHI, S3 only); the result
    itemises rejected / failed rows by '<SDID>:<EXTREFID>' and a reason code. The client user list must be loaded (S11 then
    excludes documents no practice user owns or signed) and document roots configured. A root that is not reachable fails
    only its own files (ROOT_UNAVAILABLE); roots are probed only when a file uses them (document_files.RootProbe)."""
    params = command.params
    _check_keys(params, ("batch_id", "pm_patient_ids"), ("phase",))
    batch_id, ids = _batch_id(params), _id_list(params["pm_patient_ids"], str)
    try:
        ehr.validated_ids(ids)
    except ehr.EhrSourceError:
        raise Refused("BAD_PARAMS") from None
    if not ctx.document_roots:
        raise Refused("BAD_PARAMS")
    if not ctx.ehr.user_pvids:
        raise Refused("USER_LIST_MISSING")
    _require_window(params, ctx)
    out = work / "s11"
    with _limits(ctx, DOCUMENT_LIMITS):
        ctx.ehr.extract(ids, out, list(ehr.DOCUMENT_SEGMENTS))
    files = work / "files"
    files.mkdir()
    counts = {"rows": 0, "uploaded": 0, "excluded": 0, "rejected": 0, "failed": 0}
    items: list[Item] = []
    seen: dict[tuple[str, str], _FileResult] = {}   # (file path, key) -> result: one file, one key = one upload; a file
    used: dict[str, str] = {}                       # rejected without upload is ("path", "") for every document using it

    def rows(reader: csv.DictReader) -> Iterator[list[str]]:
        for n, row in enumerate(reader, start=1):
            path, _ = document_files.locate(row["src_file_ref"], ctx.document_roots)
            wanted = bool(path) and row["include_flag"] == "Y"
            key = _document_key(ctx.client, row, path, used) if wanted else ""
            cache = path.casefold() if wanted else ""
            result = (seen.get((cache, key)) or seen.get((cache, ""))) if wanted else None
            if result is None:
                result = _document_file(ctx, row, files, n, key)
                if wanted and result.status in ("uploaded", "rejected") and result.reason != "DOCUMENT_KEY_INVALID":
                    seen[(cache, key if result.s3_key else "")] = result
            counts["rows"] += 1
            counts[result.status] += 1
            if result.status in ("rejected", "failed"):
                items.append(Item(_doc_ref(row, n), result.status, result.reason))
            yield [row[c] for c in reader.fieldnames] + [result.s3_key, result.sha256, result.size, result.pages,
                                                        result.status, result.reason]

    part = work / "documents.csv.gz"
    with _s11_reader(out / f"{DOCUMENT_QUERY}.csv.gz") as reader:
        written = _write_csv_gz(part, list(reader.fieldnames) + list(METADATA_DOC_EXTRA), rows(reader))
    key = keys.part_key(ctx.client, command.run_id, batch_id, "attachments", "documents.csv.gz")
    artifact = _upload(ctx, part, key, written)
    return Outcome(counts, [artifact], items, partial=bool(items))


# ---------- extract_pm_files (files held in the PM database, client mapping sheet #8) ----------

PM_FILE_CATEGORY = "Medical Record Document - Historical Medical Record"   # decision #21 proposal (Excel, 12/04)
PM_FILE_PART_COLUMNS = (
    "Record Number Category 1", "Client Record Number 1", "Last Name", "First Name", "Middle Name", "DOB", "Legal Sex",
    "Department", "Document Date/Time", "Document Category", "Document Label", "Internal Notes/Description", "Notes",
    "src_ehr_mrn", "src_document_id", "src_extref_id", "src_file_extension", "src_doc_type", "src_pm_type",
    "practice_owned", "include_flag", "exclude_reason", "src_owner_pvid", "src_signer_pvid", "src_confidentiality")


def pm_file_name(f: pm_source.PmFile) -> str:
    """The file name a PM file is stored and checked under: PM keeps the type in Type (tif / jpg / pdf) and the Name
    without an extension (PM report P2A, 12/04), so '.<type>' is added unless the name already ends with it; no Type ->
    the name as it is; no name -> PM<attachment id>."""
    name = f.name or f"PM{f.attachment_id}"
    ext = f.type.strip().lower().lstrip(".")
    return name if not ext or name.lower().endswith(f".{ext}") else f"{name}.{ext}"


def _pm_file_cells(f: pm_source.PmFile) -> list[str]:
    """The part row of one PM file: same layout as the S11 part, so documents_tool verify / build / rejects read it as is."""
    name = pm_file_name(f)
    return ["Legacy Patient ID", f.patient_id, f.last, f.first, f.middle, f.dob, f.sex, "", f.created, PM_FILE_CATEGORY,
            "", f"PM file - {name}", "", "", f"PM{f.attachment_id}", str(f.attachment_id),
            ntpath.splitext(name)[1].lower(), "PM file", f.type, "", "Y" if f.included else "N",
            "" if f.included else "obsolete PM chart", "", "", "0"]


def _pm_file(ctx: AgentContext, f: pm_source.PmFile, data: bytes | None, files: Path) -> _FileResult:
    """One PM file AS IT IS (gzip storage undone first: _pm_original): empty -> FILE_EMPTY; over the ship limit -> OVER_SIZE_LIMIT (never read); fewer bytes than
    the database size -> SIZE_MISMATCH (failed, never uploaded); otherwise checked against athena's limits (format, size,
    pages) and uploaded to keys.patient_document_key(<PM PatientId>, PM<attachment id>, pm_file_name) - a file rejected only
    for athena's limits is uploaded too and stays rejected with its key, as the EHR attached files."""
    if not f.included:
        return _FileResult("excluded")
    if f.bytes == 0:
        return _FileResult("rejected", "FILE_EMPTY")
    if f.bytes > document_files.SHIP_MAX_BYTES or data is None:
        return _FileResult("rejected", "OVER_SIZE_LIMIT", size=str(f.bytes))
    if len(data) != f.bytes:
        return _FileResult("failed", "SIZE_MISMATCH", size=str(len(data)))
    try:
        data = _pm_original(data, document_files.SHIP_MAX_BYTES)
    except ValueError:
        return _FileResult("failed", "FILE_UNZIP_FAILED", size=str(f.bytes))
    if data is None:
        return _FileResult("rejected", "OVER_SIZE_LIMIT", size=str(f.bytes))
    name = pm_file_name(f)
    try:
        key = keys.patient_document_key(ctx.client, f.patient_id, f"PM{f.attachment_id}", name)
    except ValueError:
        return _FileResult("rejected", "DOCUMENT_KEY_INVALID")
    suffix = ntpath.splitext(name)[1].lower()
    local = files / f"pm{f.attachment_id}{suffix}"
    local.write_bytes(data)
    try:
        reason, pages = "", None
        if suffix not in document_files.ACCEPTED:
            reason = "UNSUPPORTED_FORMAT"
        elif len(data) > document_files.ATHENA_MAX_BYTES:
            reason = "OVER_SIZE_LIMIT"
        else:
            try:
                pages = document_files.count_pages(local, suffix)
                reason = "OVER_PAGE_LIMIT" if pages > document_files.MAX_PAGES else ""
            except document_files.PageCountError:
                reason = "PAGE_COUNT_UNREADABLE"
        up = _upload_document(ctx, local, lambda _sha: key, ref=f"PM{f.attachment_id}")
    finally:
        local.unlink(missing_ok=True)
    if up.status != "uploaded":
        return _FileResult(up.status, up.reason)
    return _FileResult("rejected" if reason else "uploaded", reason, up.s3_key, up.sha256, str(len(data)), _text(pages))


GZIP_MAGIC = b"\x1f\x8b"


def _pm_original(data: bytes, limit: int) -> bytes | None:
    """PM keeps most files gzip-compressed in PatientProfileAttachment.Data (pilot 12/29: every TIF and JPG): the original
    file bytes; data that is not gzip is returned as it is. None = it unzips past limit (never fully unzipped); a damaged
    or multi-part stream -> ValueError."""
    if not data.startswith(GZIP_MAGIC):
        return data
    unzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = unzip.decompress(data, limit + 1)
    except zlib.error as exc:
        raise ValueError("gzip") from exc
    if len(out) > limit:
        return None
    if not unzip.eof or unzip.unused_data:
        raise ValueError("gzip")
    return out


def _extract_pm_files(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """The files held in the PM database (PatientProfileAttachment) of a batch of PM patients (PatientIds), moved AS THEY
    ARE (client 12/04, no conversion): one PM session lists them and reads one file at a time (pm.iter_files); one
    metadata part per batch (PHI, S3 only) in the S11 part layout; the result itemises problem files by 'PM<attachment id>'
    and a reason code - the list we check with the client."""
    params = command.params
    _check_keys(params, ("batch_id", "pm_patient_ids"), ("phase",))
    batch_id, ids = _batch_id(params), _id_list(params["pm_patient_ids"], str)
    if not all(keys.is_id(i) for i in ids):
        raise Refused("BAD_PARAMS")
    _require_window(params, ctx)
    files = work / "files"
    files.mkdir()
    counts = {"rows": 0, "uploaded": 0, "excluded": 0, "rejected": 0, "failed": 0}
    items: list[Item] = []

    def rows() -> Iterator[list[str]]:
        for f, data in ctx.pm.iter_files(ids, document_files.SHIP_MAX_BYTES):
            if ctx.free_bytes(files) < MIN_FREE_BYTES:
                result = _FileResult("failed", "DISK_LOW")
            else:
                result = _pm_file(ctx, f, data, files)
            counts["rows"] += 1
            counts[result.status] += 1
            if result.status in ("rejected", "failed"):
                items.append(Item(f"PM{f.attachment_id}", result.status, result.reason))
            yield _pm_file_cells(f) + [result.s3_key, result.sha256, result.size, result.pages, result.status,
                                       result.reason]

    part = work / "documents.csv.gz"
    written = _write_csv_gz(part, list(PM_FILE_PART_COLUMNS) + list(METADATA_DOC_EXTRA), rows())
    artifact = _upload(ctx, part, keys.part_key(ctx.client, command.run_id, batch_id, "pm_files", "documents.csv.gz"),
                       written)
    return Outcome(counts, [artifact], items, partial=bool(items))


# ---------- extract_ehr_images (images stored inside athenaFlow, ML.DOCIMAGES - ONA IT #7, user 12/08) ----------

IMAGE_QUERY = "EHR_S12_embedded_images"
IMAGE_COLUMNS = ("Client Record Number 1", "Internal Notes/Description", "src_document_id", "src_extref_id",
                 "src_file_extension", "include_flag", "src_image_id", "src_image_bytes")


def _image_row(ctx: AgentContext, row: dict[str, str], files: Path) -> tuple[_FileResult, str]:
    """One S12 row -> (result, file extension). Out of scope (include_flag not Y) -> excluded, never read. The database
    size is checked first (0 -> FILE_EMPTY, over the ship limit -> OVER_SIZE_LIMIT, both unread); the bytes read must match
    it (SIZE_MISMATCH, failed, never uploaded). Stored AS THEY ARE under <patient>/<SDID>_image_<PIC_ID>.<ext>, the type
    from the first bytes (document_files.image_extension); an unknown type is shipped as .bin and stays rejected
    UNSUPPORTED_FORMAT, like any file athena would refuse."""
    if row["include_flag"] != "Y":
        return _FileResult("excluded"), ""
    pic, doc = row["src_image_id"].strip(), row["src_document_id"].strip()
    size = int(row["src_image_bytes"]) if row["src_image_bytes"].strip().isdigit() else 0
    if size == 0:
        return _FileResult("rejected", "FILE_EMPTY"), ""
    if size > document_files.SHIP_MAX_BYTES:
        return _FileResult("rejected", "OVER_SIZE_LIMIT", size=str(size)), ""
    if ctx.free_bytes(files) < MIN_FREE_BYTES:
        return _FileResult("failed", "DISK_LOW"), ""
    try:
        data = ctx.ehr.image(pic, doc, document_files.SHIP_MAX_BYTES)
    except ValueError:                      # the stored value is larger than IMAGE_SZ said and than the ship limit
        return _FileResult("failed", "SIZE_MISMATCH"), ""
    if not data:
        return _FileResult("rejected", "FILE_EMPTY"), ""
    if len(data) != size:
        return _FileResult("failed", "SIZE_MISMATCH", size=str(len(data))), ""
    ext = document_files.image_extension(data) or "bin"
    try:
        key = keys.patient_document_key(ctx.client, row["Client Record Number 1"].strip(), doc, f"image_{pic}.{ext}")
    except ValueError:
        return _FileResult("rejected", "DOCUMENT_KEY_INVALID"), ext
    local = files / f"img{pic}.{ext}"
    local.write_bytes(data)
    try:
        reason, pages = "", None
        if f".{ext}" not in document_files.ACCEPTED:
            reason = "UNSUPPORTED_FORMAT"
        elif size > document_files.ATHENA_MAX_BYTES:
            reason = "OVER_SIZE_LIMIT"
        else:
            try:
                pages = document_files.count_pages(local, f".{ext}")
                reason = "OVER_PAGE_LIMIT" if pages > document_files.MAX_PAGES else ""
            except document_files.PageCountError:
                reason = "PAGE_COUNT_UNREADABLE"
        up = _upload_document(ctx, local, lambda _sha: key, ref=f"{doc}:{pic}")
    finally:
        local.unlink(missing_ok=True)
    if up.status != "uploaded":
        return _FileResult(up.status, up.reason), ext
    return _FileResult("rejected" if reason else "uploaded", reason, up.s3_key, up.sha256, str(size), _text(pages)), ext


def _extract_ehr_images(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """The images stored inside athenaFlow (EHR_S12) of a batch of patients, by the S11 scope rules of the note they sit
    in: each included image read one at a time and uploaded as it is; one metadata part per batch in the S11 layout
    (Internal Notes 'Image in <note>', src_file_extension from the bytes) so documents_tool verify / build / rejects read it;
    the result itemises problem images by '<SDID>:<PIC_ID>' and a reason code."""
    params = command.params
    _check_keys(params, ("batch_id", "pm_patient_ids"), ("phase",))
    batch_id, ids = _batch_id(params), _id_list(params["pm_patient_ids"], str)
    try:
        ehr.validated_ids(ids)
    except ehr.EhrSourceError:
        raise Refused("BAD_PARAMS") from None
    if not ctx.ehr.user_pvids:
        raise Refused("USER_LIST_MISSING")
    _require_window(params, ctx)
    out = work / "s12"
    with _limits(ctx, DOCUMENT_LIMITS):
        ctx.ehr.extract(ids, out, list(ehr.IMAGE_SEGMENTS))
    files = work / "files"
    files.mkdir()
    counts = {"rows": 0, "uploaded": 0, "excluded": 0, "rejected": 0, "failed": 0}
    items: list[Item] = []

    def rows(reader: csv.DictReader) -> Iterator[list[str]]:
        for row in reader:
            with _limits(ctx, DOCUMENT_LIMITS):
                result, ext = _image_row(ctx, row, files)
            counts["rows"] += 1
            counts[result.status] += 1
            ref = f"{row['src_document_id']}:{row['src_image_id']}"
            if result.status in ("rejected", "failed"):
                items.append(Item(ref if len(ref) <= MAX_REF_CHARS else "image", result.status, result.reason))
            cells = dict(row, src_file_extension=ext)
            if row["include_flag"] == "Y":
                cells["Internal Notes/Description"] = f"Image in {row['Internal Notes/Description']}"[:4000]
            yield [cells[c] for c in reader.fieldnames] + [result.s3_key, result.sha256, result.size, result.pages,
                                                          result.status, result.reason]

    path = out / f"{IMAGE_QUERY}.csv.gz"
    if not path.is_file():
        raise Refused("QUERY_FAILED")
    part = work / "documents.csv.gz"
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not set(IMAGE_COLUMNS) <= set(reader.fieldnames or ()):
            raise Refused("QUERY_FAILED")
        written = _write_csv_gz(part, list(reader.fieldnames) + list(METADATA_DOC_EXTRA), rows(reader))
    artifact = _upload(ctx, part, keys.part_key(ctx.client, command.run_id, batch_id, "ehr_images", "documents.csv.gz"),
                       written)
    return Outcome(counts, [artifact], items, partial=bool(items))


# ---------- extract_note_text (note text of chosen documents - confidential samples, user 12/08) ----------

NOTE_QUERY = "EHR_S09_documents_index"
MAX_NOTE_DOCUMENTS = 200
NOTE_PART_EXTRA = ("src_part_document_id", "src_note_format", "src_note_chunks")
NOTE_PRINT_EXTRA = ("print_home_phone", "print_provider", "print_signatures",  # what the athenaFlow print adds (3.1.0)
                    "print_header", "print_filed")                             # exact print (3.3.0)
NOTE_PDF_EXTRA = ("pdf_status", "pdf_reason", "pdf_missing", "pdf_s3_key", "pdf_sha256")     # encounter PDF (3.4.0)
IN_SCOPE_OWNERS = ("OWNER", "SIGNER", "BOTH")
# documents also move when another practice's note carries a signed ONA addendum (#37, client 12/28: "Bring both");
# the visit run (encounter_batch) keeps IN_SCOPE_OWNERS
DOCUMENT_OWNERS = (*IN_SCOPE_OWNERS, "ADDENDUM")
MAX_NOTE_DATA2_BYTES = 50 * 1024 * 1024       # athena's per-file limit; a DOCDATA2 note larger than this is not read (3.8.3)


def _is_xml(data2: bytes) -> bool:
    return data2.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<")


def _data2_texts(data2: bytes) -> list[str] | str:
    """The text the encounter PDF of a DOCDATA2 note prints (3.12.0, athena takes no XML - 12/30): a CDA document read by
    cda_rtf (tables, headings), plain text as it is; or the reason code when the XML is not a readable CDA."""
    if not _is_xml(data2):
        return [data2.decode("utf-8", errors="replace")]
    try:
        return [cda_rtf(data2)]
    except CdaUnreadable as exc:
        return str(exc)


def _note_parts(chunks: list[tuple[str, str, str]]) -> list[tuple[str, str, int]]:
    """(part document id, text, chunk count) per part, in the query's order: the note, then each signed addendum. The
    2000-character chunks are joined exactly as stored - nothing added, nothing removed."""
    parts: dict[str, list[str]] = {}
    for _addendum, part_id, text in chunks:
        parts.setdefault(part_id, []).append(text)
    return [(pid, "".join(texts), len(texts)) for pid, texts in parts.items()]


def move_note(ctx: AgentContext, row: dict[str, str], header: list[str], pdf: bool, names: dict[str, str],
              places: dict[str, Location], files: Path, counts: dict[str, int], items: list[Item],
              lines: list[list[str]], read_data2: bool = False,
              empty_excluded: bool = False) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """Reads one note and uploads its parts (and its PDF) -> its (part document id, text) and its print / PDF cells; both
    empty for an empty note. Adds the note's lines, counts and items. read_data2 (extract_note_text, 3.8.3): a note with no
    typed text is read from ML.DOCDATA2 and moved as stored (note.xml / note.txt), its PDF from that text (3.12.0); the
    visit run leaves it off.
    empty_excluded (all_notes, 3.11.0): a note with no text is a line excluded / NOTE_EMPTY, not a rejected item."""
    doc_id = row["src_document_id"]
    with _limits(ctx, DOCUMENT_LIMITS):
        parts = _note_parts(ctx.ehr.note_text(doc_id))
    data2 = None
    if read_data2 and not any(text.strip() for _p, text, _n in parts):     # XML / other MIME content (3.8.3)
        try:
            with _limits(ctx, DOCUMENT_LIMITS):
                segments = ctx.ehr.note_data2(doc_id, MAX_NOTE_DATA2_BYTES)
        except ValueError:
            return _note_rejected(row, header, doc_id, "OVER_SIZE_LIMIT", counts, items, lines)
        data2 = b"".join(segments)
        if not data2.strip():
            return _note_rejected(row, header, doc_id, "NOTE_EMPTY", counts, items, lines, empty_excluded)
        parts = [(doc_id, data2.decode("utf-8", errors="replace"), len(segments))]
    if not any(text.strip() for _p, text, _n in parts):
        return _note_rejected(row, header, doc_id, "NOTE_EMPTY", counts, items, lines, empty_excluded)
    printed = _note_print_cells(ctx, doc_id, counts, items)
    made = [""] * len(NOTE_PDF_EXTRA)
    if pdf:
        cells = row | dict(zip(NOTE_PRINT_EXTRA, printed, strict=True))
        texts = [text for _p, text, _n in parts] if data2 is None else _data2_texts(data2)
        if isinstance(texts, str):                    # an XML note that is not a readable CDA: its PDF fails, text moves
            counts["pdf_failed"] += 1
            items.append(Item(f"{doc_id}:pdf"[:MAX_REF_CHARS], "failed", texts))
            made = ["failed", texts, "", "", ""]
        else:
            made = _note_pdf_cells(ctx, cells, texts, names, places, files, counts, items)
    for part_id, text, n in parts:
        if data2 is not None:
            fmt = "xml" if _is_xml(data2) else "txt"
        else:
            fmt = "rtf" if text.lstrip().startswith("{\\rtf") else "txt"
        counts["rows"] += 1
        try:
            key = keys.patient_document_key(ctx.client, row["Client Record Number 1"].strip(), doc_id, f"note.{fmt}",
                                            attachment_id="" if part_id == doc_id else part_id)
        except ValueError:
            result = _FileResult("rejected", "DOCUMENT_KEY_INVALID")
        else:
            local = files / f"n{part_id}.{fmt}"
            stored = data2 if data2 is not None else text.encode("utf-8")      # DOCDATA2 bytes exactly as stored
            local.write_bytes(stored)
            try:
                up = _upload_document(ctx, local, lambda _sha, k=key: k, ref=f"{doc_id}:{part_id}")
            finally:
                local.unlink(missing_ok=True)
            size = str(len(stored))
            result = _FileResult(up.status, up.reason, up.s3_key, up.sha256, size if up.s3_key else "")
        counts[result.status] += 1
        if result.status in ("rejected", "failed"):
            items.append(Item(f"{doc_id}:{part_id}"[:MAX_REF_CHARS], result.status, result.reason))
        lines.append([row.get(c, "") for c in header] + [part_id, fmt, str(n), result.s3_key, result.sha256,
                                                         result.size, result.pages, result.status, result.reason]
                     + printed + made)
    return ([(part_id, text) for part_id, text, _n in parts],
            dict(zip(NOTE_PRINT_EXTRA + NOTE_PDF_EXTRA, printed + made, strict=True)))


def _note_rejected(row: dict[str, str], header: list[str], doc_id: str, reason: str, counts: dict[str, int],
                   items: list[Item], lines: list[list[str]],
                   excluded: bool = False) -> tuple[list[tuple[str, str]], dict[str, str]]:
    status = "excluded" if excluded else "rejected"
    counts["rows"] += 1
    counts[status] += 1
    if not excluded:
        items.append(Item(doc_id, status, reason))
    lines.append([row.get(c, "") for c in header] + [doc_id, "", "0", "", "", "", "", status, reason]
                 + [""] * len(NOTE_PRINT_EXTRA + NOTE_PDF_EXTRA))
    return [], {}


def write_note_lines(ctx: AgentContext, command_run: str, batch_id: str, work: Path, header: list[str],
                     lines: list[list[str]]) -> Artifact:
    part = work / "documents.csv.gz"
    written = _write_csv_gz(part, header + list(NOTE_PART_EXTRA) + list(METADATA_DOC_EXTRA) + list(NOTE_PRINT_EXTRA)
                            + list(NOTE_PDF_EXTRA), lines)
    return _upload(ctx, part, keys.part_key(ctx.client, command_run, batch_id, "note_text", "documents.csv.gz"), written)


def _extract_note_text(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """The note text of chosen documents (document_ids, at most 200) of a batch of patients, AS STORED: one file per part
    (.rtf when it starts with '{\\rtf', else .txt) under <patient>/<SDID>_note.<ext> (an addendum: <SDID>-<addendum
    SDID>_note.<ext>). A document is read only when the batch's S09 list holds it, signed, owned or signed by a practice
    user (the user list must be loaded); anything else is NOT_IN_SCOPE and never read. One part per batch: the S09 columns
    + NOTE_PART_EXTRA + METADATA_DOC_EXTRA + NOTE_PRINT_EXTRA + NOTE_PDF_EXTRA. The text itself is never converted.
    A note with no typed text whose content is in ML.DOCDATA2 (XML results / reports, 3.8.3) is moved as stored ->
    <SDID>_note.xml (or .txt), src_note_format xml, src_note_chunks = its segments; larger than 50 MB -> OVER_SIZE_LIMIT.
    pdf=true (3.4.0) also builds each note's encounter PDF as athenaFlow prints it -> <patient>/<SDID>_encounter.pdf;
    a DOCDATA2 note gets its PDF too (3.12.0): an XML (HL7 CDA) note through cda_rtf, plain text as it is; XML that is
    not a readable CDA -> pdf_status failed / XML_UNREADABLE or NON_XML_BODY (the stored copy still moves);
    The clinic lines of its header come from the EHR location table (3.8.2); locations = {src_location_id: [address, phone]}
    overrides them.
    all_notes=true instead of document_ids (3.11.0, the full typed-notes pull): every document of the batch's patients that
    moves (S09 include_flag Y, signed, practice scope) is read; one with no note text at all is a line excluded /
    NOTE_EMPTY with no item - its attached files move with extract_documents."""
    params = command.params
    _check_keys(params, ("batch_id", "pm_patient_ids"), ("phase", "pdf", "locations", "document_ids", "all_notes"))
    pdf, places = _flag(params, "pdf"), _locations(params.get("locations", {}))
    batch_id, ids = _batch_id(params), _id_list(params["pm_patient_ids"], str)
    all_notes, wanted = _flag(params, "all_notes"), params.get("document_ids")
    if all_notes == ("document_ids" in params):
        raise Refused("BAD_PARAMS")
    if not all_notes and (not isinstance(wanted, list) or not 0 < len(wanted) <= MAX_NOTE_DOCUMENTS
                          or not all(isinstance(d, str) and d.isdigit() and len(d) <= 38 for d in wanted)):
        raise Refused("BAD_PARAMS")
    try:
        ehr.validated_ids(ids)
    except ehr.EhrSourceError:
        raise Refused("BAD_PARAMS") from None
    if not ctx.ehr.user_pvids:
        raise Refused("USER_LIST_MISSING")
    _require_window(params, ctx)
    out = work / "s09"
    with _limits(ctx, DOCUMENT_LIMITS):
        ctx.ehr.extract(ids, out, [NOTE_QUERY.split("_")[1]])
        if pdf:     # every location of care from the EHR (3.8.2, user 12/28: a 4th clinic had no address); the command's win
            places = {**ctx.ehr.locations(), **places}
    path = out / f"{NOTE_QUERY}.csv.gz"
    if not path.is_file():
        raise Refused("QUERY_FAILED")
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = list(reader.fieldnames or ())
        if all_notes:
            docs = {r["src_document_id"]: r for r in reader if r.get("include_flag") == "Y"}
            wanted = list(docs)
        else:
            docs = {r["src_document_id"]: r for r in reader if r.get("src_document_id") in set(wanted)}
    files = work / "files"
    files.mkdir()
    counts = {"rows": 0, "uploaded": 0, "excluded": 0, "rejected": 0, "failed": 0, "print_failed": 0,
              **({"pdf": 0, "pdf_failed": 0, "pdf_rejected": 0} if pdf else {})}
    names = {r["src_signer_pvid"]: r["src_signed_by"] for r in docs.values() if r.get("src_signer_pvid") and r.get("src_signed_by")}
    items: list[Item] = []
    lines: list[list[str]] = []
    for doc_id in dict.fromkeys(wanted):
        row = docs.get(doc_id)
        if row is None or row.get("src_status") != "S" or row.get("practice_owned") not in DOCUMENT_OWNERS:
            counts["excluded"] += 1
            items.append(Item(doc_id, "excluded", "NOT_IN_SCOPE"))
            continue
        move_note(ctx, row, header, pdf, names, places, files, counts, items, lines, read_data2=True,
                  empty_excluded=all_notes)
    artifact = write_note_lines(ctx, command.run_id, batch_id, work, header, lines)
    return Outcome(counts, [artifact], items, partial=bool(items))


def _locations(value: object) -> dict[str, Location]:
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and k.isdigit() and isinstance(v, list) and len(v) == len(Location._fields)
            and all(isinstance(x, str) for x in v) for k, v in value.items()):
        raise Refused("BAD_PARAMS")
    return {k: Location(*v) for k, v in value.items()}


def _note_pdf_cells(ctx: AgentContext, row: dict[str, str], texts: list[str], names: dict[str, str],
                    places: dict[str, Location], files: Path, counts: dict[str, int], items: list[Item]) -> list[str]:
    """Builds and uploads the encounter PDF of one note -> its NOTE_PDF_EXTRA cells. A note that only points to an attached
    file gets none (attached_file): the file itself is its PDF. A fault fails this PDF only; the note text is still moved."""
    doc_id = row["src_document_id"]
    local, missing = files / f"p{doc_id}.pdf", ""
    if not row["print_signatures"]:                   # the print fields were not read (already flagged): never an incomplete PDF
        counts["pdf_failed"] += 1
        return ["failed", "NOTE_PRINT_FAILED", "", "", ""]
    try:
        page = page_of(row, texts, names, places)
        if page is None:
            return ["attached_file", "", "", "", ""]
        unknown = note_pdf.PdfRenderer(ctx.now().date()).render(page, local)
        missing = " ".join([*page.missing, *(["characters"] if unknown else [])])
        key = keys.patient_document_key(ctx.client, row["Client Record Number 1"].strip(), doc_id, "encounter.pdf")
        over = _over_athena_limit(local)
        up = _upload_document(ctx, local, lambda _sha: key, ref=f"{doc_id}:pdf")
    except UploadError:
        raise                                         # transient: the whole command is retried
    except note_pdf.FontsMissing:
        up = _DocResult("failed", "PDF_FONT_MISSING")
    except Exception as exc:  # noqa: BLE001 - one bad note must not stop the batch; its text may be in the message
        log.warning("encounter pdf not built: %s", type(exc).__name__)
        up = _DocResult("failed", "PDF_RENDER_FAILED")
    finally:
        local.unlink(missing_ok=True)
    if up.status == "uploaded" and over:              # moved like an over-limit attached file: in S3, on the reject list
        counts["pdf_rejected"] += 1
        items.append(Item(f"{doc_id}:pdf"[:MAX_REF_CHARS], "rejected", over))
        return ["rejected", over, missing, up.s3_key, up.sha256]
    if up.status == "uploaded":
        counts["pdf"] += 1
        return [up.status, "", missing, up.s3_key, up.sha256]
    counts["pdf_failed"] += 1
    items.append(Item(f"{doc_id}:pdf"[:MAX_REF_CHARS], up.status, up.reason))
    return [up.status, up.reason or "", missing, "", ""]


def _over_athena_limit(pdf: Path) -> str:
    """athena's per-file limits for a built encounter PDF: OVER_SIZE_LIMIT (50 MB), OVER_PAGE_LIMIT (175 pages) or ""."""
    if pdf.stat().st_size > document_files.ATHENA_MAX_BYTES:
        return "OVER_SIZE_LIMIT"
    return "OVER_PAGE_LIMIT" if document_files.count_pages(pdf, ".pdf") > document_files.MAX_PAGES else ""


def _note_print_cells(ctx: AgentContext, doc_id: str, counts: dict[str, int], items: list[Item]) -> list[str]:
    """The NOTE_PRINT_EXTRA cells of one note (home phone; the others as JSON). A read fault blanks them and
    is flagged (<doc>:print, print_failed) - the note text itself is still moved."""
    try:
        with _limits(ctx, DOCUMENT_LIMITS):
            got = ctx.ehr.note_print(doc_id)
    except ehr.EhrSourceError as exc:
        if _source_transient(exc):
            raise                                     # connection lost: the batch is repeated, never a PDF left out
        log.warning("note print fields not read: %s", exc.code)
        counts["print_failed"] += 1
        items.append(Item(f"{doc_id}:print"[:MAX_REF_CHARS], "failed", "NOTE_PRINT_FAILED"))
        return [""] * len(NOTE_PRINT_EXTRA)
    return [got["home_phone"], json.dumps(got["provider"]) if got["provider"] else "", json.dumps(got["signatures"]),
            json.dumps(got["header"]), json.dumps(got["filed"])]


REPORT_GUARDS = ("REPORT_TOO_MANY_ROWS", "REPORT_IDENTIFIES_PATIENTS")


def _pack_query(command: Command, ctx: AgentContext, kind: str) -> tuple[str, query_pack.Query]:
    """The checked SQL and manifest entry of the signed pack query a run_report / run_extract command names; refused when
    the entry is of the other kind (QUERY_KIND_MISMATCH) or an after-hours query is asked for outside ctx.window."""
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
    if query.kind != kind:
        raise Refused("QUERY_KIND_MISMATCH")
    if query.after_hours and not in_window(ctx.now().time(), ctx.window):
        raise Refused("OUTSIDE_WINDOW")
    return sql, query


def _run_report(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """One report query of a signed query pack (query_packs.PackStore): verified, run read-only on the EHR (or the PM
    database for source pm, 2.4.0), CSV uploaded under sync/reports/. Shareable aggregates only: an output column that
    identifies a patient or more than max_rows rows stops the report and nothing is uploaded. A query signed patient_level
    (3.7.0) may return identifiers and is uploaded with the patient data under sync/extracts/ instead. after_hours queries run only
    inside ctx.window. An extract entry is refused (run_extract only)."""
    sql, query = _pack_query(command, ctx, "report")
    pack, report = command.params["pack"], command.params["report"]
    path = work / "report.csv.gz"
    try:
        if query.source == "pm":                 # PM connection: its own query timeout (pm.QUERY_TIMEOUT_S)
            rows = ctx.pm.report(sql, path, query.max_rows, patient_level=query.patient_level)
        else:
            with _limits(ctx, HEAVY_LIMITS if query.heavy else REPORT_LIMITS):
                rows = ctx.ehr.report(sql, path, query.max_rows, patient_level=query.patient_level)
    except SOURCE_ERRORS as exc:
        if exc.code in REPORT_GUARDS:
            raise Refused(exc.code) from None
        raise
    key_of = keys.extract_key if query.patient_level else keys.report_key
    artifact = _upload(ctx, path, key_of(ctx.client, pack, report, command.command_id), rows)
    data = {"pack": pack, "report": report, "query_sha256": query.sha256}
    if query.patient_level:
        data["patient_level"] = True
    return Outcome({"rows": rows}, [artifact], data=data)


def _run_extract(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """One EXTRACT query of a signed query pack (kind 'extract', 3.0.0): a patient-level athena import file (e.g.
    demographicsmatch) run read-only on the live PM database and uploaded under sync/extracts/ in our bucket - the same
    trust boundary as extract_pm's raw tables. Only signed, hash-pinned extract entries run (no ad-hoc SQL); a report entry
    is refused. More than max_rows rows stops it and nothing is uploaded. Logs carry the key and the row count only."""
    sql, query = _pack_query(command, ctx, "extract")
    pack, report = command.params["pack"], command.params["report"]
    path = work / "extract.csv.gz"
    try:
        rows = ctx.pm.extract_query(sql, path, query.max_rows)
    except PmSourceError as exc:
        if exc.code == "EXTRACT_TOO_MANY_ROWS":
            raise Refused(exc.code) from None
        raise
    artifact = _upload(ctx, path, keys.extract_key(ctx.client, pack, report, command.command_id), rows)
    return Outcome({"rows": rows}, [artifact], data={"pack": pack, "report": report, "query_sha256": query.sha256})


def _update_agent(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """Install a signed agent release side by side (updater.Updater: verified, pip only when requirements changed,
    self-checked, pointer switched). The answer goes out first; then the loop stops (restart_requested) and the launcher
    starts the new version. A redelivered update_agent is answered from the journal, never run again."""
    _check_keys(command.params, ("version",))
    version = command.params["version"]
    if not agent_release.is_release_version(version):
        raise Refused("BAD_PARAMS")
    if ctx.updater is None:
        raise Refused("UPDATE_NOT_CONFIGURED")
    try:
        installed = ctx.updater.install(version)
    except agent_release.ReleaseError as exc:
        raise Refused(exc.code) from None
    except ReleaseUnavailable as exc:
        raise TransientFailure(type(exc).__name__) from exc
    ctx.restart_requested = True
    return Outcome({"pip_ran": int(installed.pip)}, data={"old_version": installed.old, "new_version": installed.new})


def _encounter_run(command: Command, ctx: AgentContext, work: Path) -> Outcome:
    """The saved encounter run (encounter_job.py): action start / status / pause / resume / cancel; answers at once, the work
    is done between commands. start needs its scope said out loud: scope "all" (every PM patient that is not obsolete) or
    documents {PM patient id: [document ids]}; batch_size = patients per batch. Counts and codes only."""
    params = command.params
    action = params.get("action")
    if ctx.job is None:
        raise Refused("NO_JOB")
    try:
        if action == "start":
            return _job_outcome(_start_encounters(command, ctx))
        _check_keys(params, ("action",))
        if action not in ("status", "pause", "resume", "cancel"):
            raise Refused("BAD_PARAMS")
        return _job_outcome(getattr(ctx.job, action)())
    except JobError as exc:
        raise Refused(str(exc)) from None


def _start_encounters(command: Command, ctx: AgentContext) -> dict:
    params = command.params
    _check_keys(params, ("action",), ("scope", "documents", "batch_size"))
    size = params.get("batch_size", encounter_job.BATCH_SIZE)
    if ("scope" in params) == ("documents" in params) or type(size) is not int or not 0 < size <= MAX_BATCH_IDS:
        raise Refused("BAD_PARAMS")
    chosen = params.get("documents")
    if chosen is None and params["scope"] != "all":
        raise Refused("BAD_PARAMS")
    if chosen is not None and not (isinstance(chosen, dict) and chosen and all(
            isinstance(docs, list) and docs and all(isinstance(d, str) and d.isdigit() and len(d) <= 38 for d in docs)
            for docs in chosen.values())):
        raise Refused("BAD_PARAMS")
    if not ctx.ehr.user_pvids:
        raise Refused("USER_LIST_MISSING")
    if chosen is None:
        listed = {r.patient_id.strip() for r in ctx.pm.list_patients() if r.included and r.patient_id}
        patients = {p: None for p in sorted(p for p in listed if clinical_extract.st.valid_pm_id(p) and keys.is_id(p))}
        if len(patients) != len(listed):
            log.warning("encounter_run patients_with_unusable_id=%d", len(listed) - len(patients))
    else:
        patients = chosen
        if not all(clinical_extract.st.valid_pm_id(p) and keys.is_id(p) for p in patients):
            raise Refused("BAD_PARAMS")
    return ctx.job.start(command.run_id, patients, size)


def _job_outcome(status: dict) -> Outcome:
    counts = {k: status[k] for k in ("patients", "batches", "batches_done", "batches_failed") if k in status}
    return Outcome(counts, data=status)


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
    "run_extract": _handler(_run_extract),
    "update_agent": _handler(_update_agent),
    "extract_documents": _handler(_extract_documents),
    "extract_pm_files": _handler(_extract_pm_files),
    "extract_ehr_images": _handler(_extract_ehr_images),
    "extract_note_text": _handler(_extract_note_text),
    "encounter_run": _handler(_encounter_run),
}
