"""Document review manifest for the practice (client mapping sheet #12 / #13): the documents that need their attention before
they can move to athena - not signed (unsigned / on hold / in progress) or dated in a way athena refuses (no date, before
1960, in the future). Only documents that would otherwise move are listed: owned or signed by a practice user, of a type
that migrates, of a patient in the Stage 1 PM load. Patient details come from PM (the master for patients).

    py -m oregon_sync.tools.document_review --in <S09 batch folder(s)> --out <folder>
        --pm-patients ..\\Exports\\Run18\\demographicsmatch.csv [--as-of MM/DD/YYYY] [--ids-file sample_patients.csv]

Writes document_review_manifest.csv (PATIENT DATA - secure share only, never Drive or plain email) and
document_review_summary.csv (counts only). Prints counts only."""
from __future__ import annotations

import argparse
import csv
import gzip
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from oregon_sync.tools import athena_clinical as ac

S09_FILE = "EHR_S09_documents_index*.csv.gz"
MANIFEST, SUMMARY = "document_review_manifest.csv", "document_review_summary.csv"
NOT_MOVING = ("DROP", "SKIP", "APPEND", "UNMAPPED")
STATUS_ISSUE = {"U": "UNSIGNED", "H": "ON_HOLD", "A": "IN_PROGRESS"}
ISSUES = ("UNSIGNED", "ON_HOLD", "IN_PROGRESS", "NOT_SIGNED", "NO_DATE", "DATE_BEFORE_1960", "DATE_IN_FUTURE")
_SIGN = ("Not signed, so it will not move. The owner signs it in athenaFlow and it moves in the next run - or write "
         "LEAVE OUT.")
GUIDANCE = {
    "UNSIGNED": _SIGN,
    "ON_HOLD": "On hold, so it will not move. Finish and sign it in athenaFlow - or write LEAVE OUT.",
    "IN_PROGRESS": "Still being written, so it will not move. Finish and sign it in athenaFlow - or write LEAVE OUT.",
    "NOT_SIGNED": _SIGN,
    "NO_DATE": "No document date; athena needs one. Add the date in athenaFlow - or write USE CREATED DATE.",
    "DATE_BEFORE_1960": "Date before 1960, most likely a typing error. Correct it in athenaFlow - or write KEEP AS IS.",
    "DATE_IN_FUTURE": "Date in the future; athena refuses it. Correct it in athenaFlow - or write USE CREATED DATE.",
}
MANIFEST_COLUMNS = ("Issue", "What to do", "PM patient ID", "EHR MRN", "Last name", "First name", "DOB",
                    "athenaFlow document ID", "Document type", "Document title", "Document date", "Created in athenaFlow",
                    "Owner", "Department", "Your action", "Your comment")
PM_FIELDS = ("Last Name", "First Name", "DOB")


def _date(text: str) -> date | None:
    text = (text or "").strip()
    return datetime.strptime(text[:10], "%m/%d/%Y").date() if text else None


def issues(row: dict[str, str], as_of: str) -> list[str]:
    """What stops this document from moving, in ISSUES order; [] when nothing does or it would not move anyway."""
    if row.get("practice_owned") == "N" or row.get("src_category") in NOT_MOVING:
        return []
    found = []
    status = (row.get("src_status") or "").strip()
    if status != "S":
        found.append(STATUS_ISSUE.get(status, "NOT_SIGNED"))
    when = _date(row.get("Document Date/Time", ""))
    if when is None:
        found.append("NO_DATE")
    elif when.year < 1960:
        found.append("DATE_BEFORE_1960")
    elif when > _date(as_of):
        found.append("DATE_IN_FUTURE")
    return found


def _s09_files(folders: list[Path]) -> list[Path]:
    files = sorted({f for folder in folders for f in folder.rglob(S09_FILE)})
    if not files:
        raise ac.BuildError("NO_S09", "no EHR_S09_documents_index file under the input folder(s)")
    return files


def _manifest_row(issue: str, row: dict[str, str], patient: dict[str, str]) -> dict[str, str]:
    return {"Issue": issue, "What to do": GUIDANCE[issue], "PM patient ID": row["Client Record Number 1"].strip(),
            "EHR MRN": row.get("src_ehr_mrn", ""), "Last name": patient["Last Name"], "First name": patient["First Name"],
            "DOB": patient["DOB"], "athenaFlow document ID": row.get("src_visible_doc_id", ""),
            "Document type": row.get("src_doc_type", ""), "Document title": row.get("Internal Notes/Description", ""),
            "Document date": row.get("Document Date/Time", ""), "Created in athenaFlow": row.get("src_db_created", ""),
            "Owner": row.get("Notes", ""), "Department": row.get("Department", ""), "Your action": "", "Your comment": ""}


def build(folders: list[Path], out: Path, pm_patients: dict[str, dict[str, str]], as_of: str,
          only: set[str] | None = None) -> dict[str, int]:
    """Manifest + counts-only summary; only = PM patient ids to keep (e.g. the 20 test patients)."""
    counts: Counter = Counter()
    summary: Counter = Counter()
    out.mkdir(parents=True, exist_ok=True)
    with (out / MANIFEST).open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(MANIFEST_COLUMNS))
        w.writeheader()
        for path in _s09_files(folders):
            with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as src:
                for row in csv.DictReader(src):
                    pm_id = row.get("Client Record Number 1", "").strip()
                    if only is not None and pm_id not in only:
                        continue
                    counts["documents"] += 1
                    found = issues(row, as_of)
                    if not found:
                        continue
                    patient = pm_patients.get(pm_id)
                    if patient is None:
                        counts["not_in_pm_load"] += 1
                        continue
                    counts["for_review"] += 1
                    for issue in found:
                        counts[issue] += 1
                        summary[(issue, row.get("src_doc_type", ""))] += 1
                        w.writerow(_manifest_row(issue, row, patient))
    with (out / SUMMARY).open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["issue", "document_type", "documents", "what_to_do"])
        for (issue, doc_type), n in sorted(summary.items(), key=lambda kv: (ISSUES.index(kv[0][0]), -kv[1])):
            w.writerow([issue, doc_type, n, GUIDANCE[issue]])
    return {"documents": counts["documents"], "for_review": counts["for_review"],
            "not_in_pm_load": counts["not_in_pm_load"], **{i: counts[i] for i in ISSUES if counts[i]}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--in", dest="inputs", required=True, help="S09 batch folder(s), comma separated")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--pm-patients", type=Path, required=True, help="Stage 1 demographicsmatch.csv (PM is the master)")
    ap.add_argument("--as-of", default=datetime.now().strftime("%m/%d/%Y"), help="extraction date MM/DD/YYYY")
    ap.add_argument("--ids-file", type=Path, default=None, help="keep only these patients (a csv with a pm_id column)")
    a = ap.parse_args(argv)
    try:
        only = None
        if a.ids_file:
            with a.ids_file.open(newline="", encoding="utf-8-sig") as fh:
                only = {r["pm_id"].strip() for r in csv.DictReader(fh)}
        counts = build([Path(p) for p in a.inputs.split(",") if p], a.out, ac.read_pm_patients(a.pm_patients), a.as_of, only)
    except (ac.BuildError, KeyError, ValueError) as exc:
        print(f"STOPPED: {type(exc).__name__} {exc}", file=sys.stderr)
        return 1
    print(" ".join(f"{k} {v}" for k, v in counts.items()), f"-> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
