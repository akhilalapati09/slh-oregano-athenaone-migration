"""Documents to S3 through the sync agent, without the controller: plan batches of PM patient ids, send one extract_documents
command per batch over SQS (the agent on ONA0067 runs EHR_S11 for the batch, copies every accepted attached file AS IT IS
to S3 and uploads a metadata part per batch), fetch the parts, verify every uploaded document in S3 (size + SHA-256) and
build the athena Documents import files. Same ledger, send loop and fetch as clinical_extract_tool.py.

    py -m oregon_sync.tools.documents_tool plan   --run-id docval20261203 --ids-file <sample_patients.csv> [--batch-size 25]
    py -m oregon_sync.tools.documents_tool plan   --run-id pmfiles20261204 --ids-file <...> --pm-files
                                                  (files held in the PM database, agent 2.6.0+; then the same steps)
    py -m oregon_sync.tools.documents_tool send   --run-id docval20261203 [--max-batches N] [--wait 3600]
    py -m oregon_sync.tools.documents_tool status --run-id docval20261203
    py -m oregon_sync.tools.documents_tool retry  --run-id docval20261203          (failed batches back to pending)
    py -m oregon_sync.tools.documents_tool fetch  --run-id docval20261203 --out <secure folder>
    py -m oregon_sync.tools.documents_tool verify --run-id docval20261203 --out <same folder> [--bucket slh-rpa-intg]
    py -m oregon_sync.tools.documents_tool rejects --run-id docval20261203 --out <same folder>   (client report of rejects)
    py -m oregon_sync.tools.documents_tool build  --run-id docval20261203 --out <same folder> --bucket slh-rpa-intg
                                                  (--identity-name <name from the athena Imports PM> | --placeholder-identity)
                                                  [--load <folder>] [--max-rows 50000] [--appointments <PM_E05 csv>]
       athena loads: --bucket slh-rpa --identity-name Smartlink (athena 12/30: Identity Name 'Smartlink' with a
       read-only key kept in athena's vault - Option B; it replaces the bucket name used since 12/28);
       --appointments: visit files get 'Related to Office Visit: <PM appointment type> <date>' (ONA 12/24)
       typed-note runs (plan --all-notes --pdf): verify / rejects / build work the same; athena gets each note's encounter
       PDF (addenda are inside it; notes that only point to an attached file are left out - that file moves with the
       documents run; XML notes go as stored)

verify writes <ledger folder>/verify.csv (S3 key -> verified | missing | mismatch; keys are content hashes, no PHI). build
writes <load>/documents/Documents_NNNN.csv + exceptions.csv and <load>/reconciliation.json (default <out>/athena); then run
    py etl\\validate_load.py <load>
--placeholder-identity puts PLACEHOLDER_IDENTITY into Identity Name: a TEST BUILD to check the files, never for athena.
The metadata parts and the Documents files are PHI: keep them in a secure work folder, never Drive or email. Nothing
patient-level is printed - batch ids and counts only."""
from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from oregon_sync.agent.note_page import Location
from oregon_sync.common import keys
from oregon_sync.controller import athena_documents, document_labels
from oregon_sync.controller.document_verify import verify_documents
from oregon_sync.controller.row_hash import LoadError
from oregon_sync.tools import clinical_extract_tool as ext
from oregon_sync.tools import query_console_core as core
from oregon_sync.tools import query_pack_tool as tool

KIND = "extract_documents"
PM_FILES_KIND = "extract_pm_files"     # files held in the PM database (client mapping sheet #8), same part layout
IMAGES_KIND = "extract_ehr_images"     # images stored inside athenaFlow (agent 2.7.0, ONA IT #7), same part layout
NOTES_KIND = "extract_note_text"       # note text of chosen documents (agent 2.7.0, confidential samples)
KINDS = (KIND, PM_FILES_KIND, IMAGES_KIND, NOTES_KIND)
DEFAULT_BATCH = 25                 # patients per command: a few thousand files, well inside one night window
PART_NAME = "documents.csv.gz"
VERIFY_FILE = "verify.csv"
PLACEHOLDER_IDENTITY = "PLACEHOLDER-NOT-FOR-ATHENA"
VERIFY_STATES = ("verified", "missing", "mismatch")


def part_files(out: Path) -> list[Path]:
    """The fetched metadata parts: <out>/<batch>/documents.csv.gz, in batch order."""
    return sorted(out.glob(f"*/{PART_NAME}"))


def _parts(out: Path) -> list[Path]:
    parts = part_files(out)
    if not parts:
        raise ext.ToolError(f"no {PART_NAME} under {out} - run fetch first")
    return parts


def verify(s3: Any, bucket: str, runs: Path, run_id: str, out: Path) -> dict[str, int]:
    """Every uploaded document of the fetched parts checked in S3 once; results written to <ledger folder>/verify.csv."""
    ext.load(runs, run_id)                                 # the run must exist
    result = verify_documents(s3, bucket, athena_documents.doc_refs(_parts(out)))
    path = runs / run_id / VERIFY_FILE
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["s3_key", "result"])
        writer.writerows(result.items())
    os.replace(tmp, path)
    found = Counter(result.values())
    return {state: found[state] for state in VERIFY_STATES}


def documents_bucket(runs: Path, run_id: str, given: str | None) -> str:
    """The bucket the run's document files went to (plan --documents-bucket; default the tool's bucket). A different
    --bucket for verify / build is refused: the files would be looked for in the wrong bucket."""
    planned = ext.load(runs, run_id).get("options", {}).get("documents_bucket")
    if planned and given and given != planned:
        raise ext.ToolError(f"run '{run_id}' sent its documents to {planned} - drop --bucket or use --bucket {planned}")
    return planned or given or tool.DEFAULTS["bucket"]


def _verified(runs: Path, run_id: str) -> dict[str, str]:
    path = runs / run_id / VERIFY_FILE
    if not path.is_file():
        raise ext.ToolError("no verify.csv for this run - run verify first")
    with path.open(newline="", encoding="utf-8") as fh:
        return {r["s3_key"]: r["result"] for r in csv.DictReader(fh)}


def build(runs: Path, run_id: str, out: Path, bucket: str, identity_name: str, load: Path,
          max_rows: int = athena_documents.DEFAULT_MAX_ROWS,
          appointments: Path | None = None) -> athena_documents.DocumentCounts:
    verified = _verified(runs, run_id)
    try:
        types = document_labels.AppointmentTypes.from_csv(appointments) if appointments else None
        return athena_documents.build_documents(_parts(out), verified, bucket, identity_name, load, max_rows,
                                                appointments=types)
    except LoadError as exc:
        raise ext.ToolError(exc.code) from exc


# ---------- rejects: the files athena cannot take, with a reason the client can act on

REJECTS_FILE = "rejected_documents.csv"         # one row per rejected file: IDs only (PHI - secure transfer, never email)
REJECTS_SUMMARY = "rejected_summary.csv"        # counts by group / reason / file type: no patient data
EXTERNAL_FILE = "external_user_documents.csv"   # documents left out by the owner / signer rule: IDs only (PHI), not shipped
EXTERNAL_OWNERS = "external_user_owners.csv"    # the same, counted by owner account: user IDs only, no patient data
EXTERNAL_REASON = "document not owned or signed by a practice user"
EXTERNAL_COLUMNS = ("Legacy Patient ID", "EHR Chart ID", "Document ID", "Attachment ID", "Document Date/Time",
                    "Document Category", "Document Type", "File Type", "Owner User ID", "Signer User ID")
REJECT_COLUMNS = ("Legacy Patient ID", "EHR Chart ID", "Document ID", "Attachment ID", "Document Date/Time",
                  "Document Label", "File Type", "Size (MB)", "Pages", "File in S3", "Reason Code", "Reason", "Client Action")
_ACCEPTED = "PDF, TIFF, JPG, PNG, GIF or BMP"
REJECT_WORDING = {        # reason code -> (why athena / we cannot take it, what the client can do)
    "UNSUPPORTED_FORMAT": ("File type .{ext} is not accepted by the athena document import (only " + _ACCEPTED + ").",
                           "Convert to PDF and tell us, or confirm it can be left out."),
    "OVER_SIZE_LIMIT": ("File is larger than the athena limit of 50 MB per document.",
                        "Split or compress it into files under 50 MB, or confirm it can be left out."),
    "OVER_PAGE_LIMIT": ("File has more than the athena limit of 175 pages per document.",
                        "Split it into parts of at most 175 pages, or confirm it can be left out."),
    "PAGE_COUNT_UNREADABLE": ("The file could not be opened to count its pages (damaged or password-protected).",
                              "Check the file opens; remove the password or re-scan it, or confirm it can be left out."),
    "FILE_MISSING": ("The EHR refers to this file but it is not on the file share.",
                     "Tell us if the file was moved (new location), or confirm it is lost and can be left out."),
    "SIZE_MISMATCH": ("The file read from the PM database is shorter than the size the database records for it.",
                      "None yet - we re-read it; if it repeats we will ask you to re-attach it."),
    "FILE_EMPTY": ("The file on the share is empty (0 bytes).", "Re-scan or re-attach it, or confirm it can be left out."),
    "FILE_REF_NOT_SUPPORTED": ("The EHR points to a web link or a location outside the file shares, not a file.",
                               "Send the file another way (e.g. SFTP) or confirm it can be left out."),
    "PATH_OUTSIDE_ROOT": ("The file is on a share that is not in the agreed list of document shares.",
                          "Tell us whether that share belongs to Neurology and should be added."),
    "DOCUMENT_KEY_INVALID": ("The patient or document ID cannot be used as a storage name (unexpected characters).",
                             "None - we fix this on our side."),
}


def _reject_row(row: dict[str, str]) -> list[str]:
    ext = (row.get("src_file_extension") or "").strip().lower() or "unknown"
    why, action = REJECT_WORDING.get(row["reason"], (f"Rejected ({row['reason']}).", "Contact us."))
    size = row.get("size", "")
    mb = f"{int(size) / (1024 * 1024):.1f}" if size.isdigit() else ""
    return [row["Client Record Number 1"], row["src_ehr_mrn"], row["src_document_id"], row["src_extref_id"],
            row["Document Date/Time"], row["Document Label"], ext, mb, row.get("pages", ""), "Y" if row["s3_key"] else "N",
            row["reason"], why.format(ext=ext), action]


def _external_row(row: dict[str, str]) -> list[str]:
    return [row["Client Record Number 1"], row["src_ehr_mrn"], row["src_document_id"], row["src_extref_id"],
            row["Document Date/Time"], row["Document Category"], row.get("src_doc_type", ""),
            (row.get("src_file_extension") or "").strip().lower(), row.get("src_owner_pvid", ""),
            row.get("src_signer_pvid", "")]


def _write_owners(path: Path, owners: dict[str, Counter]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["owner_user_id", "documents", "patients"])
        ranked = sorted(owners.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))
        writer.writerows([owner, sum(by_patient.values()), len(by_patient)] for owner, by_patient in ranked)


def rejects(out: Path, report: Path) -> dict[str, int]:
    """From the fetched parts: REJECTS_FILE (every rejected file - patient / document IDs, date, label, type, reason, action;
    no names, birth dates or file paths), REJECTS_SUMMARY (counts by group / reason / file type, incl. failed rows we
    retry and rows left out by the scope rules), EXTERNAL_FILE (every document left out by the owner / signer rule, with
    its owner and signer user IDs - never shipped, user 12/03) and EXTERNAL_OWNERS (those counted by owner account, for
    ONA IT's B3 / ESIG review). Returns the totals."""
    groups: Counter = Counter()
    totals: Counter = Counter()
    owners: dict[str, Counter] = {}
    report.mkdir(parents=True, exist_ok=True)
    tmp, ext_tmp = report / (REJECTS_FILE + ".tmp"), report / (EXTERNAL_FILE + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh, ext_tmp.open("w", newline="", encoding="utf-8") as ext_fh:
        writer, external = csv.writer(fh, lineterminator="\n"), csv.writer(ext_fh, lineterminator="\n")
        writer.writerow(REJECT_COLUMNS)
        external.writerow(EXTERNAL_COLUMNS)
        for row in athena_documents.read_parts(_parts(out)):
            if row["status"] == "excluded" and row.get("exclude_reason", "").strip() == EXTERNAL_REASON:
                external.writerow(_external_row(row))
                owners.setdefault(row.get("src_owner_pvid", ""), Counter())[row["Client Record Number 1"]] += 1
                totals["external_user_documents"] += 1
            status, ext = row["status"], (row.get("src_file_extension") or "").strip().lower()
            if status == "rejected":
                writer.writerow(_reject_row(row))
                groups[("rejected", row["reason"], ext)] += 1
                totals["rejected"] += 1
            elif status == "failed":
                groups[("failed - we retry", row["reason"], ext)] += 1
                totals["failed_retry_later"] += 1
            elif status == "excluded":
                groups[("left out by rule", row.get("exclude_reason", ""), "")] += 1
                totals["excluded_by_rule"] += 1
            else:
                totals[status] += 1
    os.replace(tmp, report / REJECTS_FILE)
    os.replace(ext_tmp, report / EXTERNAL_FILE)
    _write_owners(report / EXTERNAL_OWNERS, owners)
    with (report / REJECTS_SUMMARY).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["group", "reason_code", "file_type", "count"])
        writer.writerows([*key, n] for key, n in sorted(groups.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0])))
    return dict(totals)


def documents_from_file(path: Path) -> dict[str, list[str]]:
    """PM PatientId -> document ids (in file order, unique) from a CSV with pm_id and document_id columns."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if not {"pm_id", "document_id"} <= set(reader.fieldnames or ()):
            raise ext.ToolError(f"{path.name} needs pm_id and document_id columns")
        out: dict[str, dict[str, None]] = {}
        for n, row in enumerate(reader, start=2):
            pm, doc = (row["pm_id"] or "").strip(), (row["document_id"] or "").strip()
            if not pm or not doc.isdigit():
                raise ext.ToolError(f"{path.name}: line {n} needs a pm_id and a numeric document_id")
            out.setdefault(pm, {})[doc] = None
    return {pm: list(docs) for pm, docs in out.items()}


def read_locations(path: Path) -> dict[str, Location]:
    """location_id, address, phone of the clinics: the two address lines of the encounter PDF header."""
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return {r["location_id"]: Location(r["address"], r["phone"]) for r in csv.DictReader(fh)}


def _plan_options(a: argparse.Namespace) -> dict[str, Any] | None:
    options = {**(pdf_options(a.pdf) if a.pdf else {}), **({"all_notes": True} if a.all_notes else {}),
               **({"documents_bucket": a.documents_bucket} if a.documents_bucket else {})}
    return options or None


def pdf_options(locations: Path) -> dict[str, Any]:
    """The extract_note_text parameters that also make the encounter PDFs."""
    return {"pdf": True, "locations": {k: list(v) for k, v in read_locations(locations).items()}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "send", "status", "retry", "fetch", "verify", "build", "rejects"):
        p = sub.add_parser(name)
        p.add_argument("--run-id", required=True)
        p.add_argument("--runs", type=Path, default=ext.RUNS_DIR)
    source = sub.choices["plan"].add_mutually_exclusive_group(required=True)
    source.add_argument("--ids-file", type=Path, help="a patient list with a pm_id column (e.g. sample_patients.csv)")
    source.add_argument("--crn", type=Path, help="Stage 1 clientrecordnumber.csv (every patient)")
    sub.choices["plan"].add_argument("--batch-size", type=int, default=DEFAULT_BATCH)
    sub.choices["plan"].add_argument("--limit", type=int, default=None, help="only the first N patients (pilot)")
    what = sub.choices["plan"].add_mutually_exclusive_group()
    what.add_argument("--pm-files", action="store_true",
                      help="the files held in the PM database (extract_pm_files) instead of EHR attached files")
    what.add_argument("--ehr-images", action="store_true",
                      help="the images stored inside athenaFlow (extract_ehr_images, agent 2.7.0)")
    what.add_argument("--note-text", type=Path, default=None, metavar="DOCS_CSV",
                      help="note text of these documents (extract_note_text, agent 2.7.0): CSV with pm_id, document_id")
    what.add_argument("--all-notes", action="store_true",
                      help="every moving typed note of each patient batch, found by the agent (extract_note_text, agent "
                           "3.11.0): the full typed-notes pull")
    sub.choices["plan"].add_argument("--pdf", type=Path, default=None, metavar="LOCATIONS_CSV",
                                     help="with --note-text / --all-notes: the agent also builds each note's encounter PDF (agent 3.4.0); "
                                          "CSV with location_id, address, phone for the clinic lines of the page header")
    sub.choices["plan"].add_argument("--documents-bucket", choices=keys.DOCUMENT_BUCKETS, default=None,
                                     help="where the agent puts the document FILES (agent 3.8.0+): slh-rpa-intg for tests, "
                                          "slh-rpa for athena loads; parts stay in slh-rpa-intg")
    for name in ("send", "fetch"):
        sub.choices[name].add_argument("--bucket", default=tool.DEFAULTS["bucket"])
    for name in ("verify", "build"):
        sub.choices[name].add_argument("--bucket", default=None, help="default: the run's --documents-bucket")
    for name in ("send", "fetch", "verify"):
        sub.choices[name].add_argument("--profile", default=core.DEFAULT_PROFILE)
    sub.choices["send"].add_argument("--max-batches", type=int, default=None)
    sub.choices["send"].add_argument("--wait", type=int, default=3600, help="seconds to wait for each batch")
    for name in ("fetch", "verify", "build", "rejects"):
        sub.choices[name].add_argument("--out", type=Path, required=True, help="folder of the fetched parts (PHI)")
    identity = sub.choices["build"].add_mutually_exclusive_group(required=True)
    identity.add_argument("--identity-name", help="the Identity Name the athena Imports PM gives for our S3 access")
    identity.add_argument("--placeholder-identity", action="store_true", help="TEST BUILD only - never send to athena")
    sub.choices["build"].add_argument("--load", type=Path, default=None, help="output folder (default <out>/athena)")
    sub.choices["build"].add_argument("--max-rows", type=int, default=athena_documents.DEFAULT_MAX_ROWS)
    sub.choices["build"].add_argument("--appointments", type=Path, default=None, metavar="PM_E05_CSV",
                                      help="PM_E05 appointments (PHI): the appointment type in visit file labels")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "plan":
            if a.pdf and not (a.note_text or a.all_notes):
                raise ext.ToolError("--pdf needs --note-text or --all-notes")
            ids = ext.pm_patient_ids(a.crn) if a.crn else ext.ids_from_file(a.ids_file)
            kind = PM_FILES_KIND if a.pm_files else IMAGES_KIND if a.ehr_images else NOTES_KIND if a.note_text or a.all_notes else KIND
            documents = documents_from_file(a.note_text) if a.note_text else None
            ledger = ext.plan(a.runs, a.run_id, ids, a.batch_size, limit=a.limit, kind=kind, documents=documents,
                              options=_plan_options(a))
            print(*ext.status_lines(ledger), sep="\n")
        elif a.cmd == "status":
            print(*ext.status_lines(ext.load(a.runs, a.run_id)), sep="\n")
        elif a.cmd == "retry":
            print(f"{ext.retry_failed(a.runs, a.run_id)} failed batch(es) back to pending")
        elif a.cmd == "send":
            if ext.load(a.runs, a.run_id).get("kind") not in KINDS:
                raise ext.ToolError(f"run '{a.run_id}' is not a documents run - use clinical_extract_tool")
            _, sqs = tool._session(a.profile, tool.REGION)
            ext.send(sqs, tool.DEFAULTS["command_queue_url"], tool.DEFAULTS["result_queue_url"], a.runs, a.run_id, a.wait,
                     max_batches=a.max_batches, on_progress=print)
            print(*ext.status_lines(ext.load(a.runs, a.run_id)), sep="\n")
        elif a.cmd == "fetch":
            s3, _ = tool._session(a.profile, tool.REGION)
            fetched, kept = ext.fetch(s3, a.bucket, a.runs, a.run_id, a.out)
            print(f"fetched {fetched} part(s), {kept} already here and verified -> {a.out}")
        elif a.cmd == "verify":
            s3, _ = tool._session(a.profile, tool.REGION)
            found = verify(s3, documents_bucket(a.runs, a.run_id, a.bucket), a.runs, a.run_id, a.out)
            print("documents in S3: " + ", ".join(f"{k} {v}" for k, v in found.items()))
        elif a.cmd == "rejects":
            report = a.out / "client_report"
            totals = rejects(a.out, report)
            print(", ".join(f"{k} {v}" for k, v in sorted(totals.items())) + f" -> {report}")
            print(f"{REJECTS_FILE} holds patient / document IDs (PHI): send it by SFTP, never email")
        else:
            name = PLACEHOLDER_IDENTITY if a.placeholder_identity else a.identity_name
            load = a.load or a.out / "athena"
            bucket = documents_bucket(a.runs, a.run_id, a.bucket)
            counts = build(a.runs, a.run_id, a.out, bucket, name, load, a.max_rows, a.appointments)
            if a.placeholder_identity:
                print(f"TEST BUILD - Identity Name is {PLACEHOLDER_IDENTITY}: do not send these files to athena")
            print(", ".join(f"{k} {v}" for k, v in counts.as_dict().items()) + f" -> {load}")
            if counts.may_error:
                print(f"{counts.may_error} rejected file(s) are in S3 too: {load / athena_documents.MAY_ERROR_FOLDER} - "
                      "athena may refuse these rows")
            print(f"next: py etl\\validate_load.py {load}")
    except ext.ToolError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
