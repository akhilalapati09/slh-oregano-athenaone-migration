"""Starts and watches the encounter run that the client agent does by itself (agent 3.5.0): it picks the visit notes, builds the
PDFs and the encounter JSONs, and uploads them. This tool only sends short commands; nothing is planned or built here.

    py -m oregon_sync.tools.encounter_run_tool start --run-id <run> --documents <chosen.csv> --profile P     # pm_id,document_id
    py -m oregon_sync.tools.encounter_run_tool start --run-id <run> --all --profile P                        # every patient
    py -m oregon_sync.tools.encounter_run_tool status | pause | resume | cancel --profile P
    py -m oregon_sync.tools.encounter_run_tool fetch --run-id <run> --out <folder> --profile P               # PHI: reports, JSONs

Prints counts and codes only."""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from oregon_sync.common import keys
from oregon_sync.common.protocol import Command
from oregon_sync.tools import query_pack_tool as qpt
from oregon_sync.tools.query_pack_tool import ToolError

ACTIONS = ("status", "pause", "resume", "cancel")
REPORT_FILE = "encounter_report.csv.gz"
BATCH_SIZE, WAIT_S = 25, 900                            # a running batch is finished before a command is answered


def start_params(documents: Path | None, everyone: bool, batch_size: int) -> dict[str, Any]:
    if (documents is None) == (not everyone):
        raise ToolError("say what to run: --documents <csv> or --all")
    params: dict[str, Any] = {"action": "start", "batch_size": batch_size}
    if documents is None:
        return params | {"scope": "all"}
    chosen: dict[str, list[str]] = {}
    with documents.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            docs = chosen.setdefault(row["pm_id"].strip(), [])
            if row["document_id"].strip() not in docs:
                docs.append(row["document_id"].strip())
    if not chosen:
        raise ToolError("the document list is empty")
    return params | {"documents": chosen}


def status_lines(s: dict[str, Any]) -> list[str]:
    if s.get("state") == "none":
        return ["no encounter run on the agent"]
    why = f" ({s['reason']})" if s.get("reason") else ""
    return [f"{s['run_id']}: {s['state']}{why} - batches {s['batches_done']} of {s['batches']} done, {s['batches_failed']} failed, "
            f"{s['patients']} patients", "  " + ", ".join(f"{k} {v}" for k, v in sorted(s["counts"].items())),
            *(f"  {f['batch_id']}: {f['code']}" for f in s["failed"])]


def fetch(s3: Any, bucket: str, client: str, run_id: str, out: Path) -> tuple[int, int]:
    """Reports, note lines and JSONs of every finished batch -> <out>/<batch>/...; returns (files, batches without a report:
    not finished or set aside). Every name comes from the run's status and reports: this AWS user may not list the bucket."""
    def read(batch: str, source: str, name: str) -> bytes:
        return s3.get_object(Bucket=bucket, Key=keys.part_key(client, run_id, batch, source, name))["Body"].read()

    files = unfinished = 0
    for n in range(1, json.loads(read("run", "control", "encounter_status.json"))["batches"] + 1):
        batch = f"b{n:05d}"
        try:
            got = {REPORT_FILE: read(batch, "encounters", REPORT_FILE)}
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("AccessDenied", "NoSuchKey"):      # AccessDenied: missing, seen without list
                raise
            unfinished += 1
            continue
        notes = list(csv.DictReader(io.StringIO(gzip.decompress(got[REPORT_FILE]).decode())))
        got["visit_notes_report.csv.gz"] = read(batch, "encounters", "visit_notes_report.csv.gz")
        if notes:
            got["documents.csv.gz"] = read(batch, "note_text", "documents.csv.gz")
        for patient in sorted({r["pm_id"] for r in notes if r["status"] == "JSON"}):
            got[f"{patient}_encounters.json"] = read(batch, "encounters", f"{patient}_encounters.json")
        (out / batch).mkdir(parents=True, exist_ok=True)
        for name, data in got.items():
            (out / batch / name).write_bytes(data)
        files += len(got)
    return files, unfinished


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("start", *ACTIONS, "fetch"))
    ap.add_argument("--run-id", default="encounters")
    ap.add_argument("--documents", type=Path)
    ap.add_argument("--all", action="store_true", help="every patient: the full run")
    ap.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--wait", type=int, default=WAIT_S)
    ap.add_argument("--profile", default=None)
    for name in ("client", "region", "bucket", "command_queue_url", "result_queue_url"):
        ap.add_argument("--" + name.replace("_", "-"), default=qpt.DEFAULTS[name])
    a = ap.parse_args(argv)
    try:
        s3, sqs = qpt._session(a.profile, a.region)
        if a.action == "fetch":
            if a.out is None:
                raise ToolError("fetch needs --out")
            files, unfinished = fetch(s3, a.bucket, a.client, a.run_id, a.out)
            print(f"{files} files -> {a.out}; batches without a report: {unfinished}")
            return 0
        params = start_params(a.documents, a.all, a.batch_size) if a.action == "start" else {"action": a.action}
        command = Command(f"enc-{a.action}-{datetime.now():%Y%m%d%H%M%S}", a.run_id, "encounter_run", params, qpt._issued())
        result = qpt._send_and_wait(sqs, a.command_queue_url, a.result_queue_url, command, a.wait, time.monotonic)
        if result.status == "failed":
            raise ToolError(f"refused by the agent: {result.error_code}")
    except ToolError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    print(*status_lines(result.data), sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
