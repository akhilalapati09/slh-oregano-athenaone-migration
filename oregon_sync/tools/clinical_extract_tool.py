"""Stage 2 clinical extract through the sync agent: plan batches of PM patient ids, send one extract_ehr command per batch
over SQS (the agent on ONA0067 runs the bundled EHR_S00..S08 queries and uploads one .csv.gz per query to S3), record each
batch in a local ledger, and fetch the batch files to this PC for the athena clinical build (athena_clinical.py).

    py -m oregon_sync.tools.clinical_extract_tool plan  --run-id clin20261202 --crn ..\\Exports\\Run18\\clientrecordnumber.csv
                                                        [--batch-size 500] [--limit 50]        (--limit = pilot slice)
                                                        [--segments S09]   (S09 only = document review manifest)
    py -m oregon_sync.tools.clinical_extract_tool send  --run-id clin20261202 [--max-batches N] [--wait 3600]
    py -m oregon_sync.tools.clinical_extract_tool status --run-id clin20261202
    py -m oregon_sync.tools.clinical_extract_tool retry --run-id clin20261202          (failed batches back to pending)
    py -m oregon_sync.tools.clinical_extract_tool fetch --run-id clin20261202 --out <folder>

Batches run one after another, inside the agent's night window (outside it the agent answers OUTSIDE_WINDOW and the tool
stops, leaving the batch pending). A batch with no answer in --wait seconds is marked waiting; the next send collects its
result before sending anything new, so no batch is sent twice. The ledger (%USERPROFILE%\\.oregon_sync\\extracts\\<run>\\)
holds the PM ids and S3 keys: it stays on this PC. Nothing patient-level is ever printed - batch ids and counts only.
The batch files are PHI: fetch them only to a secure work folder, never to Drive or email."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from oregon_sync.common import keys
from oregon_sync.common.protocol import Command, ProtocolError, Result, decode_result, encode
from oregon_sync.tools import query_console_core as core
from oregon_sync.tools import query_pack_tool as tool

RUNS_DIR = core.CONSOLE_DIR / "extracts"
SEGMENTS = ("S00", "S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08")     # the default: the clinical build
ALLOWED_SEGMENTS = SEGMENTS + ("S09",)   # S09 = document list (status, dates, owner) for the review manifest, only on request
MAX_BATCH = 500                                                                 # the agent's MAX_BATCH_IDS
KINDS = ("extract_ehr", "extract_documents", "extract_pm_files", "extract_ehr_images", "extract_note_text")   # documents_tool
FILE_KINDS = {"extract_documents": "attached files", "extract_pm_files": "PM files", "extract_ehr_images": "embedded images",
              "extract_note_text": "note text"}
MAX_BATCH_DOCUMENTS = 200          # extract_note_text: document ids per command (agent MAX_NOTE_DOCUMENTS)
PM_CATEGORY = "Legacy Patient ID"
POLL_S = 20


class ToolError(RuntimeError):
    """A refusal or stop with a plain message for the operator (never patient ids)."""


# ---------- plan ----------

def pm_patient_ids(crn_csv: Path) -> list[str]:
    """PM PatientIds from the Stage 1 Clientrecordnumber file (the 'Legacy Patient ID' rows), unique, in file order."""
    with crn_csv.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if not {"Record Number Category", "Client Record Number"} <= set(reader.fieldnames or ()):
            raise ToolError(f"{crn_csv.name} needs the columns Record Number Category and Client Record Number")
        seen: dict[str, None] = {}
        for n, row in enumerate(reader, start=2):
            if row["Record Number Category"] != PM_CATEGORY:
                continue
            pm = row["Client Record Number"].strip()
            if not tool.clinical_extract.st.valid_pm_id(pm):
                raise ToolError(f"line {n} of {crn_csv.name}: not a valid PM id")
            seen.setdefault(pm, None)
    return list(seen)


def ids_from_file(path: Path) -> list[str]:
    """PM PatientIds from the pm_id column of a patient list (e.g. the validation sample_patients.csv), unique, in file
    order; blank cells are skipped."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if "pm_id" not in (reader.fieldnames or ()):
            raise ToolError(f"{path.name} needs a pm_id column")
        seen: dict[str, None] = {}
        for n, row in enumerate(reader, start=2):
            pm = (row["pm_id"] or "").strip()
            if not pm:
                continue
            if not tool.clinical_extract.st.valid_pm_id(pm):
                raise ToolError(f"line {n} of {path.name}: not a valid PM id")
            seen.setdefault(pm, None)
    return list(seen)


def _ledger_path(runs: Path, run_id: str) -> Path:
    return runs / run_id / "ledger.json"


def load(runs: Path, run_id: str) -> dict:
    try:
        return json.loads(_ledger_path(runs, run_id).read_text(encoding="utf-8"))
    except OSError:
        raise ToolError(f"no run '{run_id}' - plan it first") from None


def save(runs: Path, ledger: dict) -> None:
    """Write via a temp file so a crash never leaves half a ledger."""
    path = _ledger_path(runs, ledger["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def plan(runs: Path, run_id: str, ids: list[str], batch_size: int = MAX_BATCH, segments: list[str] | None = None,
         limit: int | None = None, kind: str = "extract_ehr", documents: dict[str, list[str]] | None = None,
         options: dict[str, Any] | None = None) -> dict:
    """documents (extract_note_text only): PM PatientId -> the document ids to read; batches then also stop before their
    document ids pass MAX_BATCH_DOCUMENTS and carry them ('document_ids'); a patient with more is split over batches.
    options: further command parameters, the same for every batch (extract_note_text: pdf, locations; all_notes = the agent
    finds every moving note of each patient batch itself, agent 3.11.0)."""
    if kind not in KINDS:
        raise ToolError(f"kind must be one of {', '.join(KINDS)}")
    all_notes = bool((options or {}).get("all_notes"))
    if all_notes and (kind != "extract_note_text" or documents):
        raise ToolError("all notes is a note text run without a document list")
    if (kind == "extract_note_text") != (bool(documents) or all_notes):
        raise ToolError("a note text run needs a document list (or all notes), and only a note text run takes one")
    if documents:
        ids = [i for i in ids if documents.get(i)]
    segments = list(segments or SEGMENTS) if kind == "extract_ehr" else []
    if not keys.is_id(run_id) or len(run_id) > 40:
        raise ToolError("run id: letters, digits, '-', '_' only, e.g. clin20261202")
    if not 1 <= batch_size <= MAX_BATCH:
        raise ToolError(f"batch size must be 1..{MAX_BATCH}")
    if kind == "extract_ehr" and (not segments or not set(segments) <= set(ALLOWED_SEGMENTS)):
        raise ToolError(f"segments must be among {', '.join(ALLOWED_SEGMENTS)}")
    if limit is not None and limit < 1:
        raise ToolError("limit must be at least 1")
    if not ids:
        raise ToolError("no patient ids")
    if _ledger_path(runs, run_id).exists():
        raise ToolError(f"run '{run_id}' exists - runs are never overwritten; pick a new run id")
    ids = ids[:limit] if limit else ids
    groups: list[dict[str, list[str]]] = []      # batch: patient -> its document ids (none but for a note text run)
    size = 0
    for pm in ids:
        docs = documents[pm] if documents else []
        for start in range(0, max(len(docs), 1), MAX_BATCH_DOCUMENTS):
            chunk = docs[start:start + MAX_BATCH_DOCUMENTS]
            if not groups or len(groups[-1]) >= batch_size or size + len(chunk) > MAX_BATCH_DOCUMENTS:
                groups.append({})
                size = 0
            groups[-1][pm] = chunk
            size += len(chunk)
    batches = [{"batch_id": f"b{n:04d}", "ids": list(group), "status": "pending", "command_id": "",
                "counts": {}, "artifacts": [], "error_code": "", "finished_at": "",
                **({"document_ids": [d for docs in group.values() for d in docs]} if documents else {})}
               for n, group in enumerate(groups, start=1)]
    ledger = {"run_id": run_id, "kind": kind, "segments": segments, "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "patients": len(ids), "batches": batches, **({"options": options} if options else {})}
    save(runs, ledger)
    return ledger


def retry_failed(runs: Path, run_id: str) -> int:
    ledger = load(runs, run_id)
    failed = [b for b in ledger["batches"] if b["status"] == "failed"]
    for b in failed:
        b.update(status="pending", error_code="", command_id="")
    save(runs, ledger)
    return len(failed)


# ---------- send ----------

def _wait_for(sqs: Any, result_url: str, wanted: set[str], wait_s: int, clock: Callable[[], float]) -> dict[str, Result]:
    """Results for any of the wanted command ids within wait_s; every other result is released untouched for its owner."""
    found: dict[str, Result] = {}
    deadline = clock() + wait_s
    while clock() < deadline and not found:
        for message in sqs.receive_message(QueueUrl=result_url, MaxNumberOfMessages=10,
                                           WaitTimeSeconds=POLL_S).get("Messages", []):
            try:
                result = decode_result(message["Body"])
            except ProtocolError:
                result = None
            if result is None or result.command_id not in wanted:
                sqs.change_message_visibility(QueueUrl=result_url, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=0)
                continue
            sqs.delete_message(QueueUrl=result_url, ReceiptHandle=message["ReceiptHandle"])
            found[result.command_id] = result
    return found


def _record(batch: dict, result: Result) -> None:
    if result.error_code == "OUTSIDE_WINDOW":
        batch.update(status="pending", command_id="", error_code="")
        return
    ok = result.status in ("ok", "partial")    # partial: extract_documents with rejected files - the batch is done
    failed_queries, codes = result.data.get("failed_queries") or [], result.data.get("error_codes") or []
    detail = "" if ok else " ".join(f"{k} {c}".strip() for k, c in zip(failed_queries, codes or [""] * len(failed_queries)))
    batch.update(status="done" if ok else "failed", error_code="" if ok else (result.error_code or "FAILED"), error_detail=detail,
                 counts=dict(result.counts), finished_at=result.finished_at,
                 artifacts=[{"s3_key": a.s3_key, "sha256": a.sha256, "size": a.size, "rows": a.rows} for a in result.artifacts])


def summary(ledger: dict) -> dict[str, int]:
    out = {"done": 0, "failed": 0, "waiting": 0, "pending": 0}
    for b in ledger["batches"]:
        out[b["status"]] += 1
    return out


def command_params(ledger: Mapping[str, Any], batch: Mapping[str, Any]) -> dict[str, Any]:
    params = {"batch_id": batch["batch_id"], "pm_patient_ids": batch["ids"], **ledger.get("options", {})}
    if ledger.get("kind", "extract_ehr") == "extract_ehr":
        params["segments"] = ledger["segments"]
    if batch.get("document_ids"):
        params["document_ids"] = batch["document_ids"]
    return params


def send(sqs: Any, command_url: str, result_url: str, runs: Path, run_id: str, wait_s: int = 3600,
         clock: Callable[[], float] = time.monotonic, max_batches: int | None = None,
         on_progress: Callable[[str], None] = lambda _m: None) -> dict[str, int]:
    """Collect any waiting batch first, then send pending batches one at a time. Stops (ToolError) on OUTSIDE_WINDOW or
    when a batch gets no answer in wait_s (it is left 'waiting' and collected by the next send)."""
    ledger = load(runs, run_id)
    for batch in [b for b in ledger["batches"] if b["status"] == "waiting"]:
        got = _wait_for(sqs, result_url, {batch["command_id"]}, wait_s, clock)
        if not got:
            raise ToolError(f"no result yet for {batch['batch_id']} - the agent may still be running it; try again later")
        _record(batch, got[batch["command_id"]])
        save(runs, ledger)
        on_progress(f"{batch['batch_id']}: {batch['status']}")
    pending = [b for b in ledger["batches"] if b["status"] == "pending"]
    for batch in pending[:max_batches] if max_batches is not None else pending:
        kind = ledger.get("kind", "extract_ehr")
        command = Command(f"ext-{run_id}-{batch['batch_id']}-{uuid.uuid4().hex[:12]}", run_id, kind,
                          command_params(ledger, batch), tool._issued())
        sqs.send_message(QueueUrl=command_url, MessageBody=encode(command))
        batch.update(status="waiting", command_id=command.command_id)
        save(runs, ledger)
        on_progress(f"{batch['batch_id']}: sent ({len(batch['ids'])} patients), waiting up to {wait_s}s")
        got = _wait_for(sqs, result_url, {command.command_id}, wait_s, clock)
        if not got:
            raise ToolError(f"no result for {batch['batch_id']} within {wait_s}s - it stays 'waiting'; run send again later")
        result = got[command.command_id]
        _record(batch, result)
        save(runs, ledger)
        if result.error_code == "OUTSIDE_WINDOW":
            raise ToolError("OUTSIDE_WINDOW - the agent runs extracts only in its night window; batch left pending")
        on_progress(f"{batch['batch_id']}: {batch['status']}" + (f" ({batch['error_code']})" if batch["error_code"] else
                                                                 f" ({sum(batch['counts'].values())} rows)"))
    return summary(ledger)


# ---------- fetch ----------

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(s3: Any, bucket: str, runs: Path, run_id: str, out: Path) -> tuple[int, int]:
    """Download every artifact of the done batches to out/<batch>/<file>, verified by SHA-256. Returns (fetched, kept)."""
    ledger = load(runs, run_id)
    fetched = kept = 0
    for batch in [b for b in ledger["batches"] if b["status"] == "done"]:
        folder = out / batch["batch_id"]
        for art in batch["artifacts"]:
            target = folder / art["s3_key"].rsplit("/", 1)[-1]
            if target.is_file() and _sha256(target) == art["sha256"]:
                kept += 1
                continue
            folder.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".part")
            try:
                tmp.write_bytes(s3.get_object(Bucket=bucket, Key=art["s3_key"])["Body"].read())
            except (ClientError, BotoCoreError) as exc:
                code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
                hint = " - add the IAM statement OperatorReadClientFolder (runbook 11.7)" if code == "AccessDenied" else ""
                raise ToolError(f"{batch['batch_id']}/{target.name}: download failed ({code}){hint}") from exc
            if _sha256(tmp) != art["sha256"]:
                tmp.unlink()
                raise ToolError(f"{batch['batch_id']}/{target.name}: checksum differs from what the agent uploaded")
            os.replace(tmp, target)
            fetched += 1
    return fetched, kept


# ---------- status ----------

def status_lines(ledger: dict) -> list[str]:
    s = summary(ledger)
    batches = f"done {s['done']}, failed {s['failed']}, waiting {s['waiting']}, pending {s['pending']}"
    if ledger.get("kind") in FILE_KINDS:
        totals = dict.fromkeys(("rows", "uploaded", "excluded", "rejected", "failed"), 0) if s["done"] else {}
        for b in ledger["batches"]:
            for name, n in b["counts"].items():
                totals[name] = totals.get(name, 0) + n
        lines = [(f"run {ledger['run_id']}: {ledger['patients']} patients in {len(ledger['batches'])} batches "
                  f"({FILE_KINDS[ledger['kind']]})"),
                 f"{batches}; files: " + (", ".join(f"{k} {v}" for k, v in totals.items()) or "none yet")]
    else:
        rows = sum(sum(b["counts"].values()) for b in ledger["batches"])
        lines = [(f"run {ledger['run_id']}: {ledger['patients']} patients in {len(ledger['batches'])} batches "
                  f"(segments {','.join(ledger['segments'])})"), f"{batches}; {rows} rows extracted"]
    lines += [f"  {b['batch_id']}: failed {b['error_code']}" + (f" ({b['error_detail']})" if b.get("error_detail") else "")
              for b in ledger["batches"] if b["status"] == "failed"]
    return lines


# ---------- command line ----------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "send", "status", "retry", "fetch"):
        p = sub.add_parser(name)
        p.add_argument("--run-id", required=True)
        p.add_argument("--runs", type=Path, default=RUNS_DIR)
    source = sub.choices["plan"].add_mutually_exclusive_group(required=True)
    source.add_argument("--crn", type=Path, help="Stage 1 clientrecordnumber.csv (every patient)")
    source.add_argument("--ids-file", type=Path, help="a patient list with a pm_id column (e.g. sample_patients.csv)")
    sub.choices["plan"].add_argument("--batch-size", type=int, default=MAX_BATCH)
    sub.choices["plan"].add_argument("--limit", type=int, default=None, help="only the first N patients (pilot)")
    sub.choices["plan"].add_argument("--segments", default=None,
                                     help="comma separated, default S00..S08; S09 = document list for the review manifest")
    for name in ("send", "fetch"):
        sub.choices[name].add_argument("--profile", default=core.DEFAULT_PROFILE)
        sub.choices[name].add_argument("--bucket", default=tool.DEFAULTS["bucket"])
    sub.choices["send"].add_argument("--max-batches", type=int, default=None)
    sub.choices["send"].add_argument("--wait", type=int, default=3600, help="seconds to wait for each batch")
    sub.choices["fetch"].add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "plan":
            ids = pm_patient_ids(a.crn) if a.crn else ids_from_file(a.ids_file)
            segments = [s.strip() for s in a.segments.split(",") if s.strip()] if a.segments else None
            ledger = plan(a.runs, a.run_id, ids, a.batch_size, segments=segments, limit=a.limit)
            print(*status_lines(ledger), sep="\n")
        elif a.cmd == "status":
            print(*status_lines(load(a.runs, a.run_id)), sep="\n")
        elif a.cmd == "retry":
            print(f"{retry_failed(a.runs, a.run_id)} failed batch(es) back to pending")
        elif a.cmd == "send":
            _, sqs = tool._session(a.profile, tool.REGION)
            send(sqs, tool.DEFAULTS["command_queue_url"], tool.DEFAULTS["result_queue_url"], a.runs, a.run_id, a.wait,
                 max_batches=a.max_batches, on_progress=print)
            print(*status_lines(load(a.runs, a.run_id)), sep="\n")
        else:
            s3, _ = tool._session(a.profile, tool.REGION)
            fetched, kept = fetch(s3, a.bucket, a.runs, a.run_id, a.out)
            print(f"fetched {fetched} file(s), {kept} already here and verified -> {a.out}")
    except ToolError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
