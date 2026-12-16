"""Stage 3: which visit notes to pull. Reads the LIVE document list (S09) of every patient and writes the pull list.

    py -m oregon_sync.tools.clinical_extract_tool plan --run-id <idx> --crn <clientrecordnumber.csv> --segments S09
    py -m oregon_sync.tools.clinical_extract_tool send / fetch --run-id <idx> ...
    py -m oregon_sync.tools.encounter_plan --index <fetched parts> --out <folder>
    py -m oregon_sync.tools.documents_tool plan --run-id <notes> --ids-file <folder>/visit_notes.csv
                                                --note-text <folder>/visit_notes.csv --batch-size 100

visit_notes.csv (pm_id, document_id - PHI, secure work folder only): every signed ONA visit note of every year (the 5-year
window belongs to the athena update flow, not to the pull). visit_notes_report.csv: all listed documents by type, year and
decision (PULL or the reason left out) - nothing is dropped without a count. Prints counts only."""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from oregon_sync.tools.clinical_extract_tool import ToolError
from oregon_sync.tools.encounter_build import read_gz

INDEX_FILE = "EHR_S09_documents_index.csv.gz"
NOTES_FILE = "visit_notes.csv"
REPORT_FILE = "visit_notes_report.csv"
VISIT_TYPES = frozenset({"Office Visit", "Telehealth", "Office Procedure", "Consult", "Clinic Consult", "Virtual Check In"})
NOT_PULLED = {"Research Visit": "ASK_ONA",               # a visit or a document? - ONA decides
              "Progress Note - Exp": "SUMMARY_EXPORT"}   # 'Transition of Care' XML export, no note text (12/15)
ONA_OWNED = frozenset({"OWNER", "SIGNER", "BOTH"})
PULL = "PULL"


def decision(row: Mapping[str, str]) -> str:
    """PULL, or the reason this document is not pulled as a visit note."""
    if row["practice_owned"] == "UNCONFIRMED":
        raise ToolError("the document list was made without the ONA user list - extract it again")
    if row["src_doc_type"] in NOT_PULLED:
        return NOT_PULLED[row["src_doc_type"]]
    if row["src_doc_type"] not in VISIT_TYPES:
        return "NOT_A_VISIT"
    if row["src_status"] != "S":
        return "NOT_SIGNED"
    if row["practice_owned"] not in ONA_OWNED:
        return "NOT_ONA"
    return PULL if row["Client Record Number 1"].strip() else "NO_PM_ID"


def build(index: Path, out: Path) -> Counter[str]:
    patient_of: dict[str, str] = {}
    pull: list[tuple[str, str]] = []
    report: Counter[tuple[str, str, str]] = Counter()
    for path in sorted(index.glob(f"**/{INDEX_FILE}")):
        for row in read_gz(path):
            doc, pm = row["src_document_id"], row["Client Record Number 1"].strip()
            if doc in patient_of:
                if patient_of[doc] != pm:
                    raise ToolError("a document is listed under two patients - check the patient links before pulling")
                continue
            patient_of[doc] = pm
            what = decision(row)
            report[(row["src_doc_type"], row["Document Date/Time"][6:10] or "no date", what)] += 1
            if what == PULL:
                pull.append((pm, doc))
    if not patient_of:
        raise ToolError(f"no document list ({INDEX_FILE}) under {index}")
    out.mkdir(parents=True, exist_ok=True)
    _write(out / NOTES_FILE, ("pm_id", "document_id"), pull)
    _write(out / REPORT_FILE, ("document_type", "year", "decision", "documents"),
           [(*key, n) for key, n in sorted(report.items())])
    counts: Counter[str] = Counter()
    for (_type, _year, what), n in report.items():
        counts[what] += n
    return counts


def _write(path: Path, columns: tuple[str, ...], rows: list[tuple]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index", type=Path, required=True, help="folder of the fetched S09 parts")
    ap.add_argument("--out", type=Path, required=True, help="output folder (PHI)")
    a = ap.parse_args(argv)
    try:
        counts = build(a.index, a.out)
    except ToolError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    print(*(f"{what}: {n}" for what, n in counts.most_common()), sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
