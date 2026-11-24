"""Runs EHR audit queries (sql/oregon_migration_queries/4_ehr_audit, EHR_A0..A8) on ONA0067 and writes one CSV per query
to the reports folder. READ-ONLY. The audit queries return aggregates only (counts, location / ID-space / sender names,
clinical terms seen in >= 5 patients) - no patient values - so the CSVs can be shared for the client sign-off.

    py app\\run_audit.py A6                  (one audit)          py app\\run_audit.py A1 A4 A6   (several)
    py app\\run_audit.py all                 (A0-A8; A2, A3, A5, A7, A8, A6 query E read all of DOCUMENT / OBS - after hours)
Options: --out DIR (default: reports next to the package)."""
from __future__ import annotations

import argparse
import csv
import datetime
import getpass
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clinical_extract as ce  # noqa: E402
import segment_test as st  # noqa: E402

AUDIT_DIR = st.PACK / "4_ehr_audit"


def audit_files(codes: list[str]) -> list[Path]:
    files = sorted(AUDIT_DIR.glob("EHR_A*.sql"))
    if [c.lower() for c in codes] == ["all"]:
        return files
    want = {c.upper() for c in codes}
    bad = want - {f.name.split("_")[1] for f in files}
    if bad:
        raise SystemExit(f"unknown audit(s): {', '.join(sorted(bad))} - available: "
                         + ", ".join(f.name.split("_")[1] for f in files))
    return [f for f in files if f.name.split("_")[1] in want]


def main(argv: list[str] | None = None, connect=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("audits", nargs="+", help="A0..A8, or all")
    ap.add_argument("--out", default=str(st.PACK.parent / "reports"))
    ap.add_argument("--os-auth", action="store_true", help="log in with the Windows account (no password prompt)")
    a = ap.parse_args(argv)
    files = audit_files(a.audits)
    jobs = []
    for f in files:
        stmts = st.statements(f.read_text(encoding="utf-8"))
        for i, s in enumerate(stmts):
            if st.binds(s):
                raise SystemExit(f"{f.name}: audit queries must not take patient input (bind found)")
            jobs.append((f.stem + ("" if len(stmts) == 1 else "_" + "ABCDEFGH"[i]), s))
    if connect is None and not st.require_oracledb():
        return 2
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.datetime.now():%Y%m%d_%H%M%S}"
    db = ce.Db(st.ask_password(a.os_auth, f"Password for {st.DB_USER} (not shown, not saved): "), connect)
    failed = 0
    try:
        for key, sql in jobs:
            started = time.time()
            try:
                cols, rows = db.fetch(sql, None)
            except ce.ExtractError as e:
                failed += 1; print(f"[ERROR] {key}: {e}"); continue
            path = out / f"{key}_{stamp}.csv"
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh); w.writerow(cols); w.writerows([ce.cell(v) for v in r] for r in rows)
            print(f"[OK]    {key}: {len(rows)} rows, {time.time() - started:.0f}s -> {path.name}")
    finally:
        db.close()
    print(f"Summary: {len(jobs) - failed} OK, {failed} ERROR. CSVs (aggregates only, safe to share): {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
