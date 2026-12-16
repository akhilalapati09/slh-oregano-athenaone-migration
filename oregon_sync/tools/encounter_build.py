"""Stage 3 encounter JSON: the note parts fetched from extract_note_text (agent 3.1.0) -> one v3 encounter file per patient.

    py -m oregon_sync.tools.documents_tool plan --run-id <run> --ids-file <patients.csv> --note-text <documents.csv>
    py -m oregon_sync.tools.documents_tool send --run-id <run>
    py -m oregon_sync.tools.documents_tool fetch --run-id <run> --out <notes>
    py -m oregon_sync.tools.encounter_build --notes <notes> --ehr <clinical parts> --out <folder> [--profile P] [--no-fetch]

<notes>/<batch>/documents.csv.gz lists the parts; their files are read from S3 once into <notes>/parts, one file per part
(an addendum has its own file, never the note's name) and checked against the agent's SHA-256. <clinical parts> may hold
EHR_S01_problems.csv.gz (diagnoses of a note whose text has no problem lines).

Output (PHI - secure work folder only): json/<PM patient id>_encounters.json and encounter_report.csv - one line per note,
JSON or FAILED with its reason; the build stops if a note is in neither. Prints counts only."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from oregon_sync.tools import clinical_extract_tool as ext
from oregon_sync.tools import query_console_core as core
from oregon_sync.tools import query_pack_tool as tool
from oregon_sync.tools.documents_tool import part_files
from oregon_sync.tools.encounter_notes import WANTED, encounter
from oregon_sync.tools.render_note_samples import note_text

PARTS_FOLDER = "parts"
FETCH_THREADS = 16
REPORT_FILE = "encounter_report.csv"
REPORT_COLUMNS = ("pm_id", "document_id", "document_type", "date", "note_kind", "status", "reason", "empty_sections",
                  "unplaced_characters", "addenda", "dob", "sex", "department")
Row = dict[str, str]


class NoteFailed(Exception):
    """This note gives no encounter; str() is the reason code."""


def read_gz(path: Path) -> Iterator[Row]:
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as fh:
        yield from csv.DictReader(fh)


def part_path(notes: Path, row: Mapping[str, str]) -> Path:
    return notes / PARTS_FOLDER / f"{row['src_document_id']}__{row['src_part_document_id']}.{row['src_note_format'] or 'txt'}"


def note_rows(notes: Path) -> dict[str, list[Row]]:
    """Document id -> its part rows (the note first, then its addenda), each part once even when batches overlap."""
    found: dict[str, dict[str, Row]] = defaultdict(dict)
    for path in part_files(notes):
        for row in read_gz(path):
            found[row["src_document_id"]][row["src_part_document_id"]] = row
    if not found:
        raise ext.ToolError(f"no note parts under {notes} - run documents_tool fetch first")
    return {doc: list(parts.values()) for doc, parts in found.items()}


def fetch_parts(s3: Any, bucket: str, notes: Path) -> int:
    """Every uploaded part read from S3 to <notes>/parts unless the same bytes are already there; returns the number read.
    Read FETCH_THREADS at a time: the files are small, so one by one the wait per request is nearly all of the time."""
    (notes / PARTS_FOLDER).mkdir(parents=True, exist_ok=True)

    def read(row: Row) -> int:
        target = part_path(notes, row)
        if target.exists() and _sha(target.read_bytes()) == row["sha256"]:
            return 0
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(s3.get_object(Bucket=bucket, Key=row["s3_key"])["Body"].read())
        tmp.replace(target)
        return 1

    wanted = [r for rows in note_rows(notes).values() for r in rows if r["status"] == "uploaded"]
    with ThreadPoolExecutor(FETCH_THREADS) as pool:
        return sum(pool.map(read, wanted))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def part_raw(notes: Path, row: Mapping[str, str]) -> str:
    """The stored text of one part, as athenaFlow holds it; "" for a note the agent found empty."""
    if row["reason"] == "NOTE_EMPTY":
        return ""
    if row["status"] != "uploaded":
        raise NoteFailed(row["reason"] or row["status"].upper())
    path = part_path(notes, row)
    if not path.exists():
        raise NoteFailed("FILE_MISSING")
    data = path.read_bytes()
    if _sha(data) != row["sha256"]:
        raise NoteFailed("SHA_MISMATCH")
    return data.decode("utf-8", errors="replace")


def full_name(parts: Mapping[str, str]) -> str:
    """'First Middle Last Suffix' as the athenaFlow print shows a user; some last names already end in the suffix."""
    name = " ".join(v for k in ("first", "middle", "last") if (v := (parts.get(k) or "").strip()))
    suffix = (parts.get("suffix") or "").strip()
    return f"{name} {suffix}" if suffix and not name.upper().endswith(suffix.upper()) else name


def display_name(signed_by: str) -> str:
    """'Last Suffix, First' (signer name of the note list) -> 'First Last Suffix'."""
    last, _, first = signed_by.partition(",")
    return f"{first.strip()} {last.strip()}".strip()


def user_names(notes: Mapping[str, list[Row]]) -> dict[str, str]:
    """PVID -> name, from the signer of every note read."""
    return {r["src_signer_pvid"]: r["src_signed_by"] for rows in notes.values() for r in rows[:1]
            if r["src_signer_pvid"] and r["src_signed_by"]}


def provider_name(row: Mapping[str, str], names: Mapping[str, str]) -> str:
    """The note owner, as printed by athenaFlow; the signer when the owner has no name."""
    printed = full_name(json.loads(row["print_provider"])) if row.get("print_provider") else ""
    return printed or display_name(names.get(row["src_owner_pvid"]) or row["src_signed_by"])


def _problems(ehr: Path | None) -> dict[str, list[Row]]:
    found: dict[str, list[Row]] = defaultdict(list)
    for path in sorted(ehr.glob("**/EHR_S01_problems.csv.gz")) if ehr else ():
        for row in read_gz(path):
            found[row["src_entered_in_document"]].append(row)
    return found


def _encounter_of(notes: Path, rows: list[Row], problems: list[Row], names: Mapping[str, str]) -> dict[str, Any]:
    head = rows[0]
    if head["src_part_document_id"] != head["src_document_id"]:
        raise NoteFailed("NOTE_PART_MISSING")
    texts = [note_text(part_raw(notes, r)) for r in rows]
    addenda = [(r["src_part_document_id"], t) for r, t in zip(rows[1:], texts[1:])]
    return encounter(head, texts[0], addenda, problems, provider_name(head, names))


def _sort_key(enc: Mapping[str, Any]) -> tuple[str, str, str]:
    when = enc["encounterNotes"]["encounter_details"]["date"]           # MM/DD/YYYY HH:MM
    return when[6:10], when[:5], when[11:]


def _report_line(row: Mapping[str, str], enc: Mapping[str, Any] | None, reason: str) -> dict[str, Any]:
    line = {"pm_id": row["Client Record Number 1"].strip(), "document_id": row["src_document_id"],
            "document_type": row["src_doc_type"], "date": row["Document Date/Time"], "status": "JSON" if enc else "FAILED",
            "reason": reason, "dob": row["DOB"], "sex": row["Legal Sex"], "department": row.get("Department", "")}
    if enc:
        source = enc["source"]
        line |= {"note_kind": source["note_kind"], "unplaced_characters": len(source["unplaced_text"]),
                 "empty_sections": " ".join(k for k in WANTED if not enc["encounterNotes"][k]["raw"]),
                 "addenda": len(source["addenda"])}
    return line


def build(notes: Path, ehr: Path | None, out: Path) -> dict[str, int]:
    """JSON per patient + the report; returns counts. A faulty note is reported and skipped, never the batch."""
    all_notes, problems = note_rows(notes), _problems(ehr)
    names = user_names(all_notes)
    by_patient: dict[str, list[list[Row]]] = defaultdict(list)
    for rows in all_notes.values():
        by_patient[rows[0]["Client Record Number 1"].strip()].append(rows)
    folder = out / "json"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*_encounters.json"):                         # this folder is only ever the current build
        old.unlink()
    counts: Counter[str] = Counter(notes=len(all_notes), json=0, failed=0, patients=0)
    with (out / REPORT_FILE).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, REPORT_COLUMNS, restval="", lineterminator="\n")
        writer.writeheader()
        for pm_id, patient_notes in by_patient.items():
            done = []
            for rows in patient_notes:
                enc, reason = None, ""
                try:
                    enc = _encounter_of(notes, rows, problems.get(rows[0]["src_document_id"], []), names)
                    done.append(enc)
                    counts[f"kind {enc['source']['note_kind']}"] += 1
                except NoteFailed as exc:
                    reason = str(exc)
                except Exception as exc:  # noqa: BLE001 - one bad note must not stop the batch
                    reason = f"BUILD_ERROR:{type(exc).__name__}"
                counts["json" if enc else "failed"] += 1
                writer.writerow(_report_line(rows[0], enc, reason))
            if done:
                counts["patients"] += 1
                (folder / f"{pm_id}_encounters.json").write_text(
                    json.dumps({"encounters": sorted(done, key=_sort_key)}, indent=2), encoding="utf-8")
    if counts["json"] + counts["failed"] != counts["notes"]:
        raise ext.ToolError("notes read and notes reported differ")
    return dict(counts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--notes", type=Path, required=True)
    ap.add_argument("--ehr", type=Path, default=None)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--bucket", default=tool.DEFAULTS["bucket"])
    ap.add_argument("--profile", default=core.DEFAULT_PROFILE)
    ap.add_argument("--no-fetch", action="store_true", help="the part files are already in <notes>/parts")
    a = ap.parse_args(argv)
    try:
        if not a.no_fetch:
            s3, _ = tool._session(a.profile, tool.REGION)
            print(f"read {fetch_parts(s3, a.bucket, a.notes)} note part(s) from S3")
        counts = build(a.notes, a.ehr, a.out)
    except ext.ToolError as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    print(", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + f" -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
