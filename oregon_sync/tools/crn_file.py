"""The athena Clientrecordnumber file (one category/number pair per row, so two rows per patient) from the live PM
demographics file (PM_E01 / demographicsmatch.csv) and the EHR MRN crosswalk (patient-level report L2). Same rules as the
old ETL (etl/sql/36_xform_crn.sql):
  row 1  Legacy Patient ID = PM PatientId (Client Record Number 1 of the demographics file)
  row 2  Legacy EHR ID     = the athenaFlow chart MRN, only when the patient has exactly one usable chart; a chart marked
                             obsolete (status O) is ignored when the patient also has a live one; none -> no row 2,
                             two or more -> no row 2 (counted for review)
The output is patient data: it is written only outside the repo, and the tool prints counts only.

    py -m oregon_sync.tools.crn_file --demographics <demographicsmatch.csv> --crosswalk <L2_*.csv> --out <file.csv>
"""
from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ATHENA_CRN_HEADER = ["Patient ID", "Last Name", "First Name", "Middle Name", "Legal Sex", "DOB", "SSN", "Address",
                     "Address Line 2", "City", "State", "ZIP Code", "Home Phone", "Work Phone", "Mobile Phone",
                     "Provider Group", "Record Number Category", "Client Record Number"]
FROM_DEMOGRAPHICS = {"State": "State or Province", "ZIP Code": "Zip Code"}   # athena CRN name -> demographics name
PM_CATEGORY, EHR_CATEGORY = "Legacy Patient ID", "Legacy EHR ID"
CROSSWALK_COLUMNS = ("pm_patient_id", "ehr_mrn", "ehr_status")


class CrnFileError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def read_crosswalk(path: Path) -> dict[str, set[str]]:
    """PM PatientId -> the usable chart MRNs (obsolete charts dropped when a live one exists)."""
    charts: dict[str, list[tuple[str, str]]] = defaultdict(list)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        head = [h.strip().lower() for h in next(reader, [])]
        if not all(c in head for c in CROSSWALK_COLUMNS):
            raise CrnFileError("CRN_CROSSWALK_COLUMNS", f"need {', '.join(CROSSWALK_COLUMNS)}")
        i_pm, i_mrn, i_st = (head.index(c) for c in CROSSWALK_COLUMNS)
        for rec in reader:
            pm, mrn = rec[i_pm].strip(), rec[i_mrn].strip()
            if pm and mrn:
                charts[pm].append((mrn, rec[i_st].strip().upper()))
    usable = {}
    for pm, found in charts.items():
        live = {m for m, st in found if st != "O"}
        usable[pm] = live or {m for m, _ in found}
    return usable


def build(demographics: Path, crosswalk: Path, out: Path, repo: Path = REPO) -> dict[str, int]:
    if out.resolve().is_relative_to(repo.resolve()):
        raise CrnFileError("CRN_OUT_IN_REPO", "the CRN file is patient data: write it under oregon_work")
    links = read_crosswalk(crosswalk)
    stats = dict.fromkeys(("patients", "pm_rows", "ehr_rows", "no_pm_id", "no_ehr_chart", "two_plus_charts_review"), 0)
    out.parent.mkdir(parents=True, exist_ok=True)
    with demographics.open(encoding="utf-8-sig", newline="") as src, out.open("w", encoding="utf-8", newline="") as dst:
        reader = csv.DictReader(src)
        writer = csv.writer(dst, lineterminator="\r\n")
        writer.writerow(ATHENA_CRN_HEADER)
        for row in reader:
            stats["patients"] += 1
            base = [row.get(FROM_DEMOGRAPHICS.get(c, c), "") for c in ATHENA_CRN_HEADER[:-2]]
            pm = (row.get("Client Record Number 1") or "").strip()
            if not pm:
                stats["no_pm_id"] += 1
                continue
            writer.writerow(base + [PM_CATEGORY, pm])
            stats["pm_rows"] += 1
            mrns = links.get(pm, set())
            if len(mrns) == 1:
                writer.writerow(base + [EHR_CATEGORY, next(iter(mrns))])
                stats["ehr_rows"] += 1
            elif not mrns:
                stats["no_ehr_chart"] += 1
            else:
                stats["two_plus_charts_review"] += 1
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demographics", type=Path, required=True)
    ap.add_argument("--crosswalk", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        stats = build(a.demographics, a.crosswalk, a.out)
    except CrnFileError as e:
        print(e)
        return 2
    print(" ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
