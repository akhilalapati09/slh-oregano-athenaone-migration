"""EHR MRN crosswalk file (PM PatientId -> athenaFlow EHR chart MRN) -> validated rows -> SQL that reloads ref.ehr_mrn.

The file is exported from the EHR (sql/tools/ehr_mrn_export.sql: ML.EXTID space MIK-NEUROLOGY joined to ML.PERSON) and
holds patient identifiers, so this module never prints values - counts only. Stdlib only: the same file validates the
upload on the laptop (run_etl.py --upload-ehr-mrn) and runs on the box (Python 3.10) to build the load script.

   python ehr_mrn.py <file.csv> <out.sql>      # prints ROWS=n SKIPPED_BLANK=n SKIPPED_BAD=n PM_IDS=n PM_IDS_ON_2PLUS=n
"""
from __future__ import annotations

import csv
import sys
from collections import Counter

REQUIRED = ("pm_patient_id", "ehr_mrn")
MAX_LEN = {"pm_patient_id": 20, "ehr_mrn": 30}
BATCH = 1000                       # rows per INSERT ... VALUES (SQL Server allows up to 1000)


class CrosswalkFileError(ValueError):
    """The file cannot be used at all (empty, or a required column is missing)."""


def parse(path) -> tuple[list[tuple[str, str, str | None]], dict]:
    """Rows (pm_patient_id, ehr_mrn, ehr_status) plus counts. Blank keys and malformed rows (wrong width, too long,
    footer lines such as 'n rows selected.') are counted and skipped - one bad row never stops the load."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            raise CrosswalkFileError("file is empty")
        names = [h.strip().lower() for h in header]
        missing = [c for c in REQUIRED if c not in names]
        if missing:
            raise CrosswalkFileError(f"missing column(s): {', '.join(missing)} (found {len(names)} columns)")
        i_pm, i_mrn = names.index("pm_patient_id"), names.index("ehr_mrn")
        i_st = names.index("ehr_status") if "ehr_status" in names else None
        rows, blank, bad = [], 0, 0
        for rec in reader:
            if not any(v.strip() for v in rec):
                continue                                   # empty line
            if len(rec) != len(names):
                bad += 1
                continue
            pm, mrn = rec[i_pm].strip(), rec[i_mrn].strip()
            if not pm or not mrn:
                blank += 1
                continue
            if len(pm) > MAX_LEN["pm_patient_id"] or len(mrn) > MAX_LEN["ehr_mrn"]:
                bad += 1
                continue
            status = (rec[i_st].strip().upper()[:1] or None) if i_st is not None else None
            rows.append((pm, mrn, status))
    per_pm = Counter(pm for pm, _m, _s in rows)
    stats = {"rows": len(rows), "skipped_blank": blank, "skipped_bad": bad, "pm_ids": len(per_pm),
             "pm_ids_on_2plus": sum(1 for n in per_pm.values() if n > 1)}
    return rows, stats


def to_sql(rows: list[tuple[str, str, str | None]]) -> str:
    """TRUNCATE + batched INSERTs, so a reload always replaces the previous file completely (idempotent)."""
    def lit(v: str | None) -> str:
        return "NULL" if v is None else "'" + v.replace("'", "''") + "'"
    parts = ["SET NOCOUNT ON;", "TRUNCATE TABLE ref.ehr_mrn;"]
    for k in range(0, len(rows), BATCH):
        values = ",\n".join(f"({lit(pm)}, {lit(mrn)}, {lit(st)})" for pm, mrn, st in rows[k:k + BATCH])
        parts.append(f"INSERT ref.ehr_mrn (pm_patient_id, ehr_mrn, ehr_status) VALUES\n{values};")
    return "\n".join(parts) + "\n"


def summary(stats: dict) -> str:
    return " ".join(f"{k.upper()}={v}" for k, v in stats.items())


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        rows, stats = parse(argv[1])
    except (CrosswalkFileError, UnicodeDecodeError, csv.Error) as e:
        print(f"EHR MRN FILE FAILED: {e}", file=sys.stderr)
        return 1
    with open(argv[2], "w", encoding="utf-8") as o:
        o.write(to_sql(rows))
    print(summary(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
